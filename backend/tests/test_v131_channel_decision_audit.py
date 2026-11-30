"""v1.3.1 AUDIT-FIX（P2-1 + P3-2）证伪用例。

缺陷（``docs/test_report_v131_integration.md`` §5）：

- **P2-1**：真实企微卡片/文本决策（同意 / 拒绝 / 四眼自批拒绝）**未写入 Console
  ``/audit-events``**（08:42–08:47 审计窗口 0 行），只在 Runtime 本地留痕 →
  合规主记录缺失「谁在企微批准了什么」。
- **P3-2**：Console 决策后 ``decided_via=null`` / ``executed_at=null``（前端靠推断）。

本文件分两层证伪：

1. **Runtime 侧**：决策入口（卡片 / 文本）无论成功、失败还是被拒绝，都产出一条
   ``channel.approve`` 审计事件（``source`` / ``decided_by`` / ``approval_id`` /
   决策结果），且 ``decided_via`` 与 ``executed_at`` 真实落库；
2. **Console 侧**：``POST /api/v1/runtimes/self/channel-decisions:audit`` 落
   ``fa_audit_events``，与 Console 内决策审计**同一个 action/窗口**，重复上报幂等、
   脏事件跳过、设备凭据强制。

基线（79e1dcb）全红：``WeComChannel`` 没有审计出口、``decide()`` 不写
``decided_via``、``mark_executed()`` 不写 ``executed_at``、Console 没有该端点。
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from runtime.channel_audit import ChannelDecisionAuditClient
from runtime.channels.wecom import (
    InboundMessage,
    WeComChannel,
    approval_payload,
    parse_approval_command,
)
from runtime.channels.wecom_protocol import CARD_ACTION_APPROVE, parse_card_action
from shared.protocols.channel_audit import (
    AUDIT_ACTION,
    AUDIT_TARGET_TYPE,
    normalize_event,
    request_id_for,
)
from tests.test_v131_f3_card import _card_callback, _config, _pending_approval

APPROVAL_ID = "7f8a1fec-4d5e-4c1b-9f00-2b0c9d1e4a11"


# ---------------------------------------------------------------------------
# Runtime 侧：决策审计出口（P2-1）
# ---------------------------------------------------------------------------
class CollectingSink:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    async def __call__(self, event: dict[str, Any]) -> None:
        self.events.append(dict(event))


async def _runner(session_key: str, text: str) -> str:
    return "任务已创建"


def _channel(tmp_path, *, sink=None, **config) -> WeComChannel:
    base = dict(
        bot_id="bot-1",
        runtime_id="rt-wecom",
        name="Test-Wecom-DC3",
        allowed_users=["zhangsan", "lisi", "ZhuJun"],
        write_approval_required=True,
        max_segment_chars=1200,
    )
    base.update(config)
    return WeComChannel(
        _config(**base), runner=_runner, state_dir=tmp_path, audit_sink=sink
    )


@pytest.mark.asyncio
async def test_card_approve_emits_console_audit_event(tmp_path):
    """卡片「同意」→ 一条 ``source=wecom_card`` 的成功决策审计（基线：0 条）。"""
    sink = CollectingSink()
    channel = _channel(tmp_path, sink=sink)
    item = _pending_approval(channel)
    action = parse_card_action(
        _card_callback(item["id"], event_key=CARD_ACTION_APPROVE,
                       user_id="ZhuJun", msg_id="evt-audit-approve-1")
    )
    result = await channel.handle_card_action(action)
    assert result["decided"] is True
    assert len(sink.events) == 1, sink.events
    event = sink.events[0]
    assert event["source"] == "wecom_card"
    assert event["outcome"] == "success"
    assert event["decision"] == "approved"
    assert event["approval_id"] == item["id"]
    assert event["decided_actor"] == "ZhuJun"
    assert event["decided_by"] == "alice", "approvers 映射后的 Console 账号"
    assert event["executed"] is True and event["executed_at"]
    assert event["channel_name"] == "Test-Wecom-DC3"
    # 事件本身必须是 Console 能落库的白名单结构
    assert normalize_event(event) is not None


@pytest.mark.asyncio
async def test_card_reject_emits_audit_event(tmp_path):
    """卡片「拒绝」同样留痕（``decision=rejected`` / ``outcome=success``）。"""
    sink = CollectingSink()
    channel = _channel(tmp_path, sink=sink)
    item = _pending_approval(channel)
    action = parse_card_action(
        _card_callback(item["id"], event_key="reject", user_id="ZhuJun",
                       msg_id="evt-audit-reject-1")
    )
    await channel.handle_card_action(action)
    assert len(sink.events) == 1
    assert sink.events[0]["decision"] == "rejected"
    assert sink.events[0]["outcome"] == "success"
    assert sink.events[0]["status"] == "approval_rejected"


@pytest.mark.asyncio
async def test_four_eyes_self_approval_denial_is_audited(tmp_path):
    """四眼自批拒绝也必须落审计（``outcome=denied`` + ``SELF_APPROVAL_FORBIDDEN``）。

    P2-1 的证据 ``raw/p1_self_audit_window.json`` 正是这条路径：审计窗口 0 行。
    """
    sink = CollectingSink()
    channel = _channel(
        tmp_path, sink=sink, require_four_eyes=True, approvers=["ZhuJun=alice"]
    )
    item = _pending_approval(channel)  # 发起人 ZhuJun
    action = parse_card_action(
        _card_callback(item["id"], event_key=CARD_ACTION_APPROVE,
                       user_id="ZhuJun", msg_id="evt-audit-self-1")
    )
    result = await channel.handle_card_action(action)
    assert result["status"] == "approval_self_forbidden"
    assert len(sink.events) == 1, sink.events
    event = sink.events[0]
    assert event["outcome"] == "denied"
    assert event["error_code"] == "SELF_APPROVAL_FORBIDDEN"
    assert event["decision"] == "approved"
    assert event["executed"] is False
    # 决策没有落地：审批单仍 pending
    assert channel.approvals.get(item["id"])["status"] == "pending"


@pytest.mark.asyncio
async def test_text_command_approval_is_audited(tmp_path):
    """企微文本指令（``/approve``）与卡片共用同一入口，同样落审计。"""
    sink = CollectingSink()
    channel = _channel(tmp_path, sink=sink)
    item = _pending_approval(channel)
    assert parse_approval_command(f"批准 {item['id']}") is not None
    await channel.handle(
        InboundMessage(msg_id="m-audit-text-1", user_id="ZhuJun", chat_type="single",
                       chat_id="", text=f"批准 {item['id']}")
    )
    assert len(sink.events) == 1, sink.events
    assert sink.events[0]["source"] == "wecom_command"
    assert sink.events[0]["outcome"] == "success"
    assert sink.events[0]["decided_by"] == "alice"


@pytest.mark.asyncio
async def test_non_approval_text_does_not_emit_audit(tmp_path):
    """普通对话（无决策）不得往合规审计里刷行。"""
    sink = CollectingSink()
    channel = _channel(tmp_path, sink=sink)
    await channel.handle(
        InboundMessage(msg_id="m-plain-1", user_id="zhangsan", chat_type="single",
                       chat_id="", text="你好，今天天气如何")
    )
    assert sink.events == []


@pytest.mark.asyncio
async def test_audit_sink_failure_does_not_break_decision(tmp_path):
    """审计是旁路：出口抛错不能把一次合法决策变成失败。"""
    async def broken(event: dict[str, Any]) -> None:
        raise RuntimeError("console down")

    channel = _channel(tmp_path, sink=broken)
    item = _pending_approval(channel)
    result = await channel.approve(item["id"], approved=True, decided_by="admin")
    assert result["status"] == "executed"


# ---------------------------------------------------------------------------
# Runtime 侧：P3-2 决策来源 / 执行时间落库
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_console_decision_persists_decided_via_and_executed_at(tmp_path):
    """Console 决策 → ``decided_via="console"`` + ``executed_at``（基线均为 null）。"""
    channel = _channel(tmp_path)
    item = _pending_approval(channel)
    result = await channel.approve(item["id"], approved=True, decided_by="admin")
    assert result["status"] == "executed"
    payload = approval_payload(channel.approvals.get(item["id"]))
    assert payload["decided_via"] == "console"
    assert payload["executed"] is True
    assert payload["executed_at"], "执行时间必须落库（P3-2）"
    assert payload["executed_at"] >= payload["decided_at"]
    # 落盘后再读（重启后仍是真值，不是内存推断）
    reloaded = WeComChannel(_config(bot_id="bot-1", runtime_id="rt-wecom"),
                            runner=_runner, state_dir=tmp_path)
    assert approval_payload(reloaded.approvals.get(item["id"]))["decided_via"] == "console"
    assert approval_payload(reloaded.approvals.get(item["id"]))["executed_at"]


@pytest.mark.asyncio
async def test_rejected_approval_has_source_but_no_executed_at(tmp_path):
    channel = _channel(tmp_path)
    item = _pending_approval(channel)
    await channel.approve(item["id"], approved=False, decided_by="admin")
    payload = approval_payload(channel.approvals.get(item["id"]))
    assert payload["decided_via"] == "console"
    assert payload["executed"] is False
    assert payload["executed_at"] is None


@pytest.mark.asyncio
async def test_card_decision_source_is_not_overwritten_by_console_default(tmp_path):
    """企微卡片决策的来源不能被默认 ``console`` 覆盖。"""
    sink = CollectingSink()
    channel = _channel(tmp_path, sink=sink)
    item = _pending_approval(channel)
    action = parse_card_action(
        _card_callback(item["id"], event_key=CARD_ACTION_APPROVE,
                       user_id="ZhuJun", msg_id="evt-audit-src-1")
    )
    await channel.handle_card_action(action)
    payload = approval_payload(channel.approvals.get(item["id"]))
    assert payload["decided_via"] == "wecom_card"
    assert payload["decided_actor"] == "ZhuJun"
    assert payload["executed_at"]


# ---------------------------------------------------------------------------
# Runtime 侧：上报客户端
# ---------------------------------------------------------------------------
def _event(**overrides: Any) -> dict[str, Any]:
    base = {
        "ts": "2026-11-30T08:45:00Z",
        "channel_name": "Test-Wecom-DC3",
        "approval_id": APPROVAL_ID,
        "approved": True,
        "decision": "approved",
        "status": "approval_executed",
        "outcome": "success",
        "source": "wecom_card",
        "decided_by": "ZhuJun",
        "decided_actor": "ZhuJun",
        "decided_by_verified": True,
        "msg_id": "evt-1",
        "executed": True,
        "executed_at": "2026-11-30T08:45:01Z",
        "error_code": "",
    }
    base.update(overrides)
    return base


def _client(tmp_path, handler, **kwargs) -> ChannelDecisionAuditClient:
    return ChannelDecisionAuditClient(
        console_url="http://console.test",
        credential="cred-1",
        state_dir=tmp_path,
        client_factory=lambda **kw: httpx.AsyncClient(
            transport=httpx.MockTransport(handler), **kw
        ),
        **kwargs,
    )


@pytest.mark.asyncio
async def test_client_writes_local_jsonl_and_posts_with_device_credential(tmp_path):
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append({
            "path": request.url.path,
            "credential": request.headers.get("X-Device-Credential"),
            "body": json.loads(request.content),
        })
        return httpx.Response(200, json={"data": {"created": 1}})

    client = _client(tmp_path, handler)
    result = await client.record(_event())
    assert result["status"] == "sent"
    assert seen[0]["path"] == "/api/v1/runtimes/self/channel-decisions:audit"
    assert seen[0]["credential"] == "cred-1"
    assert seen[0]["body"]["events"][0]["approval_id"] == APPROVAL_ID
    files = list((tmp_path / "audit").glob("channel_decisions-*.jsonl"))
    assert files, "本地留档必须先落盘"
    line = json.loads(files[0].read_text(encoding="utf-8").splitlines()[0])
    assert line["approval_id"] == APPROVAL_ID and line["source"] == "wecom_card"


@pytest.mark.asyncio
async def test_client_never_raises_on_console_failure(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    client = _client(tmp_path, handler)
    result = await client.record(_event())
    assert result["status"] == "failed"
    assert "CONSOLE_UNREACHABLE" in result["error"]
    assert client.failed == 1
    # 决策本身不受影响：本地留档仍然存在
    assert list((tmp_path / "audit").glob("channel_decisions-*.jsonl"))


@pytest.mark.asyncio
async def test_client_skips_structural_invalid_event(tmp_path):
    posted: list[Any] = []

    def handler(request: httpx.Request) -> httpx.Response:
        posted.append(request)
        return httpx.Response(200)

    client = _client(tmp_path, handler)
    assert (await client.record(_event(source="bogus")))["status"] == "skipped"
    assert (await client.record(_event(outcome="meh")))["status"] == "skipped"
    assert (await client.record(_event(approval_id="")))["status"] == "skipped"
    assert posted == []


def test_normalize_drops_unknown_keys_and_keeps_whitelist():
    event = normalize_event({**_event(), "secret": "leak", "text": "业务正文"})
    assert event is not None
    assert "secret" not in event and "text" not in event
    assert set(event) <= set(_event())
    assert request_id_for(event) == "wecom_card:evt-1"


# ---------------------------------------------------------------------------
# Console 侧：落库 / 幂等 / 拒绝 / 与 Console 决策同窗口
# ---------------------------------------------------------------------------
def _seed_audit_channel(app, *, channel_name: str = "Test-Wecom-DC3") -> str:
    from console.db.models import Channel, Runtime
    from console.services import runtime_service

    factory = app.state.session_factory
    now = "2026-11-30T00:00:00Z"
    with factory() as db:
        db.add(Runtime(id="rt-audit", name="rt-audit", status="online",
                       runtime_version="0.1.0", protocol_version="1.0",
                       capabilities_json=json.dumps(["wecom_ws", "channels"]),
                       created_at=now, updated_at=now))
        db.flush()
        db.add(Channel(id="ch-audit", name=channel_name, channel_type="wecom",
                       runtime_id="rt-audit", settings_json=json.dumps({"bot_id": "bot-1"}),
                       created_at=now, updated_at=now))
        issued = runtime_service.issue_device_credential(
            db, device_type="runtime", device_id="rt-audit"
        )
        db.commit()
        return issued.raw_credential


def _post_events(client, credential: str | None, events: list[dict[str, Any]]):
    headers = {"X-Device-Credential": credential} if credential else {}
    return client.post(
        "/api/v1/runtimes/self/channel-decisions:audit",
        json={"events": events},
        headers=headers,
    )


def _audit_rows(app, *, action: str = AUDIT_ACTION) -> list[Any]:
    from sqlalchemy import select

    from console.db.models import AuditEvent

    with app.state.session_factory() as session:
        return list(session.scalars(select(AuditEvent).where(AuditEvent.action == action)).all())


def test_console_persists_runtime_card_decision_audit(app, client, admin_headers):
    """P2-1 主证据：卡片决策上报后 ``/audit-events`` 窗口 0 → 有行。"""
    credential = _seed_audit_channel(app)
    response = _post_events(client, credential, [_event()])
    assert response.status_code == 200, response.text
    assert response.json()["data"]["created"] == 1

    listed = client.get(
        f"/api/v1/audit-events?action={AUDIT_ACTION}", headers=admin_headers
    )
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert body["total"] == 1, body
    row = body["items"][0]
    assert row["actor_type"] == "runtime"
    assert row["runtime_id"] == "rt-audit"
    assert row["target_type"] == AUDIT_TARGET_TYPE
    assert row["target_id"] == APPROVAL_ID
    assert row["outcome"] == "success"
    detail = row["detail"]
    assert detail["source"] == "wecom_card"
    assert detail["decided_by"] == "ZhuJun"
    assert detail["decision"] == "approved"
    assert detail["channel_id"] == "ch-audit"
    assert row["before_sha256"] and row["after_sha256"]


def test_console_records_four_eyes_denial_as_denied(app, client, admin_headers):
    credential = _seed_audit_channel(app)
    denied = _event(
        approved=True, decision="approved", status="approval_self_forbidden",
        outcome="denied", executed=False, executed_at="",
        error_code="SELF_APPROVAL_FORBIDDEN", msg_id="evt-self",
    )
    assert _post_events(client, credential, [denied]).status_code == 200
    rows = _audit_rows(app)
    assert len(rows) == 1
    assert rows[0].outcome == "denied"
    detail = json.loads(rows[0].detail_json)
    assert detail["error_code"] == "SELF_APPROVAL_FORBIDDEN"


def test_console_audit_upload_is_idempotent_per_message(app, client):
    credential = _seed_audit_channel(app)
    first = _post_events(client, credential, [_event()])
    second = _post_events(client, credential, [_event()])
    assert first.json()["data"]["created"] == 1
    assert second.json()["data"]["duplicate"] == 1
    assert second.json()["data"]["created"] == 0
    assert len(_audit_rows(app)) == 1, "重发不得产生第二行"


def test_console_skips_invalid_events_but_keeps_valid_ones(app, client):
    credential = _seed_audit_channel(app)
    response = _post_events(client, credential, [
        _event(source="bogus"),
        _event(outcome="weird", msg_id="evt-bad"),
        _event(approval_id=""),
        _event(msg_id="evt-good", approved=False, decision="rejected",
               status="approval_rejected", executed=False, executed_at=""),
    ])
    body = response.json()["data"]
    assert body["created"] == 1 and body["invalid"] == 3
    rows = _audit_rows(app)
    assert len(rows) == 1
    assert json.loads(rows[0].detail_json)["decision"] == "rejected"


def test_console_requires_device_credential(app, client, admin_headers):
    _seed_audit_channel(app)
    assert _post_events(client, None, [_event()]).status_code == 401
    # 用户会话不足以代表 Runtime 上报
    user_session = client.post(
        "/api/v1/runtimes/self/channel-decisions:audit",
        json={"events": [_event()]}, headers=admin_headers,
    )
    assert user_session.status_code == 401
    assert _audit_rows(app) == []


def test_runtime_and_console_decisions_share_the_same_audit_window(app, client, admin_headers):
    """同源同格式：Console 决策与卡片决策在同一个 ``channel.approve`` 窗口里可查。"""
    from tests.test_def015_approval_control_api import (
        APPROVAL_ID as CONSOLE_APPROVAL_ID,
        EXECUTED,
        FakeHub,
        _approve_ack,
        _seed_channel,
    )

    credential = _seed_audit_channel(app)
    _seed_channel(app)
    hub = FakeHub([_approve_ack("executed", {**EXECUTED, "id": CONSOLE_APPROVAL_ID})])
    original = app.state.hub
    app.state.hub = hub
    try:
        decided = client.post(
            "/api/v1/channels/ch-approval/approve",
            json={"approval_id": CONSOLE_APPROVAL_ID, "approved": True},
            headers=admin_headers,
        )
        assert decided.status_code == 200, decided.text
    finally:
        app.state.hub = original

    assert _post_events(client, credential, [_event()]).status_code == 200

    listed = client.get(
        f"/api/v1/audit-events?action={AUDIT_ACTION}&page_size=50", headers=admin_headers
    )
    body = listed.json()
    assert body["total"] == 2, body
    actors = {row["actor_type"] for row in body["items"]}
    assert actors == {"user", "runtime"}, "一条 Console 决策 + 一条卡片决策"
    approval_ids = {row["target_id"] for row in body["items"]}
    assert approval_ids == {CONSOLE_APPROVAL_ID, APPROVAL_ID}
    assert {row["target_type"] for row in body["items"]} == {AUDIT_TARGET_TYPE}
