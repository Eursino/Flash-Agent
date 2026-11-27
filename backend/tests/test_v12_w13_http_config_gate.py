"""v1.2 W1-3：``tools.http_request`` 配置 Schema + capability 门控 + 生效配置。

对应 ``docs/design/v1.2/02_http_tool.md`` §5.6（allow/deny 与端口）、§7（配置与兼容门控）、
§12.1（验收 3/4/9）、§12.2（证伪 9），以及卡片 ``t_5d434262`` 的三条范围：

| 范围 | 用例 |
|---|---|
| Schema：可选对象、默认关、值域/主机名/端口上限 | ``test_schema_*`` / ``test_host_*`` / ``test_*_bounds`` |
| effective + capability 门控（旧 Runtime 零破坏） | ``test_gating_*`` / ``test_effective_*`` |
| 契约自洽（sha 在门控**之后**计算）+ 上报能力 | ``test_effective_sha_*`` / ``test_capability_*`` |

口径说明：
- **配置本身**是断言依据（``config_errors`` 的错误清单/生效配置的 JSON），不采信「接口
  返回了某个字段」；
- 默认值是安全侧：段缺失 = 读工具关、写工具关、端口 80/443、超时/响应体只能收紧；
- ``denied_hosts`` 永远优先于 ``allowed_hosts``（运行期由 ``runtime.http_policy`` 判定）。
"""

from __future__ import annotations

import copy
import uuid
from datetime import datetime, timezone

import pytest

from console.db.models import Runtime
from console.services import config_service
from runtime import http_policy
from runtime.control_client import RuntimeClientConfig, RuntimeControlClient
from runtime.http_policy import HttpPolicyConfig
from runtime.http_tool import (
    HTTP_REQUEST_CONFIG_KEY,
    TOOL_NAME,
    WRITE_TOOL_NAME,
    http_allow_write,
    http_request_enabled,
    http_write_tool_enabled,
)
from shared.protocols import config_schema
from shared.protocols.config_schema import (
    HTTP_TOOL_CAPABILITY,
    config_errors,
    http_request_config_errors,
)

# --------------------------------------------------------------------------- 夹具构造
def base_body() -> dict:
    """最小合法配置体（关键字段齐全；**不含** ``tools.http_request``）。"""
    return {
        "schema_version": "1.0",
        "runner": {"mode": "fast_tool", "max_model_calls": 2, "max_tool_rounds": 1},
        "provider": {"base_url": "http://mock-llm:8090/v1", "model": "mock-small"},
    }


def body_with(section: dict | None = None, **extra: object) -> dict:
    body = base_body()
    tools: dict = {"allowed": [], "denied": [], "max_tools_per_request": 16}
    if section is not None:
        tools[HTTP_REQUEST_CONFIG_KEY] = section
    tools.update(extra)
    body["tools"] = tools
    return body


def errors_of(section: dict) -> list[str]:
    return config_errors(body_with(section))


def joined(errors: list[str]) -> str:
    return "\n".join(errors)


def now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def make_runtime(app, *, capabilities: list[str] | None = None) -> str:
    """建一台 Runtime（``capabilities`` = HELLO 上报的能力清单）。"""
    import json

    runtime_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        db.add(
            Runtime(
                id=runtime_id,
                node_id=None,
                name=f"rt-w13-{runtime_id[:8]}",
                status="online",
                runtime_version="0.1.0",
                protocol_version="1.0",
                capabilities_json=json.dumps(capabilities or [], ensure_ascii=False),
                created_at=now(),
                updated_at=now(),
            )
        )
        db.commit()
    return runtime_id


def publish_runtime_layer(app, runtime_id: str, body: dict, name: str = "w13-layer") -> str:
    with app.state.session_factory() as db:
        template = config_service.create_template(
            db, name=name, scope_type="runtime", scope_id=runtime_id, body=body, created_by=None
        )
        version = config_service.create_version(
            db, template_id=template.id, body=body, change_summary="w13", created_by=None
        )
        config_service.validate_version(db, version.id)
        config_service.publish_version(db, version_id=version.id, publisher_id="system")
        db.commit()
        return version.id


