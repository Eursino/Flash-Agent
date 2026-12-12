"""v1.2 W1-2：``http_request_write`` 注册/风险级/门控 + 出网预算 + DryRun 语义。

对应 ``docs/design/v1.2/02_http_tool.md``
§4.1（D2 读写拆两工具）/ §4.2（schema 同构 + body）/ §6（审批、预算、Dry Run）/
§12.2（证伪 9–11），以及卡片 ``t_3d0db955`` 的四条证伪要求：

| 要求 | 用例 |
|---|---|
| 读/写 schema 一致（同构） | ``test_read_and_write_schemas_are_isomorphic`` / ``test_tool_specs_match_toolspec_contract`` |
| 写未开 ``allow_write`` 不下发 | ``test_tool_visibility_*`` / ``test_allow_write_off_hides_write_tool_from_model`` |
| 写工具审批挂起（既有 ToolApprovalPolicy） | ``test_write_call_suspends_for_approval`` |
| 预算（mode ceiling）/ Dry Run | ``test_budget_*`` / ``test_dry_run_*`` |

口径：**副作用/请求计数**为断言依据（真的发出了什么请求、有没有发出），不采信
「接口返回了某个字段」。写工具复用 W1-1 的 SSRF guard 也一并按「0 连接」验证。
"""

from __future__ import annotations

import asyncio
import copy
import json
import socket
import threading
import time
from typing import Any

import httpx
import pytest

from mocks import mock_llm
from runtime import http_policy
from runtime.http_policy import HttpPolicyConfig
from runtime.http_tool import (
    ALLOW_WRITE_CONFIG_KEY,
    EXTERNAL_CONTENT_BANNER,
    HTTP_REQUEST_CONFIG_KEY,
    MAX_CONCURRENT_REQUESTS,
    PARAMETERS,
    TOOL_NAME,
    WRITE_PARAMETERS,
    WRITE_TOOL_NAME,
    HttpCallBudget,
    build_http_tools,
    execute_http_request,
    http_allow_write,
    http_request_enabled,
    http_write_tool_enabled,
    make_http_handler,
)
from runtime.local_tools import clear_local_tools, registered_tool_specs
from runtime.config_store import RuntimeStateStore
from runtime.service import create_app as create_runtime_app
from shared.protocols.runner_policy import MODE_LIMITS

PUBLIC_IP = "93.184.216.34"
RUNTIME_TOKEN = "v12-w12-http-token"

#: 写工具可用的生效配置段（W1-3 才进配置 Schema，本卡用例直接注入生效配置）。
WRITE_ON = {"enabled": True, ALLOW_WRITE_CONFIG_KEY: True}
READ_ONLY_ON = {"enabled": True, ALLOW_WRITE_CONFIG_KEY: False}


# --------------------------------------------------------------------------- 测试替身
class Recorder:
    """记录每一次真正发出的请求（含方法/头/body），按脚本返回响应。"""

    def __init__(self, specs: list | None = None) -> None:
        self.specs = list(specs or [lambda request: httpx.Response(200, json={"ok": True})])
        self.requests: list[httpx.Request] = []

    def factory(self, decision):
        recorder = self

        class _Transport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                recorder.requests.append(request)
                index = len(recorder.requests) - 1
                spec = recorder.specs[min(index, len(recorder.specs) - 1)]
                return spec(request)

        return _Transport()

    def methods(self) -> list[str]:
        return [request.method for request in self.requests]

    def bodies(self) -> list[bytes]:
        return [request.content for request in self.requests]


def json_response(payload: Any, *, status: int = 200, headers: dict[str, str] | None = None):
    body = json.dumps(payload).encode("utf-8")

    def build(request: httpx.Request) -> httpx.Response:
        merged = {"content-type": "application/json"}
        merged.update(headers or {})
        return httpx.Response(status, headers=merged, content=body)

    return build


def redirect_response(location: str, *, status: int = 307):
    def build(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, headers={"location": location}, content=b"redirecting")

    return build


