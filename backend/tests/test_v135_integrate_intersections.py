"""v1.3.5 INTEGRATE：四修复**并存**时的交叉面语义（交集用例）。

四个修复分支各自只打开自己那一面，单分支用例天然覆盖不到「同时生效」：

| 标记 | 分支 | 语义 |
|---|---|---|
| ① | ``v1.3.5/tools-allowed-default`` @04a6bd6 | 默认省略 ``tools.allowed`` = 不限制（不是全禁） |
| ② | ``v1.3.5/local-exec-toggle`` @c69d126 | ``tools.local_exec={enabled,auto_approve}``；true → 不挂审批（仍审计） |
| ③ | ``v1.3.5/skill-workdir-ux`` @639a19a | 纯文档技能也物化 ``skills/<name>/SKILL.md``；``workdir`` 可解析；「确认」/裸动词 |
| ④ | ``v1.3.5/conversation-approval`` @da61ce5 | 白名单皆空 → 卡片发会话发起者、会话者可批 |

交集用例矩阵：

| 交集 | 用例 | 断言的核心语义 |
|---|---|---|
| ①×②×③ | ``test_intersection_auto_approve_runs_in_materialized_skill_dir`` | 省略 allowed 的默认配置下 local_exec 免审批直跑，且真在物化出来的技能目录里执行 + 审计 ``auto_approved`` |
| ①×② | ``test_intersection_omitted_allowed_does_not_waive_write_gate`` | 省略 allowed 不等于放宽审批：写工具仍挂起（②只放宽 local_exec） |
| ②×③×④ | ``test_intersection_auto_approve_sends_no_session_card_runs_and_audits`` | auto_approve=true 时**不产生审批单、不发会话者卡片**，直接执行 + 审计 |
| ③×④ | ``test_intersection_session_approval_runs_in_materialized_skill_dir`` | auto_approve=false 时纯文档技能 workdir 报文照常挂起 → 会话者收卡 → 裸动词「确认」执行 + 审计 ``auto_approved=false`` |

运行：``python -m pytest tests/test_v135_integrate_intersections.py``
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

import runtime.channels.wecom as wecom_module  # noqa: F401 - 与单分支用例共用同一模块口径
from mocks import mock_llm
from runtime.channels.runner_result import ChannelRunResult
from runtime.channels.wecom import (
    InboundMessage,
    WeComChannel,
    WeComConfig,
    WeComLongConnection,
)
from runtime.config_store import RuntimeStateStore
from runtime.local_tools import clear_local_tools
from runtime.service import create_app as create_runtime_app
from shared.protocols.config_schema import default_runtime_config
from shared.protocols.skill_artifacts import sha256_text
from tests.test_audit_tool_chain_approval import InProcessServer
from tests.test_v131_f3_card import FakeTransport

RUNTIME_TOKEN = "t-bc17fff0-integrate-token"

#: 纯文档技能：没有脚本，只有 SKILL.md —— ③ 的「物化后 workdir 才可用」正依赖它。
DOC_ONLY_MD = "# SKILL 政策问答\n\n只回答问题，不执行脚本。\n"
#: 在 workdir 里复制 SKILL.md 并回显，证明命令真的在物化的技能目录里执行。
COMMAND = "test -f SKILL.md && cp SKILL.md copied.md && echo SKILL_OK"


# ---------------------------------------------------------------------------
# 装配
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def llm_service():
    server = InProcessServer(mock_llm.app).start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch):
    mock_llm.app.state.requests = []
    mock_llm.app.state.scenario_override = None
    mock_llm.app.state.tool_override = None
    mock_llm.app.state.tool_arguments = None
    clear_local_tools()
    monkeypatch.setenv("FA_RUNTIME_INTERNAL_TOKEN", RUNTIME_TOKEN)
    monkeypatch.delenv("FA_RUNTIME_WORKSPACE", raising=False)
    monkeypatch.delenv("FA_ALLOW_WRITE_TOOLS", raising=False)
    monkeypatch.delenv("FA_MCP_URL", raising=False)
    monkeypatch.delenv("FA_MOCK_MCP_URL", raising=False)
    yield
    clear_local_tools()


def _doc(path: str, body: str, *, kind: str = "SKILL") -> dict[str, Any]:
    return {"kind": kind, "path": path, "version": 1, "sha256": sha256_text(body), "body": body}


def _profile(*documents: dict[str, Any]) -> dict[str, Any]:
    return {"documents": list(documents), "skill_files": []}


def _build_runtime(
    tmp_path: Path,
    llm_service,
    *,
    local_exec: Any,
    profile: dict[str, Any] | None = None,
    extra_tools: dict[str, Any] | None = None,
) -> tuple[RuntimeStateStore, Any, dict[str, Any]]:
    """从 ``default_runtime_config()`` 出发装配真实 Runtime（①的默认形态）。"""
    body = default_runtime_config()
    body["provider"]["base_url"] = f"{llm_service.url}/v1"
    body["tools"]["local_exec"] = local_exec
    body["tools"].update(extra_tools or {})
    if profile is not None:
        body["profile"] = profile
    store = RuntimeStateStore(tmp_path / "rt")
    store.apply_config(
        version_id="v-integrate",
        version_no=1,
        sha256="integrate",
        change_class="component_restart",
        body=body,
    )
    app = create_runtime_app(store=store, state_dir=str(tmp_path / "rt"), enable_channels=False)
    return store, app, body


def _ask_llm_tool(name: str, arguments: dict[str, Any]) -> None:
    mock_llm.app.state.scenario_override = "tool"
    mock_llm.app.state.tool_override = name
    mock_llm.app.state.tool_arguments = arguments


async def _post_execute(app, body: dict[str, Any]) -> dict[str, Any]:
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://runtime") as api:
            response = await api.post(
                "/v1/execute", json=body, headers={"X-Runtime-Token": RUNTIME_TOKEN}
            )
    assert response.status_code == 200, response.text
    return response.json()


def _audit_events(store: RuntimeStateStore) -> list[dict[str, Any]]:
    return [event for event in store.peek_tool_audits(limit=32) if event["tool"] == "local_exec"]


def _session_config(**overrides: Any) -> WeComConfig:
    """④ 的会话者模式配置：``approvers`` 与 ``allowed_users`` 都留空（不设权限）。"""
    base: dict[str, Any] = dict(
        bot_id="bot-integrate",
        runtime_id="rt-integrate",
        name="wecom-integrate",
        allowed_users=[],
        allowed_groups=[],
        require_mention=False,
        ack_message="",
        max_segment_chars=1200,
        write_approval_required=True,
        approvers=[],
        approval_ttl_seconds=900,
        dedupe_ttl_seconds=300,
    )
    base.update(overrides)
    return WeComConfig(**base)


def _runtime_runner(client: httpx.AsyncClient):
    """把通道 approval_runner 接到**真实** Runtime ``/v1/execute``（与生产组装同形）。

    审批重放必须带 ``approval_id + approval_credential + approved_tool_calls``：
    只由通道侧审批状态机签发，Runtime 逐字节校验（MINOR-1），测试不绕过这一点。
    """

    async def run(session_key: str, text: str, context: Any) -> ChannelRunResult:
        approved = [dict(item) for item in (getattr(context, "approved_tool_calls", None) or [])]
        request = {
            "messages": [{"role": "user", "content": text}],
            "session_key": session_key,
            "approved_tool_calls": approved,
            "approval_id": str(getattr(context, "approval_id", "") or ""),
            "approval_credential": str(getattr(context, "approval_credential", "") or ""),
            # 通道自带审批状态机：写工具可进 Schema，是否直通由审批策略决定。
            "write_enabled": True,
        }
        response = await client.post(
            "/v1/execute", json=request, headers={"X-Runtime-Token": RUNTIME_TOKEN}
        )
        response.raise_for_status()
        return ChannelRunResult.from_execute_result(response.json())

    return run


# ---------------------------------------------------------------------------
# ①×②×③：省略 allowed 的默认配置 + 免审批直跑 + 物化技能目录
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_intersection_auto_approve_runs_in_materialized_skill_dir(
    tmp_path: Path, llm_service, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    monkeypatch.setenv("FA_RUNTIME_WORKSPACE", str(workspace))
    store, app, body = _build_runtime(
        tmp_path,
        llm_service,
        local_exec={"enabled": True, "auto_approve": True},
        profile=_profile(_doc("skills/policy-qa/SKILL.md", DOC_ONLY_MD)),
    )

    # ①：默认配置省略 tools.allowed —— 语义是「不限制」，local_exec 才进得了执行集。
    assert "allowed" not in body["tools"], body["tools"]
    # ③：纯文档技能在配置收敛时就物化成真实目录（否则 workdir 永远 INVALID）。
    skill_dir = workspace / "skills/policy-qa"
    assert (skill_dir / "SKILL.md").is_file()

    _ask_llm_tool("local_exec", {"command": COMMAND, "workdir": "skills/policy-qa"})
    raw = await _post_execute(
        app,
        {"messages": [{"role": "user", "content": "按技能提示处理合同模板"}], "write_enabled": True},
    )

    # ②：免审批 → 不挂起，命令真实执行。
    assert raw["approval_required"] is False, raw
    assert raw["pending_tool_calls"] in ([], None), raw
    assert "local_exec" in raw["tools_used"], raw
    copied = skill_dir / "copied.md"
    assert copied.is_file(), "命令必须在 skills/policy-qa 里执行"
    assert copied.read_text(encoding="utf-8") == DOC_ONLY_MD

    events = _audit_events(store)
    assert len(events) == 1, events
    event = events[0]
    assert event["auto_approved"] is True
    assert event["workdir"] == "skills/policy-qa"
    assert event["outcome"] == "success" and event["exit_code"] == 0
    assert "SKILL_OK" in event["stdout_summary"]


# ---------------------------------------------------------------------------
# ①×②：省略 allowed ≠ 放宽审批（② 只放宽 local_exec）
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_intersection_omitted_allowed_does_not_waive_write_gate(
    tmp_path: Path, llm_service, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FA_ALLOW_WRITE_TOOLS", "1")
    _store, app, body = _build_runtime(
        tmp_path,
        llm_service,
        local_exec={"enabled": True, "auto_approve": True},
        extra_tools={"http_request": {"enabled": True, "allow_write": True}},
    )
    assert "allowed" not in body["tools"], body["tools"]

    _ask_llm_tool(
        "http_request_write",
        {"url": "https://example.com/api", "method": "POST", "body": "{}"},
    )
    raw = await _post_execute(
        app, {"messages": [{"role": "user", "content": "同步数据"}], "write_enabled": True}
    )

    # 省略 allowed 让工具可见，但审批闸门照旧：②的免审批集合只有 local_exec。
    assert raw["approval_required"] is True, raw
    assert [item["name"] for item in raw["pending_tool_calls"]] == ["http_request_write"]
    assert raw["pending_tool_calls"][0]["risk_level"] == "privileged"


# ---------------------------------------------------------------------------
# ②×③×④：auto_approve=true → 会话者卡片不发，直接执行 + 审计
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_intersection_auto_approve_sends_no_session_card_runs_and_audits(
    tmp_path: Path, llm_service, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    monkeypatch.setenv("FA_RUNTIME_WORKSPACE", str(workspace))
    store, app, _body = _build_runtime(
        tmp_path,
        llm_service,
        local_exec={"enabled": True, "auto_approve": True},
        profile=_profile(_doc("skills/policy-qa/SKILL.md", DOC_ONLY_MD)),
    )
    events: list[dict[str, Any]] = []
    transport = FakeTransport()

    _ask_llm_tool("local_exec", {"command": COMMAND, "workdir": "skills/policy-qa"})
    async with app.router.lifespan_context(app):
        transport_client = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport_client, base_url="http://runtime"
        ) as client:
            channel = WeComChannel(
                _session_config(),
                runner=None,
                approval_runner=_runtime_runner(client),
                state_dir=tmp_path / "channels",
                audit_sink=events.append,
            )
            connection = WeComLongConnection(channel, lambda: transport)
            result = await channel.handle(
                InboundMessage(
                    msg_id="int-auto-approve-1",
                    user_id="alice",
                    chat_type="single",
                    text="帮我用 local_exec 按技能提示同步合同模板",
                )
            )

    # ②：Runtime 没挂起 → 通道不产生审批单，也就没有「会话者卡片」可发（④ 不发卡）。
    assert result.status == "replied", result
    assert result.approval_id is None, result
    assert channel.approvals.snapshot() == [], channel.approvals.snapshot()
    assert channel.approvals.pending() == [], channel.approvals.pending()
    assert channel.last_card_skip_reason is None, "未产生审批单时不应走「发卡被跳过」分支"
    assert transport.messages == [], "auto_approve 直跑时不得发审批卡片"
    assert not [e for e in events if str(e.get("status", "")).startswith("approval_")], events

    # ③：命令真在物化出来的技能目录里执行。
    copied = workspace / "skills/policy-qa/copied.md"
    assert copied.is_file()
    assert copied.read_text(encoding="utf-8") == DOC_ONLY_MD

    # ②：免审批仍留审计，``auto_approved`` 可区分「人批的」与「开关放的」。
    audit = _audit_events(store)
    assert len(audit) == 1, audit
    assert audit[0]["auto_approved"] is True
    assert audit[0]["workdir"] == "skills/policy-qa"
    assert audit[0]["outcome"] == "success"
    dumped = json.dumps(audit[0], ensure_ascii=False)
    assert "SKILL_OK" in dumped


# ---------------------------------------------------------------------------
# ③×④：auto_approve=false 时纯文档技能照样挂起 → 会话者收卡 → 裸动词「确认」
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_intersection_session_approval_runs_in_materialized_skill_dir(
    tmp_path: Path, llm_service, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    monkeypatch.setenv("FA_RUNTIME_WORKSPACE", str(workspace))
    store, app, _body = _build_runtime(
        tmp_path,
        llm_service,
        local_exec={"enabled": True, "auto_approve": False},
        profile=_profile(_doc("skills/policy-qa/SKILL.md", DOC_ONLY_MD)),
    )
    events: list[dict[str, Any]] = []
    transport = FakeTransport()

    _ask_llm_tool("local_exec", {"command": COMMAND, "workdir": "skills/policy-qa"})
    async with app.router.lifespan_context(app):
        transport_client = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport_client, base_url="http://runtime"
        ) as client:
            channel = WeComChannel(
                _session_config(),
                runner=None,
                approval_runner=_runtime_runner(client),
                state_dir=tmp_path / "channels",
                audit_sink=events.append,
            )
            connection = WeComLongConnection(channel, lambda: transport)
            created = await channel.handle(
                InboundMessage(
                    msg_id="int-session-approve-1",
                    user_id="alice",
                    chat_type="single",
                    text="帮我用 local_exec 按技能提示同步合同模板",
                )
            )
            assert created.status == "approval_required", created
            approval_id = str(created.approval_id or "")
            assert approval_id

            # ④：白名单皆空 → 卡片发给本次会话发起者（不再 no_approver 静默跳过）。
            sent = await connection._send_approval_cards(transport, approval_id)
            assert sent == 1
            assert [target for target, _body in transport.messages] == ["alice"]

            # ③：裸动词「确认」（无单号）在唯一 pending 时就是批准。
            mock_llm.app.state.scenario_override = None  # 重放阶段让模型直接作答
            decided = await channel.handle(
                InboundMessage(
                    msg_id="int-session-approve-2",
                    user_id="alice",
                    chat_type="single",
                    text="确认",
                )
            )

    # ④：会话者本人可批，决策审计记其 userid。
    assert decided.status == "approval_executed", decided
    item = channel.approvals.get(approval_id)
    assert item is not None
    assert item["status"] == "approved" and item["executed"] is True
    assert item["decided_by"] == "alice"
    decided_events = [e for e in events if e.get("status") == "approval_executed"]
    assert decided_events and decided_events[-1]["decided_by"] == "alice"

    # ③：workdir 报的是物化目录，命令真在里面执行。
    copied = workspace / "skills/policy-qa/copied.md"
    assert copied.is_file(), "批准后的重放必须在物化的技能目录里执行"
    assert copied.read_text(encoding="utf-8") == DOC_ONLY_MD

    # ②：没有 auto_approve 时审批为真（审计不得冒充免审批）。
    audit = _audit_events(store)
    assert len(audit) == 1, audit
    assert audit[0]["auto_approved"] is False
    assert audit[0]["workdir"] == "skills/policy-qa"
    assert audit[0]["outcome"] == "success"
