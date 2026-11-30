"""AUDIT-FIX 证伪探针（P2-1 / P3-2）。

同一份脚本在 **基线（79e1dcb）** 与 **修复分支（v1.3.1/audit-fix）** 各跑一次，
输出 JSON 供逐项对照：

- ``audit_sink_supported``：``WeComChannel`` 是否有决策审计出口（基线：无 → 卡片决策
  根本没有写 Console 审计的路径）；
- ``console_route_present``：Console 是否有 Runtime 决策审计上报端点
  （基线：无 → 上报 404，``/audit-events`` 的 ``channel.approve`` 窗口为 0 行）；
- ``console_decision``：Console 路径决策后 ``decided_via`` / ``executed_at``
  （基线：null / 字段不存在）；
- ``card_decision_audit``：卡片决策是否产出一条 ``channel.approve`` 事件
  （基线：无出口 → 0 条）。

用法：``PYTHONPATH=<repo> python docs/evidence/v131_audit_fix/probe_audit_chain.py``
"""

from __future__ import annotations

import asyncio
import inspect
import json
import sys
import tempfile
from typing import Any

from runtime.channels.wecom import (
    InboundMessage,
    WeComChannel,
    WeComConfig,
    approval_payload,
)
from runtime.channels.wecom_protocol import CARD_ACTION_APPROVE, parse_card_action

PENDING_CALL = {
    "call_id": "call-probe-1",
    "name": "local_exec",
    "risk_level": "privileged",
    "arguments": {"command": "echo probe"},
}


def _config() -> WeComConfig:
    return WeComConfig(
        bot_id="bot-1", runtime_id="rt-wecom", name="Test-Wecom-DC3",
        allowed_users=["ZhuJun"], approvers=["ZhuJun=alice"],
        require_mention=False, write_approval_required=True,
    )


async def _runner(session_key: str, text: str) -> str:
    return "任务已创建"


def _pending(channel: WeComChannel) -> dict[str, Any]:
    message = InboundMessage(
        msg_id="m-probe", user_id="ZhuJun", chat_type="single", chat_id="ZhuJun",
        text="请创建工单 T-1", msg_type="text",
    )
    return channel.approvals.create(
        message=message, session_key=message.session_key("rt-wecom"),
        text="请创建工单 T-1", pending_tool_calls=[dict(PENDING_CALL)],
        approval_reason="risk_level",
    )


def _card_action(task_id: str, msg_id: str):  # noqa: ANN202
    from runtime.channels.wecom_protocol import Callback

    body = {
        "msgid": msg_id, "chattype": "single", "from": {"userid": "ZhuJun"},
        "create_time": 1796000001, "msgtype": "event",
        "event": {
            "eventtype": "template_card_event",
            "template_card_event": {
                "card_type": "button_interaction",
                "event_key": CARD_ACTION_APPROVE, "task_id": task_id,
            },
        },
    }
    return parse_card_action(Callback(cmd="aibot_event_callback", req_id="cb-probe", body=body))


def _console_route_present() -> bool:
    from console.config import Settings
    from console.main import create_app

    app = create_app(Settings(
        env="development",
        database_url="postgresql+psycopg://probe@localhost:5432/probe",
        session_secret="probe-secret-at-least-32-characters",
        allowed_origins="http://localhost:5173",
    ))
    return "/api/v1/runtimes/self/channel-decisions:audit" in app.openapi()["paths"]


async def main() -> dict[str, Any]:
    supported = "audit_sink" in inspect.signature(WeComChannel.__init__).parameters
    events: list[dict[str, Any]] = []

    async def sink(event: dict[str, Any]) -> None:
        events.append(dict(event))

    with tempfile.TemporaryDirectory() as tmp:
        kwargs = {"audit_sink": sink} if supported else {}
        channel = WeComChannel(_config(), runner=_runner, state_dir=tmp, **kwargs)

        # --- P3-2：Console 决策后的来源 / 执行时间 ---
        console_item = _pending(channel)
        decision = await channel.approve(
            console_item["id"], approved=True, decided_by="admin"
        )
        payload = approval_payload(channel.approvals.get(console_item["id"]))

        # --- P2-1：卡片决策是否留下 Console 审计事件 ---
        card_item = _pending(channel)
        card_events_before = len(events)
        card_result = await channel.handle_card_action(
            _card_action(card_item["id"], "evt-probe-audit")
        )
        card_events = events[card_events_before:]

    result = {
        "audit_sink_supported": supported,
        "console_route_present": _console_route_present(),
        "console_decision": {
            "status": decision.get("status"),
            "decided_via": payload.get("decided_via"),
            "executed": payload.get("executed"),
            "executed_at_field_present": "executed_at" in payload,
            "executed_at": payload.get("executed_at"),
        },
        "card_decision_audit": {
            "decision_status": card_result.get("status"),
            "decided": card_result.get("decided"),
            "audit_events": len(card_events),
            "sample": card_events[0] if card_events else None,
        },
    }
    return result


if __name__ == "__main__":
    print(json.dumps(asyncio.run(main()), ensure_ascii=False, indent=2, default=str))
    sys.exit(0)