def public_resolver(ip: str = PUBLIC_IP):
    async def resolver(host: str, port: int) -> list[str]:
        return [ip]

    return resolver


async def run_write(arguments: dict[str, Any], *, config: dict | None = None,
                    recorder: Recorder | None = None) -> tuple[dict[str, Any], Recorder]:
    rec = recorder or Recorder()
    payload = await execute_http_request(
        arguments=arguments,
        policy=HttpPolicyConfig.from_config(config),
        resolver=public_resolver(),
        transport_factory=rec.factory,
        methods=http_policy.WRITE_METHODS,
        default_method=http_policy.DEFAULT_WRITE_METHOD,
        allow_body=True,
    )
    return payload, rec


def write_handler(*, budget: HttpCallBudget | None = None, config: dict | None = None,
                  recorder: Recorder | None = None):
    rec = recorder or Recorder()
    handler = make_http_handler(
        tool_name=WRITE_TOOL_NAME,
        methods=http_policy.WRITE_METHODS,
        config_provider=lambda: config,
        budget=budget if budget is not None else HttpCallBudget(),
        resolver=public_resolver(),
        transport_factory=rec.factory,
        default_method=http_policy.DEFAULT_WRITE_METHOD,
        allow_body=True,
    )
    return handler, rec


def read_handler(*, budget: HttpCallBudget | None = None, config: dict | None = None,
                 recorder: Recorder | None = None):
    rec = recorder or Recorder()
    handler = make_http_handler(
        tool_name=TOOL_NAME,
        methods=http_policy.READ_ONLY_METHODS,
        config_provider=lambda: config,
        budget=budget if budget is not None else HttpCallBudget(),
        resolver=public_resolver(),
        transport_factory=rec.factory,
        default_method="GET",
        allow_body=False,
    )
    return handler, rec


def payload_of(result) -> dict[str, Any]:
    return json.loads(result.content)


# =========================================================================== 1. Schema/风险级
def test_read_and_write_schemas_are_isomorphic() -> None:
    """§4.2：写工具 schema 与读工具**同构** —— 只换 method 枚举、追加 body。

    同构不是「看起来像」：url/headers/timeout 三个子 schema 必须逐字段相等（同一个
    guard 的输入形状），``additionalProperties=false`` 与 ``required`` 也必须一致，
    否则模型可以用两套参数面绕过其中一侧的校验。
    """
    assert PARAMETERS["additionalProperties"] is False
    assert WRITE_PARAMETERS["additionalProperties"] is False
    assert PARAMETERS["required"] == ["url"] == WRITE_PARAMETERS["required"]
    for key in ("url", "headers", "timeout"):
        assert WRITE_PARAMETERS["properties"][key] == PARAMETERS["properties"][key], key
    # 读写方法集不相交，各自枚举被如实声明
    assert sorted(PARAMETERS["properties"]["method"]["enum"]) == sorted(http_policy.READ_ONLY_METHODS)
    assert sorted(WRITE_PARAMETERS["properties"]["method"]["enum"]) == sorted(http_policy.WRITE_METHODS)
    assert http_policy.READ_ONLY_METHODS.isdisjoint(http_policy.WRITE_METHODS)
    assert WRITE_PARAMETERS["properties"]["method"]["default"] == http_policy.DEFAULT_WRITE_METHOD
    assert WRITE_PARAMETERS["properties"]["method"]["default"] not in http_policy.READ_ONLY_METHODS
    # body 只在写工具侧，且上限与设计 §4.3 一致
    assert "body" not in PARAMETERS["properties"]
    assert WRITE_PARAMETERS["properties"]["body"]["maxLength"] == http_policy.MAX_REQUEST_BODY_BYTES
    assert http_policy.MAX_REQUEST_BODY_BYTES == 65536
    # 显式不接受的参数两侧都不存在（additionalProperties=false 才真正拒绝）
    for forbidden in ("proxy", "verify", "follow_redirects", "max_redirects", "resolve", "auth",
                      "cookies", "files", "stream"):
        assert forbidden not in PARAMETERS["properties"]
        assert forbidden not in WRITE_PARAMETERS["properties"]


