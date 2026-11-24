"""FR-012 真机口径：超时 / 取消 / 崩溃后业务写**恰好一次**。

审计缺口 G-14 的原话是「只有单测与 effect guard 代码，**无真机取消效果证据**」。
所以这里的断言不看「状态字段」，只看**业务系统里到底写了几笔**：

- 真实 Runtime app（uvicorn）+ 真实 HTTP mock-mcp（业务系统替身）；
- 写工具走生产链路：`/v1/execute` → FlashRunner（审批重放的固定 call_id）→
  `GuardedToolExecutor`（`runtime.effects.NonIdempotentWriteGuard`）→ MCP HTTP；
- 效果账本落在真实状态目录的 `effects.json`（重启后仍生效，就是「进程崩溃」
  之后重启读到的那份）；
- 「业务写次数」= mock-mcp 侧**到达过的** `create_ticket` 调用数 + 真正创建出的工单数。

固定 call_id 是必须的：模型每次生成的 call_id 都不同，用随机 id 重试必然被当成新写。
生产路径里「同一次写入的重试」本来就带原始 call_id（审批通过后的重放
``approved_tool_calls`` 用的就是原 id），这里复刻的正是这条路。
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn

from mocks import mock_llm, mock_mcp
from runtime.config_store import RuntimeStateStore
from runtime.effects import business_intent_key
from runtime.service import create_app as create_runtime_app

ROOT = Path(__file__).resolve().parents[1]
RUNTIME_TOKEN = "fr012-runtime-token"
CALL_ID = "call-fr012-fixed-1"
#: MINOR-1：审批凭据签名密钥必须是**跨进程**可复现的（崩溃用例会在子进程里起 Runtime），
#: 否则测试进程签发的凭据到了子进程就校验失败（403）。
os.environ.setdefault("FA_APPROVAL_SIGNING_KEY", "fr012-approval-signing-key")

WRITE_TOOL: dict[str, Any] = {
    "name": "create_ticket",
    "description": "创建工单（业务写）",
    "parameters": {"type": "object", "properties": {"title": {"type": "string"}}},
    "read_only": False,
    "risk_level": "business_write",
}


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _Server:
    def __init__(self, app: Any) -> None:
        self.app = app
        self.port = _free_port()
        self._server: uvicorn.Server | None = None
        self._task: asyncio.Task | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    async def start(self) -> None:
        config = uvicorn.Config(
            self.app, host="127.0.0.1", port=self.port, log_level="warning",
            lifespan="off", access_log=False,
        )
        self._server = uvicorn.Server(config)
        self._task = asyncio.create_task(self._server.serve(), name=f"uvicorn-{self.port}")
        for _ in range(400):
            if self._server.started:
                return
            await asyncio.sleep(0.02)
        raise TimeoutError(f"uvicorn 启动超时（port={self.port}）")

    async def stop(self) -> None:
        """真实停机：force_exit 会在途请求就地取消（等价容器被停止/进程被杀）。"""
        if self._server is not None:
            self._server.should_exit = True
            self._server.force_exit = True
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=10)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()
        self._server = None
        self._task = None


@dataclass
class _Stack:
    llm: _Server
    mcp: _Server
    runtime: _Server
    state_dir: Path
    store: RuntimeStateStore

    def write_body(self, *, delay: float, timeout: float, call_id: str = CALL_ID) -> dict[str, Any]:
        """生产写路径：审批已批准的固定 call_id 重放（+ 一次文本收尾）。"""
        approved = [
            {
                "id": call_id,
                "name": "create_ticket",
                "arguments": {"title": "FR-012 幂等验证", "_delay_seconds": delay},
            }
        ]
        # MINOR-1：重放必须带审批单凭据（approval_id + HMAC），否则 Runtime 403。
        from runtime.approvals import issue_approval_credential

        approval_id = "fr012-approval"
        return {
            "messages": [{"role": "user", "content": "帮我创建工单"}],
            "mode": "fast_tool",
            "tools": [WRITE_TOOL],
            "max_model_calls": 2,
            "max_tool_rounds": 1,
            "timeout_seconds": timeout,
            "approved_tool_calls": approved,
            "approval_id": approval_id,
            "approval_credential": issue_approval_credential(approval_id, approved),
            "write_enabled": True,
            "write_authorized": True,
        }

    @staticmethod
    def ledger_key(delay: float, *, session_key: str = "") -> str:
        """账本键是**业务意图基**（工具 + 规范化参数哈希 + 会话），不含 call id。"""
        return business_intent_key(
            "create_ticket",
            {"title": "FR-012 幂等验证", "_delay_seconds": delay},
            session_key=session_key or None,
        )

    async def execute(self, body: dict[str, Any], *, timeout: float = 60.0) -> httpx.Response:
        async with httpx.AsyncClient(timeout=timeout) as client:
            return await client.post(
                f"{self.runtime.url}/v1/execute", json=body,
                headers={"X-Runtime-Token": RUNTIME_TOKEN},
            )

    def ledger_entries(self) -> dict[str, Any]:
        path = self.state_dir / "effects.json"
        if not path.exists():
            return {}
        return (json.loads(path.read_text(encoding="utf-8")).get("entries") or {})

    def business_writes(self) -> list[dict[str, Any]]:
        """业务系统里真正落下的写：到达过的 create_ticket 调用 + 创建出的工单。"""
        started = [item for item in mock_mcp.app.state.started_calls
                   if item["name"] == "create_ticket"]
        return [{"attempts": len(started), "tickets": list(mock_mcp.app.state.tickets)}]


async def _start_runtime(state_dir: Path) -> tuple[_Server, RuntimeStateStore]:
    store = RuntimeStateStore(state_dir)
    app = create_runtime_app(store=store, client=None, state_dir=str(state_dir),
                            enable_channels=False)
    server = _Server(app)
    await server.start()
    return server, store


@pytest.fixture()
async def stack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    mock_llm.app.state.requests = []
    mock_llm.app.state.scenario_override = None  # 有 tool 消息就作答
    mock_llm.app.state.tool_override = None
    mock_mcp.app.state.calls = []
    mock_mcp.app.state.started_calls = []
    mock_mcp.app.state.tickets = {}

    llm = _Server(mock_llm.app)
    mcp = _Server(mock_mcp.app)
    await llm.start()
    await mcp.start()

    monkeypatch.setenv("FA_RUNTIME_INTERNAL_TOKEN", RUNTIME_TOKEN)
    monkeypatch.setenv("FA_MOCK_MCP_URL", f"{mcp.url}/mcp")
    monkeypatch.setenv("FA_ALLOW_WRITE_TOOLS", "1")
    monkeypatch.setenv("FA_LAST_GOOD_PROBE", "0")

    state_dir = tmp_path / "runtime"
    await asyncio.to_thread(_bootstrap_config, state_dir, f"{llm.url}/v1")
    runtime, store = await _start_runtime(state_dir)
    try:
        yield _Stack(llm=llm, mcp=mcp, runtime=runtime, state_dir=state_dir, store=store)
    finally:
        await runtime.stop()
        await llm.stop()
        await mcp.stop()


def _bootstrap_config(state_dir: Path, llm_base_url: str) -> None:
    store = RuntimeStateStore(state_dir)
    store.apply_config(
        version_id="v-fr012", version_no=1, sha256="0" * 64, change_class="hot_reload",
        body={
            "schema_version": "1.0",
            "provider": {"base_url": llm_base_url, "model": "mock-small"},
            "runner": {
                "engine": "flash", "mode": "fast_tool", "max_model_calls": 2,
                "max_tool_rounds": 1, "max_recovery_calls": 0,
            },
        },
    )


def _first_tool_result(data: dict[str, Any]) -> dict[str, Any]:
    assert data.get("tool_results"), data
    return data["tool_results"][0]


# ---------------------------------------------------------------------------
# 1. 基线：成功一次 + 同 call_id 重放（回放口径，业务写 1 次）
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_successful_write_replays_without_second_business_write(stack: _Stack) -> None:
    body = stack.write_body(delay=0.0, timeout=20)
    first = await stack.execute(body)
    assert first.status_code == 200, first.text
    first_data = first.json()
    assert _first_tool_result(first_data)["is_error"] is False
    assert first_data["stop_reason"] == "completed"
    assert first_data["engine"] == "flash"

    entries = stack.ledger_entries()
    assert entries[stack.ledger_key(0.0)]["status"] == "succeeded"
    before = stack.business_writes()
    assert before == [{"attempts": 1, "tickets": list(mock_mcp.app.state.tickets)}]
    assert len(before[0]["tickets"]) == 1

    # 重放同一 call_id：账本回放，业务系统不得出现第二次写
    second = await stack.execute(body)
    assert second.status_code == 200, second.text
    second_data = second.json()
    assert _first_tool_result(second_data)["is_error"] is False
    assert _first_tool_result(second_data)["call_id"] == CALL_ID
    after = stack.business_writes()
    assert after[0]["attempts"] == 1, f"重放期间业务系统收到第二次调用：{after}"
    assert len(after[0]["tickets"]) == 1


# ---------------------------------------------------------------------------
# 1b. MAJOR-2：换 call id 的同一业务意图 → 回放，绝不二次真实写
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_same_intent_with_new_call_id_replays_instead_of_writing_twice(
    stack: _Stack,
) -> None:
    """审查 C7 的回归：模型收到 ``EFFECT_OUTCOME_UNKNOWN`` 后自己重发（新 call id）。

    旧账本键 = ``工具名:call id``，换 id 就是"新写" → 业务系统收到第二笔。
    新键 = 工具 + 规范化参数哈希 + 会话，同一意图必然命中同一条账本记录。
    """
    body = stack.write_body(delay=0.0, timeout=20)
    first = await stack.execute(body)
    assert first.status_code == 200, first.text
    first_result = _first_tool_result(first.json())
    assert first_result["is_error"] is False
    assert len(mock_mcp.app.state.tickets) == 1

    # 同一意图、换一个 call id（模型自主重试的形态）
    retry_body = stack.write_body(delay=0.0, timeout=20, call_id="call-model-regenerated-2")
    assert retry_body["approved_tool_calls"][0]["id"] != CALL_ID
    second = await stack.execute(retry_body)
    assert second.status_code == 200, second.text
    second_result = _first_tool_result(second.json())

    # 回放的是同一结果（call_id 用本次请求的，内容来自账本）
    assert second_result["call_id"] == "call-model-regenerated-2"
    assert second_result["is_error"] is False
    assert len(mock_mcp.app.state.tickets) == 1, (
        f"换 call id 同意图竟然二次真实写：{mock_mcp.app.state.tickets}"
    )
    writes = stack.business_writes()
    assert writes[0]["attempts"] == 1, f"业务系统收到第二次调用：{writes}"

    # 不同会话 = 不同业务上下文，互不串账
    assert stack.ledger_key(0.0, session_key="channel|user|other-chat") != stack.ledger_key(0.0)


# ---------------------------------------------------------------------------
# 2. 超时：OUTCOME_UNKNOWN，重试被拒，业务写恰好 1 次
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_timeout_marks_unknown_and_never_writes_twice(stack: _Stack) -> None:
    # 运行超时 2s；业务系统 2.5s 才写完（写最终会落库，这正是"结果未知"的由来）
    body = stack.write_body(delay=2.5, timeout=2)
    timing_out = await stack.execute(body, timeout=30)
    assert timing_out.status_code == 200, timing_out.text
    timed = timing_out.json()
    assert timed["state"] == "timeout", timed
    assert timed["stop_reason"] == "timeout"

    # 账本口径：效果「未知」，不是失败也不是成功 —— 绝不自动重试
    key = stack.ledger_key(2.5)
    status = stack.ledger_entries().get(key, {}).get("status")
    assert status in {"started", "unknown"}, f"超时后账本状态异常：{status}"
    unknown = stack.ledger_entries()[key]
    assert unknown["error_code"] == "EFFECT_OUTCOME_UNKNOWN" or unknown["status"] == "started"

    # 立刻用同一 call_id 重试（业务系统可能还在写）→ 必须被拒
    retry = await stack.execute(body, timeout=30)
    assert retry.status_code == 200, retry.text
    retry_result = _first_tool_result(retry.json())
    assert retry_result["is_error"] is True
    assert retry_result["error_code"] == "EFFECT_OUTCOME_UNKNOWN"

    # 等业务系统把第一次写完成，再断言「恰好一次」
    await asyncio.sleep(2.8)
    writes = stack.business_writes()
    assert writes[0]["attempts"] == 1, f"超时后重复写了业务系统：{writes}"
    assert len(writes[0]["tickets"]) == 1, f"业务系统工单数应为 1：{writes}"
    assert stack.ledger_entries()[key]["status"] == "unknown"


# ---------------------------------------------------------------------------
# 3. 取消：请求被客户端取消 → 结果未知，重试被拒，业务写恰好 1 次
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_cancel_marks_unknown_and_never_writes_twice(stack: _Stack) -> None:
    body = stack.write_body(delay=2.0, timeout=30)
    task = asyncio.create_task(stack.execute(body, timeout=30))
    # 等业务系统真的收到调用（不是靠 sleep 猜）
    for _ in range(200):
        if any(item["name"] == "create_ticket" for item in mock_mcp.app.state.started_calls):
            break
        await asyncio.sleep(0.02)
    else:
        raise AssertionError("业务系统始终没收到写调用（取消测试无效）")

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    key = stack.ledger_key(2.0)
    status = stack.ledger_entries().get(key, {}).get("status")
    assert status in {"started", "unknown"}, f"取消后账本状态异常：{status}"

    retry = await stack.execute(body, timeout=30)
    retry_result = _first_tool_result(retry.json())
    assert retry_result["is_error"] is True
    assert retry_result["error_code"] == "EFFECT_OUTCOME_UNKNOWN"

    await asyncio.sleep(2.3)
    writes = stack.business_writes()
    assert writes[0]["attempts"] == 1, f"取消后重复写了业务系统：{writes}"
    assert len(writes[0]["tickets"]) == 1


# ---------------------------------------------------------------------------
# 5. 传输层超时（MCP_ERROR）不能被当成「明确失败」而放行重试
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_transport_error_on_write_is_unknown_not_failed(tmp_path: Path) -> None:
    """实测缺陷：MCP 写请求在 HTTP 层超时 → ``MCP_ERROR`` 曾被当作「明确失败」，
    账本条目被删除 → 重试真的写了第二笔业务。

    现在只有「请求根本没进业务逻辑」的错误码（未找到/未授权/审批拒绝）才允许重试，
    其余一律记 ``unknown``。"""
    from runtime.effects import EffectLedger, NonIdempotentWriteGuard
    from runtime.types import ToolCall, ToolResult

    ledger = EffectLedger(tmp_path / "effects.json")
    guard = NonIdempotentWriteGuard(ledger, is_write=lambda name: True)
    attempts: list[str] = []

    async def transport_timeout(call: ToolCall) -> ToolResult:
        attempts.append(call.id)
        return ToolResult(call_id=call.id, name=call.name, content="MCP 连接失败: timed out",
                          is_error=True, error_code="MCP_ERROR")

    call = ToolCall(id=CALL_ID, name="create_ticket", arguments={"title": "x"})
    first = await guard.execute_guarded(call, transport_timeout)
    assert first.is_error is True
    assert first.error_code == "EFFECT_OUTCOME_UNKNOWN"
    entry = ledger.get(business_intent_key("create_ticket", {"title": "x"}))
    assert entry is not None and entry.status == "unknown"

    second = await guard.execute_guarded(call, transport_timeout)
    assert second.error_code == "EFFECT_OUTCOME_UNKNOWN"
    assert attempts == [CALL_ID], "传输层超时后竟然重试了写调用"

    # 反过来：请求根本没进业务逻辑（未授权）→ 允许重试
    async def unauthorized(call: ToolCall) -> ToolResult:
        attempts.append(f"unauth-{call.id}")
        return ToolResult(call_id=call.id, name=call.name, content="工具未授权",
                          is_error=True, error_code="TOOL_NOT_AUTHORIZED")

    other = ToolCall(id="call-unauth", name="create_ticket", arguments={})
    await guard.execute_guarded(other, unauthorized)
    assert ledger.get(business_intent_key("create_ticket", {})) is None
    await guard.execute_guarded(other, unauthorized)
    assert attempts == [CALL_ID, "unauth-call-unauth", "unauth-call-unauth"]


# ---------------------------------------------------------------------------
# 6. 崩溃：写到一半 Runtime 进程被 SIGKILL → 重启后同 call_id 必须拒写
# ---------------------------------------------------------------------------
async def _spawn_runtime(state_dir: Path) -> tuple[subprocess.Popen, str]:
    """真实子进程 Runtime（uvicorn）。崩溃必须用真进程：进程内"停机"会走优雅取消，
    账本会被写成 unknown/succeeded，测不到「硬崩溃后账本只剩 started」的情形。"""
    port = _free_port()
    env = {
        **os.environ,
        "FA_RUNTIME_STATE_DIR": str(state_dir),
        "FA_RUNTIME_INTERNAL_TOKEN": RUNTIME_TOKEN,
        "FA_MOCK_MCP_URL": os.environ.get("FA_MOCK_MCP_URL", ""),
        "FA_ALLOW_WRITE_TOOLS": "1",
        "FA_LAST_GOOD_PROBE": "0",
        "FA_CONTROL_ENABLED": "0",
        "PYTHONUNBUFFERED": "1",
    }
    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "runtime.service:app",
         "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
        cwd=str(ROOT), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    url = f"http://127.0.0.1:{port}"
    for _ in range(300):
        if process.poll() is not None:
            raise RuntimeError("runtime 子进程启动即退出")
        try:
            async with httpx.AsyncClient(timeout=1) as client:
                response = await client.get(f"{url}/health")
            if response.status_code == 200:
                return process, url
        except httpx.HTTPError:
            pass
        await asyncio.sleep(0.05)
    process.kill()
    raise TimeoutError("runtime 子进程启动超时")


@pytest.mark.asyncio
async def test_crash_mid_write_does_not_duplicate_on_restart(stack: _Stack) -> None:
    body = stack.write_body(delay=6.0, timeout=30)
    process, url = await _spawn_runtime(stack.state_dir)
    request_task = asyncio.create_task(_post_execute(url, body, timeout=30))
    try:
        for _ in range(400):
            if any(item["name"] == "create_ticket" for item in mock_mcp.app.state.started_calls):
                break
            await asyncio.sleep(0.02)
        else:
            raise AssertionError("业务系统始终没收到写调用（崩溃测试无效）")

        key = stack.ledger_key(6.0)
        assert stack.ledger_entries().get(key, {}).get("status") == "started"

        # 硬崩溃：SIGKILL（没有 lifespan 关闭、没有取消清理、没有终态写回）
        process.kill()
        process.wait(timeout=10)
        with pytest.raises((httpx.HTTPError, asyncio.CancelledError, RuntimeError)):
            await request_task

        # 业务系统那边第一次写仍会落地（结果未知的由来）；等它完成
        await asyncio.sleep(6.5)
        after_crash = stack.business_writes()
        assert after_crash[0]["attempts"] == 1, f"崩溃后业务系统收到重复调用：{after_crash}"
        assert len(after_crash[0]["tickets"]) == 1
        # 账本里没有终态：仍是 started（重启后必须按"结果未知"处理，绝不当成没执行过）
        assert stack.ledger_entries()[key]["status"] == "started"

        # 重启 Runtime（同一状态目录 = 同一卷），用同一 call_id 重试
        restarted_process, restarted_url = await _spawn_runtime(stack.state_dir)
        try:
            retry = await _post_execute(restarted_url, body, timeout=30)
            assert retry.status_code == 200, retry.text
            retry_result = _first_tool_result(retry.json())
            assert retry_result["is_error"] is True, f"崩溃重启后竟然又写了一次：{retry_result}"
            assert retry_result["error_code"] == "EFFECT_OUTCOME_UNKNOWN"
        finally:
            restarted_process.kill()
            restarted_process.wait(timeout=10)

        final = stack.business_writes()
        assert final[0]["attempts"] == 1, f"崩溃重启后重复写了业务系统：{final}"
        assert len(final[0]["tickets"]) == 1
        assert stack.ledger_entries()[key]["status"] == "started"
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)


async def _post_execute(url: str, body: dict[str, Any], *, timeout: float) -> httpx.Response:
    async with httpx.AsyncClient(timeout=timeout) as client:
        return await client.post(
            f"{url}/v1/execute", json=body, headers={"X-Runtime-Token": RUNTIME_TOKEN}
        )
