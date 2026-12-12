"""v1.3.5 FIX-SKILL-WORKDIR-UX：技能物化架构 + 审批动词 UX + 卡片可观测性。

诊断报告：``docs/diag_local_exec_issues_20261202.md``（三根因）。

| 修复 | 证伪口径（本文件） |
|---|---|
| P0/P1 提示词虚假承诺：纯文档技能目录从不创建 → ``LOCAL_EXEC_WORKDIR_INVALID`` | 物化 SKILL.md 后 ``skills/<name>/`` 真实存在且 ``resolve_workdir`` 可用；hint 只对真实落盘的技能宣称「已落盘」，物化失败的名字明确「未落盘」 |
| P1 ``LOCAL_EXEC_WORKDIR_INVALID`` 错误不可行动 | 错误文本附「当前工作区可用目录」+「省略 workdir = 工作区根」 |
| P1 审批动词 UX：「确认」无效 | 动词集含「确认/确定/否决」；裸动词在本通道唯一 pending 时命中（多 pending 仍要单号） |
| P1 卡片可观测性：三类 skip 静默 | ``flag_off`` / ``risk_gated`` / ``no_pending_tool_calls`` / ``no_approver`` 全部落 ``channel.log``，status 暴露 ``last_card_skip_reason`` |

运行（隔离 worktree，PG 矩阵）::

    PYTHON=<venv>/bin/python scripts/test_matrix.sh postgres \\
        tests/test_v135_skill_workdir_ux.py
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import runtime.channels.wecom as wecom_module
from runtime.channels.manager import ChannelManager
from runtime.channels.wecom import (
    WeComChannel,
    WeComLongConnection,
    card_ineligible_reason,
    parse_approval_command,
    parse_bare_approval_verb,
)
from runtime.config_store import RuntimeStateStore
from runtime.local_exec import LocalExecError, resolve_workdir
from runtime.skill_workspace import sync_skill_workspace
from shared.protocols.profile_prompt import skill_workspace_hint
from shared.protocols.skill_artifacts import sha256_text
from tests.test_v111_f3p0_wecom_text_approval import (  # noqa: F401 - 复用测试替身
    FakeToolRuntime,
    _channel,
    _msg,
    _suspend_task,
)
from tests.test_v131_f3_card import (
    FakeTransport,
    _config as card_config,
    _pending_approval,
)


# ---------------------------------------------------------------------------
# 技能物化：SKILL.md 落盘 + hint 与物化一致 + 错误可行动
# ---------------------------------------------------------------------------
def _doc(path: str, body: str, *, kind: str = "SKILL") -> dict[str, Any]:
    return {
        "kind": kind, "path": path, "version": 1,
        "sha256": sha256_text(body), "body": body,
    }


def _profile(*documents: dict[str, Any], skill_files: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {"documents": list(documents), "skill_files": list(skill_files or [])}


def _script(path: str, body: str) -> dict[str, Any]:
    return {"path": path, "version": 1, "sha256": sha256_text(body), "body": body}


DOC_ONLY_MD = "# SKILL 政策问答\n\n只回答问题，不执行脚本。\n"
REPORT_MD = "# SKILL report\n\n运行 `python3 scripts/run.py` 生成周报。\n"
REPORT_PY = "print('REPORT_READY')\n"


def test_doc_only_skill_materializes_skill_md_and_workdir_is_usable(tmp_path: Path) -> None:
    """纯文档技能（无脚本）也必须真的有 ``skills/<name>/`` —— WORKDIR 真因。"""
    workspace = tmp_path / "ws"
    profile = _profile(_doc("skills/policy-qa/SKILL.md", DOC_ONLY_MD))

    result = sync_skill_workspace(profile, workspace)

    assert result.ok, result.errors
    assert result.skills == ["policy-qa"], result.as_dict()
    assert result.exec_skills == [], "纯文档技能不能冒充「含可执行脚本」"
    target = workspace / "skills/policy-qa/SKILL.md"
    assert target.is_file(), "SKILL.md 必须物化到工作区（纯文档技能也要有目录）"
    assert target.read_text(encoding="utf-8") == DOC_ONLY_MD
    # manifest 纳入 SKILL.md：版本切换时能被同一套清理逻辑回收
    manifest = (workspace / "skills/.fa_manifest.json").read_text(encoding="utf-8")
    assert "skills/policy-qa/SKILL.md" in manifest

    resolved, relative = resolve_workdir(workspace.resolve(), "skills/policy-qa/")
    assert relative == "skills/policy-qa"
    assert resolved == (workspace / "skills/policy-qa").resolve()


def test_hint_claims_only_materialized_skills(tmp_path: Path) -> None:
    """hint 与物化一致：目录真实存在才说「已落盘」；纯文档技能标注无脚本。"""
    workspace = tmp_path / "ws"
    profile = _profile(
        _doc("skills/policy-qa/SKILL.md", DOC_ONLY_MD),
        _doc("skills/report/SKILL.md", REPORT_MD),
        skill_files=[_script("skills/report/scripts/run.py", REPORT_PY)],
    )
    result = sync_skill_workspace(profile, workspace)
    assert result.ok, result.errors
    assert result.skills == ["policy-qa", "report"]
    assert result.exec_skills == ["report"]

    hint = skill_workspace_hint(
        profile, str(workspace / "skills"),
        materialized=result.skills, exec_skills=result.exec_skills,
    )
    persisted_sentence = hint.split("。")[0]
    for name in result.skills:
        assert f"{name}（" in persisted_sentence
        assert (workspace / "skills" / name).is_dir(), "提示词宣称已落盘 → 目录必须存在"
    assert "policy-qa" in hint and "仅含 SKILL.md" in hint, hint
    assert "例如 ``skills/report``" in hint, hint


def test_hint_does_not_claim_failed_materialization(tmp_path: Path) -> None:
    """物化失败的技能：hint 必须说「未落盘」，而不是照旧宣称已落盘（证伪旧实现）。"""
    workspace = tmp_path / "ws"
    broken = _doc("skills/broken/SKILL.md", "# broken\n")
    broken["sha256"] = "0" * 64  # 声明 sha 与内容不符 → 不落盘
    profile = _profile(_doc("skills/good/SKILL.md", DOC_ONLY_MD), broken)

    result = sync_skill_workspace(profile, workspace)

    assert "broken" not in result.skills
    assert not (workspace / "skills/broken").exists()
    hint = skill_workspace_hint(
        profile, str(workspace / "skills"),
        materialized=result.skills, exec_skills=result.exec_skills,
    )
    persisted_sentence = hint.split("。")[0]
    assert "broken" not in persisted_sentence, f"不得宣称未落盘技能已落盘: {hint}"
    assert "未落盘" in hint and "broken" in hint, hint


def test_workdir_invalid_error_lists_available_dirs(tmp_path: Path) -> None:
    """报错可行动：附当前工作区可用目录 + 「省略 workdir = 工作区根」。"""
    root = tmp_path / "ws"
    (root / "skills/demo").mkdir(parents=True)
    (root / "skills/demo/scripts").mkdir()
    (root / "notes").mkdir()

    with pytest.raises(LocalExecError) as excinfo:
        resolve_workdir(root.resolve(), "skills/ghost")

    error = excinfo.value
    assert error.code == "LOCAL_EXEC_WORKDIR_INVALID"
    assert "skills/demo" in error.message
    assert "notes" in error.message
    assert "省略 workdir" in error.message
    # 提示目录必须是真实存在的目录（不能把拼错的目录回显成「可用」）
    assert "skills/ghost" not in error.message.split("可用目录：")[1]


def test_runtime_prompt_materializes_doc_only_skill(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Runtime 收敛（config_store）后：磁盘有 SKILL.md、prompt 宣称的目录可解析。"""
    workspace = tmp_path / "workspace"
    monkeypatch.setenv("FA_RUNTIME_WORKSPACE", str(workspace))
    store = RuntimeStateStore(tmp_path / "rt")
    profile = _profile(_doc("skills/policy-qa/SKILL.md", DOC_ONLY_MD))
    store.apply_config(
        version_id="v-ux-1", version_no=1, sha256="a" * 64,
        body={"profile": profile, "provider": {"model": "mock-small", "base_url": "http://llm/v1"}},
        change_class="hot_reload",
    )

    prompt = store.channel_system_prompt()
    assert "skills/policy-qa" in prompt and "仅含 SKILL.md" in prompt, prompt
    assert (workspace / "skills/policy-qa/SKILL.md").is_file()
    resolve_workdir(workspace.resolve(), "skills/policy-qa")  # 模型照提示词调用不再报错
    sync = store.last_skill_sync()
    assert sync and sync["skills"] == ["policy-qa"] and sync["exec_skills"] == []