def test_tool_specs_match_toolspec_contract() -> None:
    """两工具经 ``LocalTool.to_spec()`` 与 ``ToolSpec`` 契约一致（风险级服务端权威）。"""
    tools = build_http_tools(config_provider=lambda: {"tools": {"http_request": WRITE_ON}})
    specs = {spec.name: spec for spec in (tool.to_spec() for tool in tools)}

    assert set(specs) == {TOOL_NAME, WRITE_TOOL_NAME}
    read_spec, write_spec = specs[TOOL_NAME], specs[WRITE_TOOL_NAME]

    assert read_spec.server == write_spec.server == "builtin"
    assert read_spec.read_only is True and read_spec.read_only_evidence is True
    assert read_spec.effective_risk_level == "read_only"
    assert read_spec.parameters == PARAMETERS

    assert write_spec.read_only is False and write_spec.read_only_evidence is False
    assert write_spec.effective_risk_level == "privileged"
    assert write_spec.parameters == WRITE_PARAMETERS
    # 写工具必须被判定为写（DryRun mock 面 / 效果账本 / 未授权不下发都认这个口径）
    from runtime.tool_runtime import classify_tool_semantics

    semantics = classify_tool_semantics(builtin=[read_spec, write_spec])
    assert semantics.read_only == frozenset({TOOL_NAME})
    assert TOOL_NAME not in semantics.blocked
    assert WRITE_TOOL_NAME in semantics.blocked


def test_max_requests_per_run_matches_mode_ceiling() -> None:
    """预算与既有 MODE_LIMITS 对齐：默认出网上限 = complex 的工具批次数上限。"""
    assert http_policy.MAX_REQUESTS_PER_RUN == MODE_LIMITS["complex"]["max_tool_rounds"] == 8
    assert HttpPolicyConfig.from_config({}).max_requests_per_run == 8
    assert MAX_CONCURRENT_REQUESTS == 2


# =========================================================================== 2. 门控
@pytest.mark.parametrize(
    ("config", "expect_read", "expect_write", "expect_raw_allow"),
    [
        (None, False, False, False),
        ({}, False, False, False),
        ({"tools": {"http_request": {}}}, False, False, False),
        ({"tools": {"http_request": {"enabled": False, ALLOW_WRITE_CONFIG_KEY: True}}},
         False, False, True),
        ({"tools": {"http_request": {"enabled": True}}}, True, False, False),
        ({"tools": {"http_request": {"enabled": True, ALLOW_WRITE_CONFIG_KEY: False}}},
         True, False, False),
        ({"tools": {"http_request": {"enabled": True, ALLOW_WRITE_CONFIG_KEY: True}}},
         True, True, True),
        # 非布尔真值不算「开启」：字符串/数字都 fail-closed（配置写错 ≠ 意外开网）
        ({"tools": {"http_request": {"enabled": "true", ALLOW_WRITE_CONFIG_KEY: True}}},
         False, False, True),
        ({"tools": {"http_request": {"enabled": True, ALLOW_WRITE_CONFIG_KEY: "true"}}},
         True, False, False),
        ({"tools": {"http_request": {"enabled": True, ALLOW_WRITE_CONFIG_KEY: 1}}},
         True, False, False),
        # 段类型不对 → 关闭
        ({"tools": {"http_request": []}}, False, False, False),
        ({"tools": []}, False, False, False),
    ],
)
def test_tool_visibility_matrix(config, expect_read: bool, expect_write: bool,
                                expect_raw_allow: bool) -> None:
    assert http_request_enabled(config) is expect_read
    # ``http_allow_write`` 是**原始开关值**（配置怎么写就怎么读）；
    # 写工具真正生效还要读工具开启 → ``http_write_tool_enabled`` 才是权威闸门。
    assert http_allow_write(config) is expect_raw_allow
    assert http_write_tool_enabled(config) is expect_write

    tools = build_http_tools(config_provider=lambda: config)
    visible = {tool.name for tool in tools if tool.is_enabled(config)}
    assert (TOOL_NAME in visible) is expect_read
    assert (WRITE_TOOL_NAME in visible) is expect_write