def effective_body(app, runtime_id: str) -> dict:
    with app.state.session_factory() as db:
        body = config_service.effective_config(db, runtime_id)
        db.commit()
    return body


HTTP_ON = {"enabled": True, "allowed_hosts": ["api.example.com"], "allowed_ports": [443]}
HTTP_WRITE_ON = {**HTTP_ON, "allow_write": True}


# --------------------------------------------------------------------------- Schema：默认关
def test_section_absent_is_valid_and_means_disabled() -> None:
    """旧配置（不带该键）必须继续合法 —— 兼容的前提，且语义是「关闭」。"""
    body = body_with()
    assert config_errors(body) == []
    assert http_request_enabled(body) is False
    assert http_allow_write(body) is False
    assert http_write_tool_enabled(body) is False


def test_full_valid_section_passes() -> None:
    section = {
        "enabled": True,
        "allow_write": False,
        "allowed_hosts": ["api.example.com", "*.trusted.example", "93.184.216.34"],
        "denied_hosts": ["*.internal.example", "metadata.google.internal"],
        "allowed_ports": [80, 443, 8443],
        "timeout_seconds": 10,
        "max_response_bytes": 262144,
        "max_redirects": 3,
        "max_requests_per_run": 8,
    }
    assert config_errors(body_with(section)) == []
    assert http_request_enabled(body_with(section)) is True


def test_policy_defaults_are_fail_closed() -> None:
    """段缺失时的运行期默认值：读关、写关、deny 空、端口 80/443、只读公网。"""
    policy = HttpPolicyConfig.from_config({})
    assert policy.allowed_hosts == ()
    assert policy.allowed_hosts_defined is False  # 空 = 公网任意（仍过 SSRF）
    assert policy.denied_hosts == ()
    assert policy.allowed_ports == (80, 443)
    assert policy.timeout_seconds == 10.0
    assert policy.max_response_bytes == 262144
    assert policy.max_redirects == 3
    assert policy.max_requests_per_run == 8


def test_policy_bounds_match_schema_constants() -> None:
    """Schema 值域常量与运行期硬上限**逐项同源**（两侧漂移 = 配置能存、运行时被夹紧）。"""
    assert config_schema.HTTP_REQUEST_PORTS_DEFAULT == http_policy.DEFAULT_ALLOWED_PORTS
    assert config_schema.HTTP_REQUEST_TIMEOUT_MAX == http_policy.MAX_TIMEOUT_SECONDS
    assert config_schema.HTTP_REQUEST_TIMEOUT_MIN == 1
    assert config_schema.HTTP_REQUEST_RESPONSE_BYTES_MAX == http_policy.MAX_RESPONSE_BYTES
    assert config_schema.HTTP_REQUEST_RESPONSE_BYTES_MIN == http_policy.MIN_RESPONSE_BYTES
    assert config_schema.HTTP_REQUEST_REDIRECTS_MAX == http_policy.MAX_REDIRECTS
    assert config_schema.HTTP_REQUEST_PER_RUN_MAX == http_policy.MAX_REQUESTS_PER_RUN * 2
    assert config_schema.HTTP_REQUEST_HOSTS_MAX_ITEMS == 64
    assert config_schema.HTTP_REQUEST_HOST_MAX_LENGTH == 253


def test_policy_reads_section_values() -> None:
    body = body_with(
        {
            "enabled": True,
            "allowed_hosts": ["API.Example.com"],
            "denied_hosts": ["*.internal.example"],
            "allowed_ports": [443, 8443],
            "timeout_seconds": 5,
            "max_response_bytes": 4096,
            "max_redirects": 1,
            "max_requests_per_run": 2,
        }
    )
    policy = HttpPolicyConfig.from_config(body)
    assert policy.allowed_hosts == ("api.example.com",)  # 归一后小写
    assert policy.allowed_hosts_defined is True
    assert policy.denied_hosts == ("*.internal.example",)
    assert policy.allowed_ports == (443, 8443)
    assert policy.timeout_seconds == 5.0
    assert policy.max_response_bytes == 4096
    assert policy.max_redirects == 1
    assert policy.max_requests_per_run == 2