# ---------------------------------------------------------------------------
# 审批动词 UX：「确认」有效 + 裸动词唯一命中
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("确认 12345678", (True, "12345678")),
        ("确定 12345678", (True, "12345678")),
        ("/确认 12345678", (True, "12345678")),
        ("否决 12345678", (False, "12345678")),
        ("拒绝 12345678", (False, "12345678")),
    ],
)
def test_confirm_synonyms_are_approval_commands(text: str, expected: tuple[bool, str]) -> None:
    assert parse_approval_command(text) == expected


def test_before_fix_confirm_verb_was_unparsed(monkeypatch: pytest.MonkeyPatch) -> None:
    """证伪：旧动词集（无「确认/确定/否决」）下同一句被当成普通业务消息。"""
    monkeypatch.setattr(
        wecom_module, "_APPROVE_COMMAND_VERBS",
        frozenset({"批准", "同意", "通过", "approve"}),
    )
    monkeypatch.setattr(
        wecom_module, "_REJECT_COMMAND_VERBS",
        frozenset({"拒绝", "驳回", "reject", "deny"}),
    )
    assert parse_approval_command("确认 12345678") is None
    assert parse_approval_command("否决 12345678") is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("确认", True),
        ("确认。", True),
        ("  批准！ ", True),
        ("/approve", True),
        ("拒绝", False),
        ("驳回？", False),
        # 业务话术不是裸动词：必须照常进 agent，不能被吞
        ("确认一下地址", None),
        ("批准这个方案", None),
        ("确认 12345678", None),
        ("", None),
    ],
)
def test_bare_verb_parser_is_strict(text: str, expected: bool | None) -> None:
    assert parse_bare_approval_verb(text) is expected