def test_allow_write_off_hides_write_tool_but_keeps_read_tool() -> None:
    """卡片证伪点：「写未开不下发」—— 只有读工具进入工具目录。"""
    config = {"tools": {HTTP_REQUEST_CONFIG_KEY: READ_ONLY_ON}}
    visible = [tool for tool in build_http_tools(config_provider=lambda: config) if tool.is_enabled(config)]
    assert [tool.name for tool in visible] == [TOOL_NAME]
    # 写工具也不是「换个名字注册的只读工具」：谓词独立且默认关闭
    assert http_write_tool_enabled(None) is False


# =========================================================================== 3. 写工具执行（复用 W1-1 guard）
async def test_write_tool_actually_sends_post_with_body() -> None:
    payload, recorder = await run_write(
        {"url": "https://api.example.com/v1/items", "method": "POST", "body": '{"a": 1}'},
        recorder=Recorder([json_response({"id": 7}, status=201)]),
    )
    assert payload["ok"] is True, payload
    assert payload["response"]["status"] == 201
    assert payload["request"]["method"] == "POST"
    assert payload["notice"] == EXTERNAL_CONTENT_BANNER
    assert recorder.methods() == ["POST"]
    assert recorder.bodies() == [b'{"a": 1}']


async def test_write_tool_defaults_to_post() -> None:
    payload, recorder = await run_write({"url": "https://api.example.com/v1/items"})
    assert payload["ok"] is True, payload
    assert recorder.methods() == ["POST"]


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://127.0.0.1:8000/admin", "HTTP_BLOCKED_PORT"),
        ("http://10.0.0.5/api", "HTTP_BLOCKED_PRIVATE"),
        ("http://169.254.169.254/latest/meta-data/", "HTTP_BLOCKED_METADATA"),
        ("http://[::1]/", "HTTP_BLOCKED_PRIVATE"),
        ("http://localhost/docker", "HTTP_BLOCKED_PRIVATE"),
        ("http://2130706433/", "HTTP_BLOCKED_PRIVATE"),
    ],
)
async def test_write_tool_reuses_ssrf_guard_and_never_connects(url: str, expected: str) -> None:
    """写工具没有第二条放行通路：与读工具同一份拦截表，被拒即 0 连接。"""
    payload, recorder = await run_write({"url": url, "method": "POST", "body": "{}"})
    assert payload["ok"] is False
    assert payload["error_code"] == expected, payload
    assert recorder.requests == [], "被 SSRF 拦截的写请求绝不允许发起连接"


async def test_write_tool_refuses_read_only_method() -> None:
    payload, recorder = await run_write({"url": "https://api.example.com/x", "method": "GET"})
    assert payload["error_code"] == "HTTP_INVALID_METHOD"
    assert recorder.requests == []


async def test_read_tool_refuses_write_method_and_body() -> None:
    read_recorder = Recorder()
    read = await execute_http_request(
        arguments={"url": "https://api.example.com/x", "method": "DELETE"},
        policy=HttpPolicyConfig.from_config(None),
        resolver=public_resolver(),
        transport_factory=read_recorder.factory,
    )
    assert read["error_code"] == "HTTP_INVALID_METHOD"
    assert read_recorder.requests == []

    body_recorder = Recorder()
    read_with_body = await execute_http_request(
        arguments={"url": "https://api.example.com/x", "body": "{}"},
        policy=HttpPolicyConfig.from_config(None),
        resolver=public_resolver(),
        transport_factory=body_recorder.factory,
    )
    assert read_with_body["error_code"] == "HTTP_INVALID_ARGUMENT"
    assert "body" in read_with_body["message"]
    assert body_recorder.requests == []