# --------------------------------------------------------------------------- Schema：开关类型
@pytest.mark.parametrize("value", ["true", 1, 0, "yes", None])
def test_enabled_must_be_boolean(value) -> None:
    errors = errors_of({"enabled": value})
    assert errors, f"enabled={value!r} 应被 Schema 拒绝"
    assert "tools/http_request/enabled" in joined(errors)


@pytest.mark.parametrize("value", ["true", 1, "on"])
def test_allow_write_must_be_boolean(value) -> None:
    errors = errors_of({"allow_write": value})
    assert errors
    assert "tools/http_request/allow_write" in joined(errors)


def test_read_gate_requires_strict_true() -> None:
    """字符串 "true"/数字 1 这类「看起来像开」的值在运行期同样 fail-closed。"""
    for value in ("true", 1, "1", {}, None):
        body = body_with({"enabled": value})
        assert http_request_enabled(body) is False, value
    assert http_request_enabled(body_with({"enabled": True})) is True


def test_write_gate_requires_enabled_and_allow_write() -> None:
    """写工具三重闸门的后两重：``enabled`` **且** ``allow_write``（第三重是 FA_ALLOW_WRITE_TOOLS）。"""
    cases = [
        ({}, False, False),
        ({"enabled": True}, True, False),
        ({"allow_write": True}, False, False),
        ({"enabled": True, "allow_write": True}, True, True),
    ]
    for section, read_expected, write_expected in cases:
        body = body_with(section)
        assert http_request_enabled(body) is read_expected, section
        assert http_write_tool_enabled(body) is write_expected, section


def test_allow_write_alone_enables_nothing() -> None:
    """只写 ``allow_write: true``（漏了 enabled）不得开任何工具 —— 不允许「配错就开网」。"""
    body = body_with({"allow_write": True})
    assert config_errors(body) == []  # 合法配置
    assert http_request_enabled(body) is False
    assert http_write_tool_enabled(body) is False


# --------------------------------------------------------------------------- Schema：结构拒绝
def test_unknown_key_rejected() -> None:
    """显式不接受 proxy/verify/follow_redirects 等（§4.2 additionalProperties: false）。"""
    for key in ("proxy", "verify", "follow_redirects", "max_redirects_extra", "auth"):
        errors = errors_of({key: True})
        assert errors, key
        assert "tools/http_request" in joined(errors)


def test_section_must_be_object() -> None:
    body = base_body()
    body["tools"] = {HTTP_REQUEST_CONFIG_KEY: []}
    errors = config_errors(body)
    assert errors
    assert "tools/http_request" in joined(errors)


@pytest.mark.parametrize("ports", [[0], [65536], [-1], [443, 70000]])
def test_port_range_rejected(ports) -> None:
    errors = errors_of({"allowed_ports": ports})
    assert errors
    assert "tools/http_request/allowed_ports" in joined(errors)


@pytest.mark.parametrize("ports", [[], [80, 80], ["443"], [44.3], [True]])
def test_port_shape_rejected(ports) -> None:
    errors = errors_of({"allowed_ports": ports})
    assert errors, ports
    assert "tools/http_request/allowed_ports" in joined(errors)


@pytest.mark.parametrize("ports", [[80], [443], [80, 443], [1, 65535]])
def test_port_valid_values_accepted(ports) -> None:
    assert config_errors(body_with({"allowed_ports": ports})) == []


@pytest.mark.parametrize(
    "value,ok",
    [(0.5, False), (31, False), (0, False), (1, True), (30, True), (10.5, True)],
)
def test_timeout_bounds(value, ok) -> None:
    errors = errors_of({"timeout_seconds": value})
    if ok:
        assert errors == [], errors
    else:
        assert errors
        assert "tools/http_request/timeout_seconds" in joined(errors)


@pytest.mark.parametrize(
    "value,ok", [(1023, False), (262145, False), (0, False), (1024, True), (262144, True)]
)
def test_response_bytes_bounds(value, ok) -> None:
    """响应体上限**不可配置超过** 256 KiB（§4.3）。"""
    errors = errors_of({"max_response_bytes": value})
    if ok:
        assert errors == [], errors
    else:
        assert errors
        assert "tools/http_request/max_response_bytes" in joined(errors)


