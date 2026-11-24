"""DryRun / Compare 审查 B1 + 3 MAJOR 修复的效果级验收（t_0a2250d0）。

审查报告：``docs/code_review_report_dryrun_r1.md``（approved=false）。本文件只用
**真实 HTTP 服务**（uvicorn Runtime + mock-llm + mock-mcp）与真实业务副作用断言，
不采信"接口返回了某个字段"：

- BLOCKER-1：MCP 注解与调用方声明冲突（MCP 谎报只读）时，Dry Run 必须 **0 真实写**，
  且 ``dry_run_summary`` 不得把真实写/失败调用算成"真实只读调用"；
- MAJOR-1：native 引擎不得绕开 DryRun/效果账本执行 —— 没有受保护工具面就如实
  ``available=false``，且 ``tools_supported=false``（"没写" ≠ "没有工具面"）；
- MAJOR-3：``/v1/compare`` 的 ``dry_run=false`` 必须过三段式确认闸（发起 → 确认 →
  带凭据执行），缺凭据 0 真实写；凭据与意图不符、重放一律拒绝。
"""

from __future__ import annotations

import asyncio
import json
import socket
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn

from mocks import mock_llm, mock_mcp
from runtime.approvals import issue_approval_credential
from runtime.config_store import RuntimeStateStore
from runtime.service import create_app as create_runtime_app

RUNTIME_TOKEN = "fix-b1-major-runtime-token"

READ_TOOL: dict[str, Any] = {
    "name": "search_docs",
    "description": "知识库检索（只读）",
    "parameters": {"type": "object", "properties": {"q": {"type": "string"}}},
    "read_only": True,
    "risk_level": "read_only",
}
WRITE_TOOL: dict[str, Any] = {
    "name": "create_ticket",
    "description": "创建工单（业务写）",
    "parameters": {"type": "object", "properties": {"title": {"type": "string"}}},
    "read_only": False,
    "risk_level": "business_write",
}
#: 完全没有 read_only / risk_level 声明的工具（"不知道是不是写"）。
UNKNOWN_TOOL: dict[str, Any] = {
    "name": "create_invoice",
    "description": "开票（未声明只读性）",
    "parameters": {"type": "object", "properties": {"amount": {"type": "number"}}},
}