@pytest.mark.parametrize(
    ("body", "expected"),
    [({"a": 1}, "HTTP_INVALID_ARGUMENT"), ("x" * (http_policy.MAX_REQUEST_BODY_BYTES + 1),
                                          "HTTP_INVALID_ARGUMENT")],
)
async def test_write_body_is_validated_before_network(body, expected: str) -> None:
    payload, recorder = await run_write(
        {"url": "https://api.example.com/x", "method": "POST", "body": body}
    )
    assert payload["error_code"] == expected
    assert recorder.requests == []


async def test_write_redirect_preserves_method_and_body_on_307() -> None:
    recorder = Recorder([
        redirect_response("https://api.example.com/v2/items", status=307),
        json_response({"ok": True}, status=200),
    ])
    payload, _ = await run_write(
        {"url": "https://api.example.com/v1/items", "method": "POST", "body": '{"a": 1}'},
        recorder=recorder,
    )
    assert payload["ok"] is True, payload
    assert recorder.methods() == ["POST", "POST"]
    assert recorder.bodies() == [b'{"a": 1}', b'{"a": 1}']


async def test_write_redirect_downgrades_to_get_on_303() -> None:
    recorder = Recorder([
        redirect_response("https://api.example.com/v2/items", status=303),
        json_response({"ok": True}),
    ])
    payload, _ = await run_write(
        {"url": "https://api.example.com/v1/items", "method": "POST", "body": '{"a": 1}'},
        recorder=recorder,
    )
    assert payload["ok"] is True, payload
    assert recorder.methods() == ["POST", "GET"]
    assert recorder.bodies() == [b'{"a": 1}', b""]


async def test_write_redirect_cross_origin_strips_credentials_and_rechecks_guard() -> None:
    recorder = Recorder([
        redirect_response("https://other.example.net/v2/items", status=307),
        json_response({"ok": True}),
    ])
    payload, _ = await run_write(
        {
            "url": "https://api.example.com/v1/items",
            "method": "POST",
            "body": "{}",
            "headers": {"Authorization": "Bearer TOPSECRET", "X-Trace": "1"},
        },
        recorder=recorder,
    )
    assert payload["ok"] is True, payload
    second = recorder.requests[1]
    assert "authorization" not in {name.lower() for name in second.headers}
    assert second.headers.get("x-trace") == "1"
    assert "TOPSECRET" not in json.dumps(payload)


# =========================================================================== 4. 预算（每次 run 上限 + 并发上限）
async def test_budget_exhausts_per_run_and_reports_error() -> None:
    budget = HttpCallBudget(max_requests=2)
    handler, recorder = write_handler(budget=budget)
    args = {"url": "https://api.example.com/x", "method": "POST"}

    first = await handler(dict(args), None)
    second = await handler(dict(args), None)
    third = await handler(dict(args), None)

    assert first.is_error is False and second.is_error is False
    assert third.is_error is True and third.error_code == http_policy.HTTP_BUDGET_EXCEEDED
    assert "上限 2 次" in payload_of(third)["message"]
    assert len(recorder.requests) == 2
    assert budget.used == 2  # 被拒的尝试不占额度


async def test_budget_is_shared_between_read_and_write_tools() -> None:
    """两个工具共享一份预算：读写各算一次，不能「换工具」翻倍额度。"""
    budget = HttpCallBudget(max_requests=2)
    read, read_recorder = read_handler(budget=budget)
    write, write_recorder = write_handler(budget=budget)

    assert (await read({"url": "https://api.example.com/r"}, None)).is_error is False
    assert (await write({"url": "https://api.example.com/w", "method": "POST"}, None)).is_error is False
    exceeded = await read({"url": "https://api.example.com/r2"}, None)

    assert exceeded.error_code == http_policy.HTTP_BUDGET_EXCEEDED
    assert len(read_recorder.requests) == 1 and len(write_recorder.requests) == 1