@pytest.mark.asyncio
async def test_bare_confirm_executes_unique_pending(tmp_path: Path) -> None:
    runtime = FakeToolRuntime()
    channel = _channel(tmp_path, runtime)
    approval_id = await _suspend_task(channel)
    calls_before = len(runtime.calls)

    result = await channel.handle(_msg("确认", msg_id="ux-bare-approve"))

    assert result.status == "approval_executed", result
    item = channel.approvals.get(approval_id)
    assert item is not None and item["status"] == "approved" and item["executed"] is True
    assert runtime.executed, "裸「确认」必须真的触发批准后的重放执行"
    # 审批指令本身不进 LLM：只多了一次「授权重放」调用
    assert len(runtime.calls) == calls_before + 1
    assert runtime.calls[-1][1] is True


@pytest.mark.asyncio
async def test_bare_confirm_rejects_unique_pending(tmp_path: Path) -> None:
    runtime = FakeToolRuntime()
    channel = _channel(tmp_path, runtime)
    approval_id = await _suspend_task(channel)

    result = await channel.handle(_msg("拒绝", msg_id="ux-bare-reject"))

    assert result.status == "approval_rejected", result
    item = channel.approvals.get(approval_id)
    assert item is not None and item["status"] == "rejected"
    assert runtime.executed == []


@pytest.mark.asyncio
async def test_bare_verb_with_multiple_pending_requires_id(tmp_path: Path) -> None:
    runtime = FakeToolRuntime()
    channel = _channel(tmp_path, runtime)
    first = await _suspend_task(channel, msg_id="ux-multi-1")
    second = await _suspend_task(channel, msg_id="ux-multi-2")
    calls_before = len(runtime.calls)

    result = await channel.handle(_msg("确认", msg_id="ux-bare-multi"))

    assert result.status == "approval_needs_id", result
    assert first in result.reply and second in result.reply
    assert len(channel.approvals.pending()) == 2, "多 pending 时裸动词绝不能自动挑一条批"
    assert len(runtime.calls) == calls_before, "裸动词歧义时不得喂给 LLM"


@pytest.mark.asyncio
async def test_bare_verb_without_pending_replies_explicitly(tmp_path: Path) -> None:
    runtime = FakeToolRuntime()
    channel = _channel(tmp_path, runtime)

    result = await channel.handle(_msg("确认", msg_id="ux-bare-none"))

    assert result.status == "approval_no_pending", result
    assert "没有待审批" in result.reply
    assert runtime.calls == [], "0 条 pending 时不再静默进 agent"