@pytest.mark.parametrize("value,ok", [(-1, False), (4, False), (0, True), (3, True)])
def test_redirect_bounds(value, ok) -> None:
    errors = errors_of({"max_redirects": value})
    if ok:
        assert errors == [], errors
    else:
        assert errors
        assert "tools/http_request/max_redirects" in joined(errors)


@pytest.mark.parametrize("value,ok", [(0, False), (17, False), (1, True), (16, True)])
def test_requests_per_run_bounds(value, ok) -> None:
    errors = errors_of({"max_requests_per_run": value})
    if ok:
        assert errors == [], errors
    else:
        assert errors
        assert "tools/http_request/max_requests_per_run" in joined(errors)


def test_hosts_count_limit() -> None:
    ok = [f"host{index}.example.com" for index in range(64)]
    assert config_errors(body_with({"allowed_hosts": ok})) == []
    too_many = ok + ["host64.example.com"]
    errors = errors_of({"allowed_hosts": too_many})
    assert errors
    assert "tools/http_request/allowed_hosts" in joined(errors)


def test_host_too_long_rejected() -> None:
    long_host = ("a" * 60 + ".") * 4 + "example.com"  # > 253
    assert len(long_host) > 253
    errors = errors_of({"denied_hosts": [long_host]})
    assert errors
    assert "tools/http_request/denied_hosts" in joined(errors)


# --------------------------------------------------------------------------- Schema：主机名语义
@pytest.mark.parametrize(
    "host",
    [
        "*",  # 裸通配
        "a*b.example.com",  # 中缀通配
        "example.*",  # 后缀通配
        "*.",  # 空前缀
        "*.exa*mple.com",  # 前缀里还有 *
        "https://api.example.com/v1",  # URL 当主机
        "http://api.example.com",
        "api.example.com:443",  # 带端口
        "api.example.com/path",  # 带路径
        "user@api.example.com",  # userinfo
        "[::1]",  # IPv6 字面量不是主机名
        "-bad.example.com",  # 标签以 - 开头
        "bad-.example.com",  # 标签以 - 结尾
        "a..b.example.com",  # 连续点
        ".example.com",  # 前导点
        "example.com.",  # 尾点（归一后可能与另一项重复）
        " api.example.com",  # 首尾空白
        "",
    ],
)
def test_host_format_rejected(host) -> None:
    errors = config_errors(body_with({"allowed_hosts": [host]}))
    assert errors, host
    assert "tools/http_request/allowed_hosts" in joined(errors)
    # 语义错误必须带稳定码（便于前端/日志分流），且必须是本项目自己的判定
    assert config_schema.HTTP_HOST_FORMAT_INVALID in joined(errors)


@pytest.mark.parametrize(
    "host",
    [
        "api.example.com",
        "*.example.com",
        "*.trusted.example.co.uk",
        "example",
        "ok_host.example.com",
        "93.184.216.34",
        "例子.测试",  # IDN（运行期归一 punycode）
        "API.Example.COM",  # 大小写不敏感
        "a",
    ],
)
def test_host_format_accepted(host) -> None:
    assert config_errors(body_with({"allowed_hosts": [host], "denied_hosts": [host]})) == []


def test_host_normalized_duplicate_rejected() -> None:
    errors = errors_of({"allowed_hosts": ["Example.com", "example.com"]})
    assert errors
    assert config_schema.HTTP_HOST_DUPLICATE in joined(errors)


def test_semantic_errors_do_not_duplicate_schema_errors() -> None:
    """同一处错误只有一种说法：``*`` 只由语义层报一次（JSON Schema 不重复报同一路径）。"""
    errors = config_errors(body_with({"allowed_hosts": ["*"]}))
    assert len(errors) == 1, errors