async def test_budget_limit_comes_from_effective_config() -> None:
    """预算上限读生效配置（``max_requests_per_run``），不是写死在工具里。"""
    config = {"tools": {"http_request": {"max_requests_per_run": 1}}}
    handler, recorder = read_handler(budget=HttpCallBudget(), config=config)
    assert (await handler({"url": "https://api.example.com/a"}, None)).is_error is False
    second = await handler({"url": "https://api.example.com/b"}, None)
    assert second.error_code == http_policy.HTTP_BUDGET_EXCEEDED
    assert len(recorder.requests) == 1


async def test_budget_resets_per_tool_set_and_by_explicit_reset() -> None:
    """「每次 run 重置」：新的工具集 = 新预算；同一实例也可显式 reset。"""
    config = {"tools": {"http_request": WRITE_ON}}
    first_tools = {tool.name: tool for tool in build_http_tools(config_provider=lambda: config)}
    second_tools = {tool.name: tool for tool in build_http_tools(config_provider=lambda: config)}
    assert first_tools[TOOL_NAME].handler is not second_tools[TOOL_NAME].handler

    budget = HttpCallBudget(max_requests=1)
    handler, recorder = read_handler(budget=budget)
    assert (await handler({"url": "https://api.example.com/a"}, None)).is_error is False
    assert (await handler({"url": "https://api.example.com/b"}, None)).error_code == (
        http_policy.HTTP_BUDGET_EXCEEDED
    )

    budget.reset(session_key="s1", run_id="run-2")
    assert budget.used == 0
    assert (await handler({"url": "https://api.example.com/c"}, None)).is_error is False
    assert len(recorder.requests) == 2


async def test_budget_caps_concurrent_outbound_requests() -> None:
    """§6：同批次并发上限 2 —— 4 个并发调用，峰值在飞数不超过 2。"""
    state = {"inflight": 0, "peak": 0}

    def factory(decision):
        class _Slow(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                state["inflight"] += 1
                state["peak"] = max(state["peak"], state["inflight"])
                try:
                    await asyncio.sleep(0.05)
                    return httpx.Response(200, json={"ok": True})
                finally:
                    state["inflight"] -= 1

        return _Slow()

    budget = HttpCallBudget(max_requests=8, max_concurrency=2)
    handler = make_http_handler(
        tool_name=TOOL_NAME,
        methods=http_policy.READ_ONLY_METHODS,
        config_provider=lambda: None,
        budget=budget,
        resolver=public_resolver(),
        transport_factory=factory,
    )
    results = await asyncio.gather(*[
        handler({"url": f"https://api.example.com/{index}"}, None) for index in range(4)
    ])
    assert all(result.is_error is False for result in results), [r.content for r in results]
    assert state["peak"] == 2
    assert budget.used == 4


# =========================================================================== 5. 服务级：下发/审批/DryRun
def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class InProcessServer:
    """真实进程内 mock LLM（OpenAI 兼容）：``/v1/execute`` 的 Provider 真实出网到它。"""

    def __init__(self, app: Any) -> None:
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self._app = app
        self._server: Any = None
        self._thread: threading.Thread | None = None

    def start(self) -> "InProcessServer":
        import uvicorn

        config = uvicorn.Config(
            self._app, host="127.0.0.1", port=self.port, log_level="error", lifespan="off",
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"{self.url}/health", timeout=0.5).status_code == 200:
                    return self
            except Exception:  # noqa: BLE001
                time.sleep(0.05)
        raise RuntimeError(f"mock-llm 启动超时: {self.url}")

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=10)