@pytest.mark.asyncio
async def test_before_fix_bare_confirm_goes_to_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """证伪（修复前行为）：裸「确认」被当普通消息喂 LLM，审批保持 pending。"""
    runtime = FakeToolRuntime()
    channel = _channel(tmp_path, runtime)
    approval_id = await _suspend_task(channel)
    calls_before = len(runtime.calls)
    monkeypatch.setattr(wecom_module, "parse_bare_approval_verb", lambda text: None)
    monkeypatch.setattr(
        wecom_module, "_APPROVE_COMMAND_VERBS",
        frozenset({"批准", "同意", "通过", "approve"}),
    )

    result = await channel.handle(_msg("确认", msg_id="ux-before-fix"))

    assert result.status == "approval_required", "基线：裸动词被交给 runner（又被当新写任务挂起）"
    assert runtime.calls[calls_before:] == [("确认", False)]
    item = channel.approvals.get(approval_id)
    assert item is not None and item["status"] == "pending", "基线：人类批复从未落库"
    assert len(channel.approvals.pending()) == 2


# ---------------------------------------------------------------------------
# 卡片可观测性：三类 skip 落 channel.log + status.last_card_skip_reason
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("overrides", "pending", "tool_risk", "expected"),
    [
        ({"approval_card_enabled": False}, True, "privileged", "flag_off"),
        ({}, True, "business_write", "risk_gated"),
        ({}, False, "privileged", "no_pending_tool_calls"),
        ({"allowed_users": [], "approvers": []}, True, "privileged", "no_approver"),
    ],
)
@pytest.mark.asyncio
async def test_card_skip_is_logged_and_exposed_in_status(
    tmp_path: Path,
    overrides: dict[str, Any],
    pending: bool,
    tool_risk: str,
    expected: str,
) -> None:
    channel = WeComChannel(card_config(**overrides), state_dir=tmp_path)
    message = _msg("请执行", msg_id=f"ux-card-{expected}")
    calls = [] if not pending else [{
        "call_id": "call-1", "name": "local_exec", "risk_level": tool_risk,
        "arguments": {"command": "echo hi"},
    }]
    item = channel.approvals.create(
        message=message, session_key=message.session_key(channel.config.runtime_id),
        text="请执行", pending_tool_calls=calls,
        approval_reason="risk_level" if pending else "keyword_fallback",
    )
    if expected == "no_approver":
        # v1.3.5 FIX-CONVERSATION-APPROVAL：白名单皆空时卡片回落**会话发起者**
        # （``item["user_id"]``）；只有审批项缺发起者（历史/脏数据）才真的无收件人。
        item["user_id"] = ""
    transport = FakeTransport()
    connection = WeComLongConnection(channel, lambda: transport)

    sent = await connection._send_approval_cards(transport, item["id"])

    assert sent == 0
    assert transport.messages == [], "skip 分支一张卡都不应该发"
    assert channel.last_card_skip_reason == expected
    assert channel.last_card_skip_approval_id == item["id"]
    events = [entry for entry in channel.log if entry.get("event") == "approval_card_skipped"]
    assert events and events[-1]["reason"] == expected, channel.log

    # 通道 status（Console 可观测面）能直接读到原因，「不弹」一眼可判
    manager = ChannelManager.__new__(ChannelManager)
    record = SimpleNamespace(
        config=channel.config, status="connected", connection=None, channel=channel,
    )
    state = manager._card_state(record)  # type: ignore[arg-type]
    assert state["last_card_skip_reason"] == expected
    assert state["last_card_skip_approval_id"] == item["id"]


def test_card_ineligible_reason_matches_eligible_flag(tmp_path: Path) -> None:
    privileged = {"pending_tool_calls": [{"name": "local_exec", "risk_level": "privileged"}],
                  "risk_level": "privileged"}
    business = {"pending_tool_calls": [{"name": "crm_write", "risk_level": "business_write"}],
                "risk_level": "business_write"}
    assert card_ineligible_reason(privileged, card_config()) is None
    assert card_ineligible_reason(privileged, card_config(approval_card_enabled=False)) == "flag_off"
    assert card_ineligible_reason(business, card_config()) == "risk_gated"
    assert card_ineligible_reason(
        business, card_config(approval_card_business_write=True)
    ) is None
    assert card_ineligible_reason(
        {"pending_tool_calls": [], "risk_level": ""}, card_config()
    ) == "no_pending_tool_calls"