def test_allow_and_deny_may_overlap_and_deny_wins() -> None:
    """配置允许同时出现（deny 语义是覆盖），运行期 deny 优先 —— 不靠配置校验兜底。"""
    body = body_with(
        {
            "enabled": True,
            "allowed_hosts": ["*.example.com"],
            "denied_hosts": ["api.example.com"],
        }
    )
    assert config_errors(body) == []
    policy = HttpPolicyConfig.from_config(body)
    denied = http_policy.evaluate_url("https://api.example.com/v1/items", policy)
    assert denied.ok is False
    assert denied.code == http_policy.HTTP_BLOCKED_HOST


def test_allowlist_mode_rejects_unlisted_host() -> None:
    policy = HttpPolicyConfig.from_config(body_with({"allowed_hosts": ["api.example.com"]}))
    decision = http_policy.evaluate_url("https://other.example.com/", policy)
    assert decision.ok is False
    assert decision.code == http_policy.HTTP_BLOCKED_HOST


def test_semantic_validator_ignores_absent_section() -> None:
    assert http_request_config_errors(base_body()) == []
    assert http_request_config_errors(body_with()) == []


def test_partial_template_validation_also_rejects_bad_host() -> None:
    """单层模板（``partial=True``）也要拦：否则非法主机名能发布成功、运行期才失败。"""
    outcome = config_service.validate_config_body(
        {"tools": {HTTP_REQUEST_CONFIG_KEY: {"allowed_hosts": ["*"]}}}, partial=True
    )
    assert outcome.valid is False
    assert config_schema.HTTP_HOST_FORMAT_INVALID in "\n".join(outcome.errors)


def test_partial_template_validation_accepts_valid_section() -> None:
    outcome = config_service.validate_config_body(
        {"tools": {HTTP_REQUEST_CONFIG_KEY: dict(HTTP_ON)}}, partial=True
    )
    assert outcome.valid is True, outcome.errors


# --------------------------------------------------------------------------- 能力门控（Console）
def test_effective_config_strips_section_for_runtime_without_capability(app) -> None:
    runtime_id = make_runtime(app, capabilities=["flash", "mcp"])
    publish_runtime_layer(app, runtime_id, body_with(HTTP_ON))
    body = effective_body(app, runtime_id)
    tools = body.get("tools") or {}
    assert HTTP_REQUEST_CONFIG_KEY not in tools
    # 其余 tools 段原样保留（不能整段丢弃，否则会连带丢掉 allowed/denied）
    assert tools.get("allowed") == []
    assert tools.get("max_tools_per_request") == 16


def test_effective_config_keeps_section_for_capable_runtime(app) -> None:
    runtime_id = make_runtime(app, capabilities=["flash", HTTP_TOOL_CAPABILITY])
    publish_runtime_layer(app, runtime_id, body_with(HTTP_ON))
    body = effective_body(app, runtime_id)
    assert body["tools"][HTTP_REQUEST_CONFIG_KEY] == HTTP_ON


def test_gating_removes_empty_tools_key(app) -> None:
    """``tools`` 只含被剔除的段时整段消失（不留空对象给旧 Runtime 的白名单逻辑）。"""
    runtime_id = make_runtime(app, capabilities=[])
    body = base_body()
    body["tools"] = {HTTP_REQUEST_CONFIG_KEY: dict(HTTP_ON)}
    with app.state.session_factory() as db:
        gated = config_service.apply_capability_gating(
            db, runtime_id, copy.deepcopy(body)
        )
        db.commit()
    assert "tools" not in gated
    assert gated == base_body()


class _FakeRuntime:
    def __init__(self, raw) -> None:
        self.capabilities_json = raw


class _FakeDb:
    """最小替身：``capabilities_json`` 有 array CHECK 约束，非法值进不了库 —— 这里直接
    构造「库里有异常行」的场景，验证门控读取侧的 fail-closed（历史行/手工改库/迁移遗留）。"""

    def __init__(self, raw) -> None:
        self.raw = raw

    def get(self, model, key):  # noqa: ANN001
        return None if self.raw is None else _FakeRuntime(self.raw)


def test_gating_is_fail_closed_on_unparsable_capabilities() -> None:
    fake = _FakeDb("not-json")
    assert config_service.runtime_capabilities(fake, "rt-x") == set()
    body = body_with(HTTP_ON)
    gated = config_service.apply_capability_gating(fake, "rt-x", copy.deepcopy(body))
    assert HTTP_REQUEST_CONFIG_KEY not in (gated.get("tools") or {})