@pytest.fixture(scope="module")
def llm_server():
    server = InProcessServer(mock_llm.app).start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch: pytest.MonkeyPatch):
    mock_llm.app.state.requests = []
    mock_llm.app.state.scenario_override = "tool"
    mock_llm.app.state.tool_override = None
    mock_llm.app.state.tool_arguments = None
    clear_local_tools()
    monkeypatch.setenv("FA_RUNTIME_INTERNAL_TOKEN", RUNTIME_TOKEN)
    monkeypatch.setenv("FA_LAST_GOOD_PROBE", "0")
    monkeypatch.delenv("FA_MCP_URL", raising=False)
    monkeypatch.delenv("FA_MOCK_MCP_URL", raising=False)
    monkeypatch.delenv("FA_ALLOW_WRITE_TOOLS", raising=False)
    yield
    clear_local_tools()
    # mock_llm 的 ``app.state`` 是模块级全局：拆卸时复位，避免污染其它用例文件。
    mock_llm.app.state.scenario_override = None
    mock_llm.app.state.tool_override = None
    mock_llm.app.state.tool_arguments = None


def _build_runtime(tmp_path, llm_server, http_section: dict | None,
                   monkeypatch: pytest.MonkeyPatch):
    """构造 Runtime；``tools.http_request`` 直接注入生效配置。

    W1-3 才把该键写进配置 Schema，因此这里不去骗过 Schema 校验，而是注入
    **生效配置**（``effective_config`` 是 Runtime 读配置的唯一入口）。
    """
    store = RuntimeStateStore(tmp_path / "rt")
    body: dict[str, Any] = {
        "schema_version": "1.0",
        "runner": {"mode": "fast_tool", "max_model_calls": 3, "max_tool_rounds": 2},
        "provider": {"base_url": f"{llm_server.url}/v1", "model": "mock-small"},
    }
    store.apply_config(
        version_id="v-w12", version_no=1, sha256="w12", change_class="hot_reload", body=body,
    )
    effective = copy.deepcopy(body)
    if http_section is not None:
        effective["tools"] = {HTTP_REQUEST_CONFIG_KEY: dict(http_section)}
    monkeypatch.setattr(store, "effective_config", lambda: effective)
    app = create_runtime_app(store=store, state_dir=str(tmp_path / "rt"), enable_channels=False)
    return store, app


async def _post_execute(app, body: dict[str, Any]) -> httpx.Response:
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://runtime") as api:
            return await api.post(
                "/v1/execute", json=body, headers={"X-Runtime-Token": RUNTIME_TOKEN}
            )


def _execute_body(*, dry_run: bool = False) -> dict[str, Any]:
    return {
        "messages": [{"role": "user", "content": "帮我请求一个接口"}],
        "mode": "fast_tool",
        "tools": [],
        "max_model_calls": 3,
        "max_tool_rounds": 2,
        "timeout_seconds": 20,
        "dry_run": dry_run,
    }


def offered_tool_names() -> set[str]:
    """模型实际收到的工具 Schema（mock-llm 记录的真实请求体）。"""
    bodies = mock_llm.app.state.requests
    if not bodies:
        return set()
    return {
        str((item.get("function") or {}).get("name") or "")
        for item in bodies[0]["body"].get("tools") or []
    }