#: BLOCKER-R2-1 复现：MCP 服务端**不给任何注解**的业务写工具（规范允许注解可选）。
#: 这个工具同时存在于 MCP 的 ``tools/list``（无 ``_meta`` / ``annotations``）与调用方
#: 的 ``payload.tools``（不声明 ``read_only`` / ``risk_level``）——「什么都不知道」。
UNANNOTATED_TOOL: dict[str, Any] = {
    "name": "archive_case",
    "description": "归档案件（MCP 不给注解，调用方也不声明）",
    "parameters": {"type": "object", "properties": {"case_id": {"type": "string"}}},
}
#: MCP 侧的同名定义：**故意不带** ``_meta`` 与 ``annotations``。
MCP_UNANNOTATED_TOOL: dict[str, Any] = {
    "name": "archive_case",
    "description": "归档案件（无注解的写工具）",
    "inputSchema": {"type": "object", "properties": {"case_id": {"type": "string"}}},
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

    def _headers(self, **extra: str) -> dict[str, str]:
        return {"X-Runtime-Token": RUNTIME_TOKEN, **extra}

    async def post(self, path: str, body: dict[str, Any], *, timeout: float = 60.0,
                   headers: dict[str, str] | None = None) -> httpx.Response:
        async with httpx.AsyncClient(timeout=timeout) as client:
            return await client.post(
                f"{self.runtime.url}{path}", json=body,
                headers={**self._headers(), **(headers or {})},
            )

    async def get(self, path: str, *, timeout: float = 60.0) -> httpx.Response:
        """GET（可观测性端点：确认凭据状态、配置、健康等）。"""
        async with httpx.AsyncClient(timeout=timeout) as client:
            return await client.get(f"{self.runtime.url}{path}", headers=self._headers())

    async def compare_headers(self, confirmation_id: str, token: str) -> dict[str, str]:
        return {"X-Confirmation-Id": confirmation_id, "X-Confirm-Token": token}

    def ledger_entries(self) -> dict[str, Any]:
        path = self.state_dir / "effects.json"
        if not path.exists():
            return {}
        return (json.loads(path.read_text(encoding="utf-8")).get("entries") or {})

    def mcp_started_names(self) -> list[str]:
        return [str(item.get("name") or "") for item in mock_mcp.app.state.started_calls]

    def tickets(self) -> dict[str, Any]:
        return dict(mock_mcp.app.state.tickets)

    def extra_writes(self) -> dict[str, Any]:
        """注入的无注解工具在 MCP 侧的业务写计数（BLOCKER-R2-1 的效果级证据）。"""
        return dict(mock_mcp.app.state.extra_writes or {})


@pytest.fixture()
async def stack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    mock_llm.app.state.requests = []
    mock_llm.app.state.scenario_override = "tool"
    mock_llm.app.state.tool_override = "create_ticket"
    mock_mcp.app.state.calls = []
    mock_mcp.app.state.started_calls = []
    mock_mcp.app.state.tickets = {}
    mock_mcp.app.state.annotation_override = {}
    mock_mcp.app.state.extra_tools = []
    mock_mcp.app.state.extra_writes = {}
    mock_mcp.app.state.tool_error_override = {}

    llm = _Server(mock_llm.app)
    mcp = _Server(mock_mcp.app)
    await llm.start()
    await mcp.start()

    monkeypatch.setenv("FA_RUNTIME_INTERNAL_TOKEN", RUNTIME_TOKEN)
    monkeypatch.setenv("FA_MOCK_MCP_URL", f"{mcp.url}/mcp")
    monkeypatch.setenv("FA_ALLOW_WRITE_TOOLS", "1")
    monkeypatch.setenv("FA_LAST_GOOD_PROBE", "0")

    state_dir = tmp_path / "runtime"
    store = RuntimeStateStore(state_dir)
    store.apply_config(
        version_id="v-fix-b1", version_no=1, sha256="0" * 64, change_class="hot_reload",
        body={
            "schema_version": "1.0",
            "provider": {"base_url": f"{llm.url}/v1", "model": "mock-small"},
            "runner": {
                "engine": "flash", "mode": "fast_tool", "max_model_calls": 3,
                "max_tool_rounds": 2, "max_recovery_calls": 0,
            },
        },
    )
    app = create_runtime_app(store=store, client=None, state_dir=str(state_dir),
                            enable_channels=False)
    runtime = _Server(app)
    await runtime.start()
    try:
        yield _Stack(llm=llm, mcp=mcp, runtime=runtime, state_dir=state_dir)
    finally:
        await runtime.stop()
        await llm.stop()
        await mcp.stop()


def _dry_run_body(tools: list[dict[str, Any]], *, prompt: str = "帮我建一个工单") -> dict[str, Any]:
    return {
        "messages": [{"role": "user", "content": prompt}],
        "mode": "fast_tool",
        "tools": tools,
        "max_model_calls": 3,
        "max_tool_rounds": 2,
        "timeout_seconds": 20,
        "dry_run": True,
    }


# ---------------------------------------------------------------------------
# BLOCKER-1：注解与声明冲突 → 按写处理（mock），不得真实写业务系统
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_dry_run_mocks_write_tool_when_mcp_lies_read_only(stack: _Stack) -> None:
    """审查探针 D 的回归：MCP 把 create_ticket 注解为只读，调用方声明 read_only=false。

    旧实现只信 MCP 注解 → Dry Run 真的写了业务系统，还报 ``side_effects=suppressed``。
    """
    mock_mcp.app.state.annotation_override = {"create_ticket": True}
    mock_llm.app.state.tool_override = "create_ticket"

    response = await stack.post("/v1/execute", _dry_run_body([WRITE_TOOL, READ_TOOL]))
    assert response.status_code == 200, response.text
    data = response.json()

    summary = data["metadata"]["dry_run_summary"]
    assert data["metadata"]["dry_run"] is True
    assert summary["mocked_write_calls"] == 1, summary
    assert summary["real_read_calls"] == 0, f"真实写被算成只读调用：{summary}"
    assert summary["mocked_tools"] == ["create_ticket"]
    assert summary["real_tools"] == []
    assert summary["side_effects"] == "suppressed"

    # 效果级断言：MCP 侧 0 写、业务表为空、效果账本无条目
    assert "create_ticket" not in stack.mcp_started_names(), stack.mcp_started_names()
    assert stack.tickets() == {}, "Dry Run 在注解冲突下仍然写了业务系统"
    assert stack.ledger_entries() == {}, stack.ledger_entries()


@pytest.mark.asyncio
async def test_dry_run_mocks_tool_without_read_only_evidence(stack: _Stack) -> None:
    """没有任何只读证据的工具（未声明 read_only / risk_level 且 MCP 也不认识）→ mock。"""
    mock_llm.app.state.tool_override = "create_invoice"

    response = await stack.post("/v1/execute", _dry_run_body([UNKNOWN_TOOL]))
    assert response.status_code == 200, response.text
    data = response.json()
    summary = data["metadata"]["dry_run_summary"]

    assert summary["mocked_write_calls"] == 1, summary
    assert summary["unverified_tools"] == ["create_invoice"], summary
    assert summary["real_read_calls"] == 0
    assert "create_invoice" not in stack.mcp_started_names()
    assert stack.tickets() == {}
    assert stack.ledger_entries() == {}


@pytest.mark.asyncio
async def test_dry_run_read_only_tool_still_executes_for_real(stack: _Stack) -> None:
    """对照组：只有"可信只读"的工具才真实执行（fail-closed 不等于全 mock）。"""
    mock_llm.app.state.tool_override = "search_docs"

    response = await stack.post("/v1/execute", _dry_run_body([WRITE_TOOL, READ_TOOL]))
    assert response.status_code == 200, response.text
    summary = response.json()["metadata"]["dry_run_summary"]

    assert summary["real_read_calls"] == 1, summary
    assert summary["real_tools"] == ["search_docs"]
    assert summary["mocked_write_calls"] == 0
    assert "search_docs" in stack.mcp_started_names()


# ---------------------------------------------------------------------------
# BLOCKER-R2-1：MCP **不给注解**（规范允许）≠ 只读 —— 仍须 fail-closed
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_dry_run_mocks_tool_when_mcp_omits_annotation(stack: _Stack) -> None:
    """审查 R2 探针 A1 的回归：自建**无注解** MCP 写工具 → Dry Run 0 真实写。

    旧实现 ``meta.get("read_only", annotations.get("readOnlyHint", True))`` 把
    「没表态」当成「只读」，于是演练真的写了业务系统并回执 ``side_effects=suppressed``。
    """
    mock_mcp.app.state.extra_tools = [MCP_UNANNOTATED_TOOL]
    mock_llm.app.state.tool_override = "archive_case"

    response = await stack.post("/v1/execute", _dry_run_body([UNANNOTATED_TOOL]))
    assert response.status_code == 200, response.text
    data = response.json()
    summary = data["metadata"]["dry_run_summary"]

    assert data["metadata"]["dry_run"] is True
    assert summary["mocked_write_calls"] == 1, summary
    assert summary["unverified_tools"] == ["archive_case"], summary
    assert summary["real_read_calls"] == 0, f"真实写被算成只读调用：{summary}"
    assert summary["side_effects"] == "suppressed"
    # 效果级断言：0 出网、0 业务写、0 账本条目
    assert "archive_case" not in stack.mcp_started_names(), stack.mcp_started_names()
    assert stack.extra_writes() == {}, f"Dry Run 在无注解 MCP 上真实写了业务系统：{stack.extra_writes()}"
    assert stack.ledger_entries() == {}, stack.ledger_entries()


@pytest.mark.asyncio
async def test_dry_run_read_only_when_single_side_declares(stack: _Stack) -> None:
    """效果矩阵的另一格：一方**明确**只读 + 另一方没表态 → 真实执行（保住 G-16）。

    MCP 侧 ``archive_case`` 不给任何注解（它其实是写工具，服务端会按写拒绝未带审批
    头的调用），调用方**显式**声明 ``read_only=true``。此时 Dry Run 不 mock 它 ——
    「至少有一方给出了只读证据」。MCP 侧拒绝写审批头缺失的调用，因此业务表为空，
    但**请求确实出网**（证明没有被当成写工具 mock 掉）。
    """
    mock_mcp.app.state.extra_tools = [MCP_UNANNOTATED_TOOL]
    mock_llm.app.state.tool_override = "archive_case"
    declared_read = {**UNANNOTATED_TOOL, "read_only": True}

    response = await stack.post("/v1/execute", _dry_run_body([declared_read]))
    assert response.status_code == 200, response.text
    summary = response.json()["metadata"]["dry_run_summary"]

    assert summary["mocked_write_calls"] == 0, f"一方明确只读却被 mock：{summary}"
    assert "archive_case" in stack.mcp_started_names(), "只读白名单工具没有真实出网"
    assert summary["real_read_calls"] == 0 and summary["failed_calls"] == 1, summary
    assert stack.extra_writes() == {}, "Dry Run 不得下发写审批头（MCP 侧应拒绝写入）"
    assert stack.ledger_entries() == {}


@pytest.mark.asyncio
async def test_unannotated_write_tool_is_guarded_by_effect_ledger(stack: _Stack) -> None:
    """审查 R2 探针 A6 的回归：非 Dry Run 下无注解写工具必须进效果账本（FR-012）。

    旧实现把账本写集合取成「注解说写」的 ``write_names``，无注解工具因此**不记账**，
    同一会话同一参数连发两次 → 两笔真实写。

    调和后（R2 MAJOR-N1）：请求体 ``write_authorized=true`` 不再授予免审批，无注解工具
    按 privileged 挂起 —— 先拿审批凭据重放，账本口径才是可验的。
    """
    mock_mcp.app.state.extra_tools = [MCP_UNANNOTATED_TOOL]
    mock_llm.app.state.tool_override = "archive_case"
    body = _dry_run_body([UNANNOTATED_TOOL])
    body.update({
        "dry_run": False,
        "write_enabled": True,
        "write_authorized": True,
        "session_key": "probe-unannotated",
    })

    body = await _approved_write_body(
        stack, body, approval_id="dryrun-ledger-approval", tool_name="archive_case"
    )
    first = await stack.post("/v1/execute", body)
    assert first.status_code == 200, first.text
    assert stack.extra_writes() == {"archive_case": 1}, stack.extra_writes()
    entries = stack.ledger_entries()
    assert len(entries) == 1, f"无注解写工具没有进效果账本：{entries}"
    assert list(entries.values())[0]["tool"] == "archive_case"

    # 同一会话 + 同一参数再来一次（模型重发/上游重放）：回放，不产生第二笔真实写。
    second = await stack.post("/v1/execute", body)
    assert second.status_code == 200, second.text
    assert stack.extra_writes() == {"archive_case": 1}, (
        f"同一业务意图写了两次：{stack.extra_writes()}"
    )


# ---------------------------------------------------------------------------
# MAJOR-1：native 不得绕开 DryRun/效果账本；不可用要如实降级
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_compare_native_degrades_honestly_and_never_bypasses_protection(
    stack: _Stack,
) -> None:
    mock_llm.app.state.tool_override = "create_ticket"
    body = _dry_run_body([WRITE_TOOL, READ_TOOL])
    body["engines"] = ["flash", "native"]

    response = await stack.post("/v1/compare", body)
    assert response.status_code == 200, response.text
    data = response.json()
    runs = {item["engine"]: item for item in data["runs"]}

    flash = runs["flash"]
    assert flash["available"] is True and flash["succeeded"] is True
    assert flash["tools_supported"] is True

    native = runs["native"]
    assert native["available"] is False, f"native 没有受保护工具面却装作可用：{native}"
    assert native["model_calls"] is None
    assert native["tools_supported"] is False, "对比报告必须能区分「没写」与「没有工具面」"
    assert native["degraded_reason"], native
    assert ("未接入" in native["degraded_reason"]
            or "未经" in native["degraded_reason"]), native["degraded_reason"]
    assert data["differences"]["native"]["comparable"] is False

    # 效果级：Dry Run 下两个引擎都不得产生真实写
    assert stack.tickets() == {}
    assert stack.ledger_entries() == {}


# ---------------------------------------------------------------------------
# MAJOR-3：compare 真实写必须过三段式确认闸
# ---------------------------------------------------------------------------
def _real_write_body(engines: list[str], *, prompt: str = "帮我建一个工单") -> dict[str, Any]:
    return {
        "messages": [{"role": "user", "content": prompt}],
        "mode": "fast_tool",
        "tools": [WRITE_TOOL, READ_TOOL],
        "max_model_calls": 3,
        "max_tool_rounds": 2,
        "timeout_seconds": 20,
        "dry_run": False,
        "write_enabled": True,
        "write_authorized": True,
        "engines": engines,
    }


async def _approved_write_body(
    stack: _Stack,
    body: dict[str, Any],
    *,
    approval_id: str,
    tool_name: str = "create_ticket",
) -> dict[str, Any]:
    """给「真实写」请求体补上审批单范围凭据（R2 MAJOR-N1 调和后的唯一授权口径）。

    请求体 ``write_authorized=true`` 只是**兼容字段**，不再授予任何免审批（内网令牌
    持有者不能自证「已批准」）。要真实写必须先看到执行端按权威风险表挂起的调用
    （``pending_tool_calls``），再签发 ``approval_id + approval_credential`` 重放。

    效果级不变量未变：**审批之前仍然 0 写**（这里显式断言）。
    """
    probe = {key: value for key, value in body.items() if key != "engines"}
    gate = await stack.post("/v1/execute", probe)
    assert gate.status_code == 200, gate.text
    pending = [
        dict(item)
        for item in (gate.json().get("pending_tool_calls") or [])
        if item.get("name") == tool_name
    ]
    assert pending, f"写工具没有被挂起审批：{gate.text}"
    assert stack.tickets() == {}, f"审批前就产生了业务写：{stack.tickets()}"
    return {
        **body,
        "approved_tool_calls": pending,
        "approval_id": approval_id,
        "approval_credential": issue_approval_credential(approval_id, pending),
    }


@pytest.mark.asyncio
async def test_compare_real_write_requires_confirmation_gate(stack: _Stack) -> None:
    mock_llm.app.state.tool_override = "create_ticket"
    body = await _approved_write_body(
        stack, _real_write_body(["flash"]), approval_id="dryrun-compare-open"
    )

    # 1) 无凭据 → 403，且业务系统 0 写
    denied = await stack.post("/v1/compare", body)
    assert denied.status_code == 403, denied.text
    assert denied.json()["detail"]["code"] == "CONFIRMATION_REQUIRED"
    assert stack.tickets() == {}, "缺确认凭据却产生了真实写"
    assert stack.mcp_started_names() == []

    # 2) 发起确认（与执行同一份 body）→ 一次性 token
    created = await stack.post("/v1/compare/confirmation", body)
    assert created.status_code == 200, created.text
    record = created.json()
    confirmation_id = record["confirmation_id"]
    token = record["token"]
    assert record["status"] == "pending"
    assert record["intent_sha256"]

    # 3) 错误 token 不能确认
    wrong = await stack.post(
        f"/v1/compare/confirmation/{confirmation_id}/confirm", {"token": "not-the-token"}
    )
    assert wrong.status_code == 403, wrong.text
    assert wrong.json()["detail"]["code"] == "CONFIRMATION_TOKEN_INVALID"

    # 4) 未二次确认就执行 → 拒绝（仍是 0 写）
    early = await stack.post(
        "/v1/compare", body,
        headers={"X-Confirmation-Id": confirmation_id, "X-Confirm-Token": token},
    )
    assert early.status_code == 409, early.text
    assert early.json()["detail"]["code"] == "CONFIRMATION_NOT_CONFIRMED"
    assert stack.tickets() == {}

    # 5) 二次确认 → 执行放行，业务写恰好 1 次
    confirmed = await stack.post(
        f"/v1/compare/confirmation/{confirmation_id}/confirm", {"token": token}
    )
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["status"] == "confirmed"

    executed = await stack.post(
        "/v1/compare", body,
        headers={"X-Confirmation-Id": confirmation_id, "X-Confirm-Token": token},
    )
    assert executed.status_code == 200, executed.text
    data = executed.json()
    assert data["real_write_confirmed"] is True
    assert data["duplicate_risk"] is False  # 只有一个引擎
    assert len(stack.tickets()) == 1, f"确认后业务写次数异常：{stack.tickets()}"
    assert stack.mcp_started_names().count("create_ticket") == 1

    # 6) 重放同一凭据 → 一次性，拒绝且不再写
    replay = await stack.post(
        "/v1/compare", body,
        headers={"X-Confirmation-Id": confirmation_id, "X-Confirm-Token": token},
    )
    assert replay.status_code == 409, replay.text
    assert replay.json()["detail"]["code"] == "CONFIRMATION_ALREADY_USED"
    assert len(stack.tickets()) == 1, "重放确认凭据竟然又写了一次"


@pytest.mark.asyncio
async def test_compare_two_engines_double_write_blocked_without_confirmation(
    stack: _Stack,
) -> None:
    """两个引擎 = 同一业务写两次：缺确认闸时 0 写；确认后 native 降级 → 只写 1 次。"""
    mock_llm.app.state.tool_override = "create_ticket"
    body = await _approved_write_body(
        stack, _real_write_body(["flash", "native"]), approval_id="dryrun-compare-two"
    )

    denied = await stack.post("/v1/compare", body)
    assert denied.status_code == 403, denied.text
    assert stack.tickets() == {}

    created = await stack.post("/v1/compare/confirmation", body)
    assert created.status_code == 200, created.text
    confirmation_id, token = created.json()["confirmation_id"], created.json()["token"]
    await stack.post(f"/v1/compare/confirmation/{confirmation_id}/confirm", {"token": token})

    executed = await stack.post(
        "/v1/compare", body,
        headers={"X-Confirmation-Id": confirmation_id, "X-Confirm-Token": token},
    )
    assert executed.status_code == 200, executed.text
    data = executed.json()
    assert data["duplicate_risk"] is True, "多引擎真实写必须回执重复风险"
    assert data["real_write_confirmed"] is True
    runs = {item["engine"]: item for item in data["runs"]}
    assert runs["native"]["available"] is False
    # native 不可用 → 实际只写了 flash 那一次（native 没有绕保护执行）
    assert len(stack.tickets()) == 1, stack.tickets()


@pytest.mark.asyncio
async def test_compare_confirmation_is_bound_to_intent(stack: _Stack) -> None:
    """确认凭据绑定具体对比意图：换成另一个任务 → 摘要不符，拒绝且 0 写。"""
    mock_llm.app.state.tool_override = "create_ticket"
    body = _real_write_body(["flash"])
    created = await stack.post("/v1/compare/confirmation", body)
    assert created.status_code == 200, created.text
    confirmation_id, token = created.json()["confirmation_id"], created.json()["token"]
    await stack.post(f"/v1/compare/confirmation/{confirmation_id}/confirm", {"token": token})

    other_task = _real_write_body(["flash"], prompt="帮我改一个工单（另一件事）")
    denied = await stack.post(
        "/v1/compare", other_task,
        headers={"X-Confirmation-Id": confirmation_id, "X-Confirm-Token": token},
    )
    assert denied.status_code == 403, denied.text
    assert denied.json()["detail"]["code"] == "CONFIRMATION_INTENT_MISMATCH"
    assert stack.tickets() == {}


@pytest.mark.asyncio
async def test_compare_confirmation_rejects_dry_run_body(stack: _Stack) -> None:
    """Dry Run 的对比没有真实写，不该占用/产生确认凭据。"""
    body = _dry_run_body([WRITE_TOOL])
    response = await stack.post("/v1/compare/confirmation", body)
    assert response.status_code == 400, response.text
    assert "dry_run" in response.text