def test_gating_handles_non_list_capabilities() -> None:
    fake = _FakeDb('{"http_tool": true}')
    assert config_service.runtime_capabilities(fake, "rt-x") == set()
    gated = config_service.apply_capability_gating(fake, "rt-x", copy.deepcopy(body_with(HTTP_ON)))
    assert HTTP_REQUEST_CONFIG_KEY not in (gated.get("tools") or {})


def test_gating_handles_missing_capabilities_column() -> None:
    assert config_service.runtime_capabilities(_FakeDb(None), "rt-x") == set()


def test_gating_does_not_mutate_input_body(app) -> None:
    runtime_id = make_runtime(app, capabilities=[])
    body = body_with(HTTP_ON)
    snapshot = copy.deepcopy(body)
    with app.state.session_factory() as db:
        config_service.apply_capability_gating(db, runtime_id, body)
        db.commit()
    assert body == snapshot


def test_gating_is_noop_without_section(app) -> None:
    runtime_id = make_runtime(app, capabilities=[])
    body = body_with()
    with app.state.session_factory() as db:
        assert config_service.apply_capability_gating(db, runtime_id, body) is body
        db.commit()


def test_gating_noop_for_capable_runtime_returns_same_body(app) -> None:
    runtime_id = make_runtime(app, capabilities=[HTTP_TOOL_CAPABILITY])
    body = body_with(HTTP_ON)
    with app.state.session_factory() as db:
        assert config_service.apply_capability_gating(db, runtime_id, body) is body
        db.commit()


def test_old_runtime_effective_config_applies_cleanly(app) -> None:
    """验收 4：旧 Runtime 收到的生效配置里没有该段，且整份配置通过完整 Schema。"""
    runtime_id = make_runtime(app, capabilities=["flash", "mcp", "config_two_phase"])
    publish_runtime_layer(app, runtime_id, body_with({**HTTP_WRITE_ON, "allowed_ports": [443]}))
    body = effective_body(app, runtime_id)
    assert config_errors(body) == []
    assert HTTP_REQUEST_CONFIG_KEY not in (body.get("tools") or {})
    with app.state.session_factory() as db:
        outcome = config_service.validate_effective_config(db, runtime_id)
        db.commit()
    assert outcome.valid is True, outcome.errors


def test_capable_runtime_effective_config_applies_cleanly(app) -> None:
    runtime_id = make_runtime(app, capabilities=[HTTP_TOOL_CAPABILITY])
    publish_runtime_layer(app, runtime_id, body_with(HTTP_WRITE_ON))
    body = effective_body(app, runtime_id)
    assert config_errors(body) == []
    with app.state.session_factory() as db:
        outcome = config_service.validate_effective_config(db, runtime_id)
        db.commit()
    assert outcome.valid is True, outcome.errors


def test_effective_sha_is_computed_after_gating(app) -> None:
    """同一份配置、两台能力不同的机器 → 生效 sha 必须不同（sha 在门控**之后**算）。

    若门控发生在 ``body_sha256`` 之后，``desired_manifest.sha256`` 会与设备实际生效的
    body 对不上 → 灰度恒 ``sha_mismatch``。
    """
    capable = make_runtime(app, capabilities=[HTTP_TOOL_CAPABILITY])
    legacy = make_runtime(app, capabilities=["flash"])
    published = body_with(HTTP_ON)
    publish_runtime_layer(app, capable, published)
    publish_runtime_layer(app, legacy, published)
    with app.state.session_factory() as db:
        detail_capable = config_service.effective_config_detail(db, capable)
        detail_legacy = config_service.effective_config_detail(db, legacy)
        db.commit()
    assert detail_capable["sha256"] == config_service.body_sha256(detail_capable["body"])
    assert detail_legacy["sha256"] == config_service.body_sha256(detail_legacy["body"])
    assert detail_capable["sha256"] != detail_legacy["sha256"]