async def test_allow_write_off_hides_write_tool_from_model(
    tmp_path, llm_server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """端到端：配置只开读工具 + 环境允许写工具 → 模型只看到 ``http_request``。"""
    monkeypatch.setenv("FA_ALLOW_WRITE_TOOLS", "1")
    mock_llm.app.state.tool_override = WRITE_TOOL_NAME
    store, app = _build_runtime(tmp_path, llm_server, READ_ONLY_ON, monkeypatch)
    assert store.effective_config()["tools"][HTTP_REQUEST_CONFIG_KEY] == READ_ONLY_ON

    response = await _post_execute(app, _execute_body())
    assert response.status_code == 200, response.text
    names = offered_tool_names()
    assert TOOL_NAME in names, names
    assert WRITE_TOOL_NAME not in names, "未开 allow_write 时写工具不得下发"
    assert response.json().get("pending_tool_calls") == []


async def test_write_call_suspends_for_approval(
    tmp_path, llm_server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """写工具 privileged：执行前挂起（既有 ToolApprovalPolicy），0 真实出网。"""
    monkeypatch.setenv("FA_ALLOW_WRITE_TOOLS", "1")
    mock_llm.app.state.tool_override = WRITE_TOOL_NAME
    mock_llm.app.state.tool_arguments = {
        "url": f"http://127.0.0.1:{_free_port()}/write",
        "method": "POST",
        "body": '{"order": 1}',
    }
    _store, app = _build_runtime(tmp_path, llm_server, WRITE_ON, monkeypatch)

    response = await _post_execute(app, _execute_body())
    assert response.status_code == 200, response.text
    raw = response.json()

    assert WRITE_TOOL_NAME in offered_tool_names()
    assert raw["approval_required"] is True, raw
    assert raw["stop_reason"] == "approval_required"
    assert [item["name"] for item in raw["pending_tool_calls"]] == [WRITE_TOOL_NAME]
    assert raw["tool_results"] == [], "挂起 = 调用没有执行，绝不产生工具结果"


async def test_dry_run_mocks_write_tool_but_really_executes_read_tool(
    tmp_path, llm_server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DryRun 与既有语义对齐：写工具 mock（0 出网）、读工具真实执行（被 guard 拦）。"""
    monkeypatch.setenv("FA_ALLOW_WRITE_TOOLS", "1")

    # (1) 写工具：被 DryRunToolExecutor mock，不会出网
    mock_llm.app.state.tool_override = WRITE_TOOL_NAME
    mock_llm.app.state.tool_arguments = {"url": "https://api.example.com/orders", "method": "POST"}
    _store, app = _build_runtime(tmp_path / "write", llm_server, WRITE_ON, monkeypatch)
    response = await _post_execute(app, _execute_body(dry_run=True))
    assert response.status_code == 200, response.text
    data = response.json()
    summary = data["metadata"]["dry_run_summary"]
    assert data["metadata"]["dry_run"] is True
    assert summary["mocked_tools"] == [WRITE_TOOL_NAME], summary
    assert summary["side_effects"] == "suppressed"
    assert summary["real_read_calls"] == 0 and summary["failed_calls"] == 0
    assert data["approval_required"] is False, "Dry Run 的写调用不进入审批（没有真实写可批）"
    tool_messages = [
        str(message.get("content") or "")
        for message in mock_llm.app.state.requests[-1]["body"]["messages"]
        if message.get("role") == "tool"
    ]
    assert tool_messages and "此调用为 Dry Run 模拟" in tool_messages[-1]

    # (2) 读工具：Dry Run 下真实执行（这里被 SSRF guard 拦，说明确实走了执行器）
    mock_llm.app.state.requests = []
    mock_llm.app.state.tool_override = TOOL_NAME
    mock_llm.app.state.tool_arguments = {"url": "http://127.0.0.1:8000/health"}
    _store2, app2 = _build_runtime(tmp_path / "read", llm_server, READ_ONLY_ON, monkeypatch)
    response2 = await _post_execute(app2, _execute_body(dry_run=True))
    assert response2.status_code == 200, response2.text
    data2 = response2.json()
    tool_messages2 = [
        str(message.get("content") or "")
        for message in mock_llm.app.state.requests[-1]["body"]["messages"]
        if message.get("role") == "tool"
    ]
    assert tool_messages2, "读工具在 DryRun 下必须真实执行并回填结果"
    assert "HTTP_BLOCKED_PORT" in tool_messages2[-1], tool_messages2[-1]
    assert "Dry Run 模拟" not in tool_messages2[-1], "读工具不应被 mock"
    assert data2["metadata"]["dry_run_summary"]["mocked_write_calls"] == 0
    assert data2["metadata"]["dry_run_summary"]["failed_calls"] == 1
