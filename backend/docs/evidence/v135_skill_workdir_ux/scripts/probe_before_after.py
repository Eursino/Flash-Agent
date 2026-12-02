"""v1.3.5 FIX-SKILL-WORKDIR-UX 证伪探针（同一份脚本跑 before/after 两棵树）。

用法（DSN/凭据无关，纯本地文件系统）::

    python docs/evidence/v135_skill_workdir_ux/scripts/probe_before_after.py \
        <目标仓库根> <临时工作目录>

输出 JSON 到 stdout（不含任何凭据）。before 树 = 基线 ``04a6bd6``，after 树 = 修复分支。

测量点（对应三组修复）：

1. 纯文档技能物化：``skills/policy-qa/SKILL.md`` 是否存在、``sync.skills``；
2. 提示词与物化一致：hint 是否对**没有目录**的纯文档技能宣称「已落盘」；
3. ``LOCAL_EXEC_WORKDIR_INVALID`` 是否附「当前工作区可用目录」；
4. 审批动词：「确认/否决 <id>」是否被解析；裸动词解析是否存在并命中唯一 pending；
5. 卡片 skip：``flag_off`` 是否落 ``channel.log`` / 是否有 ``last_card_skip_reason``。
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True


def main() -> None:
    repo = Path(sys.argv[1]).resolve()
    work = Path(sys.argv[2]).resolve()
    work.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(repo))

    from shared.protocols.profile_prompt import skill_workspace_hint
    from shared.protocols.skill_artifacts import sha256_text
    from runtime.local_exec import LocalExecError, resolve_workdir
    from runtime.skill_workspace import sync_skill_workspace
    import runtime.channels.wecom as wecom

    out: dict[str, object] = {}
    md_body = "# SKILL 政策问答\n\n只回答问题，不执行脚本。\n"
    profile = {
        "documents": [{
            "kind": "SKILL", "path": "skills/policy-qa/SKILL.md", "version": 1,
            "sha256": sha256_text(md_body), "body": md_body,
        }],
        "skill_files": [],
    }
    workspace = work / "ws"
    result = sync_skill_workspace(profile, workspace)
    out["doc_only_skill_md_exists"] = (workspace / "skills/policy-qa/SKILL.md").is_file()
    out["sync_skills"] = list(result.skills)

    try:
        hint = skill_workspace_hint(
            profile, str(workspace / "skills"),
            materialized=getattr(result, "skills", []),
            exec_skills=getattr(result, "exec_skills", []),
        )
    except TypeError:  # 基线没有 materialized/exec_skills 参数
        hint = skill_workspace_hint(profile, str(workspace / "skills"))
    out["hint"] = hint
    first_sentence = hint.split("。")[0]
    out["hint_claims_doc_only_persisted"] = "policy-qa" in first_sentence
    out["hint_doc_only_marked_no_scripts"] = "仅含 SKILL.md" in hint

    (workspace / "skills/demo").mkdir(parents=True, exist_ok=True)
    try:
        resolve_workdir(workspace, "skills/ghost")
        out["workdir_error"] = "<no error>"
    except LocalExecError as exc:
        out["workdir_error_code"] = exc.code
        out["workdir_error"] = exc.message
        out["workdir_error_lists_dirs"] = "skills/demo" in exc.message

    out["parse_confirm_id"] = wecom.parse_approval_command("确认 12345678")
    out["parse_veto_id"] = wecom.parse_approval_command("否决 12345678")
    out["has_bare_verb_parser"] = hasattr(wecom, "parse_bare_approval_verb")
    out["bare_confirm_parsed"] = (
        wecom.parse_bare_approval_verb("确认")  # type: ignore[attr-defined]
        if out["has_bare_verb_parser"] else "<missing>"
    )

    # 裸动词 → 唯一 pending 的解析（不执行 runner，避免探针依赖执行端）
    def _pending_item(channel, *, reason="risk_level", pending=True):
        message = wecom.InboundMessage(
            msg_id="probe-1", user_id="ZhuJun", chat_type="single", text="请执行写操作",
        )
        calls = [{
            "call_id": "c1", "name": "local_exec", "risk_level": "privileged",
            "arguments": {"command": "echo hi"},
        }] if pending else []
        return channel.approvals.create(
            message=message, session_key="probe-session", text="请执行写操作",
            pending_tool_calls=calls,
            approval_reason=reason if pending else "keyword_fallback",
        )

    config = wecom.WeComConfig(
        bot_id="probe-bot", runtime_id="probe-rt",
        allowed_users=["ZhuJun"], require_mention=False,
    )
    channel = wecom.WeComChannel(config, state_dir=work / "state")
    item = _pending_item(channel)
    if hasattr(channel, "_resolve_bare_approval_command"):
        resolved = channel._resolve_bare_approval_command(
            True, wecom.InboundMessage(
                msg_id="probe-2", user_id="ZhuJun", chat_type="single", text="确认",
            ), "probe-session", "probe-trace",
        )
        if isinstance(resolved, tuple):
            out["bare_resolution"] = {"approved": resolved[0],
                                      "hits_unique_pending": resolved[1] == item["id"]}
        else:
            out["bare_resolution"] = {"status": resolved.status}
    else:
        out["bare_resolution"] = "<missing (bare verbs not supported)>"

    # 卡片 skip：flag_off 是否可观测
    class _Transport:
        async def send_message(self, userid, body):  # noqa: ANN001 - probe
            raise AssertionError("flag_off 分支不应发送")

    config_off = wecom.WeComConfig(
        bot_id="probe-bot", runtime_id="probe-rt", allowed_users=["ZhuJun"],
        require_mention=False, approval_card_enabled=False,
    )
    channel_off = wecom.WeComChannel(config_off, state_dir=work / "state_off")
    item_off = _pending_item(channel_off)
    connection = wecom.WeComLongConnection(channel_off, lambda: None)
    asyncio.run(connection._send_approval_cards(_Transport(), item_off["id"]))
    out["flag_off_skip_events"] = [
        entry for entry in channel_off.log
        if entry.get("event") == "approval_card_skipped"
    ]
    out["flag_off_last_card_skip_reason"] = getattr(
        channel_off, "last_card_skip_reason", "<missing>"
    )

    print(json.dumps(out, ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