def test_effective_config_of_unknown_runtime_does_not_crash(app) -> None:
    """不存在的 Runtime：能力集为空 → 剔除（fail-closed），不抛异常。"""
    with app.state.session_factory() as db:
        gated = config_service.apply_capability_gating(db, "no-such-runtime", body_with(HTTP_ON))
        db.commit()
    assert HTTP_REQUEST_CONFIG_KEY not in (gated.get("tools") or {})


# --------------------------------------------------------------------------- 能力上报（Runtime）
def test_runtime_client_declares_capability_by_default() -> None:
    assert HTTP_TOOL_CAPABILITY in RuntimeClientConfig().capabilities


def test_runtime_ready_reports_capability(tmp_path, monkeypatch) -> None:
    """Runtime 侧：``/ready`` 的 capabilities 必须含 ``http_tool``，否则 Console 永不下发。"""
    import asyncio

    import httpx

    from runtime.config_store import RuntimeStateStore
    from runtime.service import create_app as create_runtime_app

    monkeypatch.setenv("FA_RUNTIME_INTERNAL_TOKEN", "w13-token")
    store = RuntimeStateStore(tmp_path / "rt")
    body = base_body()
    store.apply_config(
        version_id="v-w13", version_no=1, sha256="w13", change_class="hot_reload", body=body
    )
    app = create_runtime_app(store=store, state_dir=str(tmp_path / "rt"), enable_channels=False)

    async def call() -> dict:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://runtime") as api:
            response = await api.get("/ready")
        assert response.status_code == 200, response.text
        return response.json()

    payload = asyncio.run(call())
    assert HTTP_TOOL_CAPABILITY in payload["capabilities"]


def test_runtime_appends_capability_even_if_config_list_trimmed(tmp_path, monkeypatch) -> None:
    """运维/测试整体替换 ``RuntimeClientConfig.capabilities`` 时也要补齐（能力 = 实现）。"""
    import asyncio

    import httpx

    from runtime.config_store import RuntimeStateStore
    from runtime.service import create_app as create_runtime_app

    monkeypatch.setenv("FA_RUNTIME_INTERNAL_TOKEN", "w13-token")
    store = RuntimeStateStore(tmp_path / "rt")
    store.apply_config(
        version_id="v-w13b", version_no=1, sha256="w13b", change_class="hot_reload", body=base_body()
    )
    client = RuntimeControlClient(
        config=RuntimeClientConfig(console_url="http://127.0.0.1:9", capabilities=["flash"]),
        store=store,
    )
    app = create_runtime_app(
        store=store, client=client, state_dir=str(tmp_path / "rt"), enable_channels=False
    )

    async def call() -> dict:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://runtime") as api:
            response = await api.get("/ready")
        assert response.status_code == 200, response.text
        return response.json()

    payload = asyncio.run(call())
    assert HTTP_TOOL_CAPABILITY in payload["capabilities"]


# --------------------------------------------------------------------------- 下发（工具目录）
def test_default_off_hides_both_tools() -> None:
    from runtime.http_tool import build_http_tools

    tools = {tool.name: tool for tool in build_http_tools(config_provider=lambda: body_with())}
    assert set(tools) == {TOOL_NAME, WRITE_TOOL_NAME}
    assert all(not tool.is_enabled(body_with()) for tool in tools.values())


def test_enabled_offers_read_only_tool() -> None:
    from runtime.http_tool import build_http_tools

    body = body_with({"enabled": True})
    tools = {tool.name: tool for tool in build_http_tools(config_provider=lambda: body)}
    assert tools[TOOL_NAME].is_enabled(body) is True
    assert tools[WRITE_TOOL_NAME].is_enabled(body) is False


def test_allow_write_offers_write_tool() -> None:
    from runtime.http_tool import build_http_tools

    body = body_with(HTTP_WRITE_ON)
    tools = {tool.name: tool for tool in build_http_tools(config_provider=lambda: body)}
    assert tools[TOOL_NAME].is_enabled(body) is True
    assert tools[WRITE_TOOL_NAME].is_enabled(body) is True
    assert tools[WRITE_TOOL_NAME].read_only is False
