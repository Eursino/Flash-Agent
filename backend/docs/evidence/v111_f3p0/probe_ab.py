"""F3P0 A/B 取证探针：企微「批准 <approval_id>」文本是否走到真实审批链路。

同一段脚本在基线树（main@b81a007）与修复树上各跑一次，输出 JSON：

- ``command_status``：``handle()`` 对「批准 <id>」这条入站的返回状态；
- ``runner_texts``：runner 被喂到的文本（基线会出现「批准 <id>」本身）；
- ``approval_status`` / ``executed``：审批项是否落库/执行；
- ``replayed``：批准后是否带着审批凭据重放了固化工具调用。

用法（PYTHONPATH 指向被测树）：
    PYTHONPATH=<tree> <venv>/bin/python probe_ab.py
"""
from __future__ import annotations

import asyncio
import json
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

import runtime.channels.wecom as wecom_module
from runtime.channels.wecom import InboundMessage, WeComChannel, WeComConfig

PENDING_CALL = {
    "call_id": "call-local-exec-1",
    "name": "local_exec",
    "risk_level": "privileged",
    "arguments": {"command": "echo hi > /tmp/f3p0-ab"},
}


class FakeToolRuntime:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.replayed = 0

    def __call__(self, session_key: str, text: str, context: Any) -> dict[str, Any]:
        authorized = bool(getattr(context, "approved_tool_calls", None))
        self.calls.append({"text": text, "authorized": authorized})
        if not authorized:
            return {
                "succeeded": True,
                "final_content": "",
                "approval_required": True,
                "pending_tool_calls": [dict(PENDING_CALL)],
                "approval_reason": "risk_level",
            }
        self.replayed += 1
        return {
            "succeeded": True,
            "final_content": "命令已执行：hi",
            "tool_results": [
                {"call_id": PENDING_CALL["call_id"], "name": "local_exec", "is_error": False}
            ],
        }


async def main() -> None:
    workdir = Path(tempfile.mkdtemp(prefix="f3p0-ab-"))
    runtime = FakeToolRuntime()
    channel = WeComChannel(
        WeComConfig(
            bot_id="bot-ab",
            runtime_id="rt-ab",
            allowed_users=["ZhuJun"],
            require_mention=False,
            write_approval_required=True,
            dedupe_ttl_seconds=300,
        ),
        runner=None,
        approval_runner=runtime,
        state_dir=workdir,
    )
    try:
        suspended = await channel.handle(
            InboundMessage(msg_id="ab-1", user_id="ZhuJun", chat_type="single",
                           text="帮我用 local_exec 同步合同模板")
        )
        approval_id = suspended.approval_id
        assert approval_id, suspended
        decision = await channel.handle(
            InboundMessage(msg_id="ab-2", user_id="ZhuJun", chat_type="single",
                           text=f"批准 {approval_id}")
        )
        item = channel.approvals.get(approval_id) or {}
        payload = {
            "tree": Path(sys.path[0] or ".").as_posix(),
            "wecom_module": wecom_module.__file__,
            "suspend_status": suspended.status,
            "command_status": decision.status,
            "command_reason": decision.reason,
            "command_reply_head": (decision.reply or "")[:120],
            "runner_texts": [call["text"] for call in runtime.calls],
            "command_text_fed_to_runner": f"批准 {approval_id}" in [
                call["text"] for call in runtime.calls
            ],
            "approval_status": item.get("status"),
            "approval_executed": bool(item.get("executed")),
            "decided_by": item.get("decided_by"),
            "decided_via": item.get("decided_via"),
            "replays": runtime.replayed,
            "pending_count": len(channel.approvals.pending()),
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


asyncio.run(main())
