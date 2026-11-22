"""DEF-015 / WC-006：企微写审批控制面 API（``approvals`` 列表 + ``approve`` 决策）。

覆盖：
1. 列表需 ``channels:read``（viewer 可读），返回字段与契约一致（含最终执行状态）；
2. 决策需 ``channels:write``（全局）+ CSRF；``decided_by`` 用当前登录用户名；
3. ``executed`` → 200、``already_executed`` → 200（幂等重放不重复执行）、
   ``already_decided`` → 409 ``ALREADY_DECIDED``、``not_found`` → 404 ``APPROVAL_NOT_FOUND``；
4. 审批决策写审计（``channel.approve``）。
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from tests.conftest import ORIGIN

CHANNEL_ID = "ch-approval"
APPROVAL_ID = "cc542605-e4fe-49d8-ae8f-a57680f42f58"
PENDING = {
    "id": APPROVAL_ID,
    "status": "pending",
    "executed": False,
    "user_id": "ZhuJun",
    "chat_type": "single",
    "chat_id": "",
    "msg_id": "m-w1",
    "text": "新建一个测试任务：R2-WRITE-B",
    "session_key": "rt-approval|wecom|ZhuJun|dm:ZhuJun",
    "created_at": "2026-11-21T16:40:00Z",
    "decided_at": None,
    "decided_by": None,
    "result": None,
}
EXECUTED = {
    **PENDING,
    "status": "executed",
    "executed": True,
    "decided_at": "2026-11-21T16:41:00Z",
    "decided_by": "admin",
    "result": {"status": "executed", "reply": "测试任务 R2-WRITE-B 已创建",
               "segments": ["测试任务 R2-WRITE-B 已创建"]},
}


def _seed_channel(app) -> None:  # noqa: ANN001
    from console.db.models import Channel, Runtime

    factory = app.state.session_factory
    now = "2026-11-21T00:00:00Z"
    with factory() as session:
        session.add(Runtime(id="rt-approval", name="rt-approval", status="online",
                            runtime_version="0.1.0", protocol_version="1.0",
                            capabilities_json=json.dumps(["fast_runner", "wecom_ws"]),
                            created_at=now, updated_at=now))
        session.commit()
        session.add(Channel(
            id=CHANNEL_ID, name="qa-test-wecom", channel_type="wecom",
            runtime_id="rt-approval",
            settings_json=json.dumps({"bot_id": "bot-1", "write_approval_required": True}),
            created_at=now, updated_at=now,
        ))
        session.commit()


class FakeHub:
    """控制面假 Hub：记录下发的 ``CHANNEL_COMMAND``，按预设回 ACK。

    预设项是 **ACK payload**（``{"ok": ..., "result": <Runtime handler 输出>}``），
    与 ``RuntimeControlClient._handle_channel_command`` 的真实结构一致。
    """

    def __init__(self, acks: list[dict[str, Any]] | None = None, *, online: bool = True) -> None:
        self.calls: list[dict[str, Any]] = []
        self.acks = list(acks or [])
        self.online = online

    def is_online(self, device_type: str, device_id: str) -> bool:
        return self.online and device_type == "runtime" and device_id == "rt-approval"

    async def send_command(self, device_type, device_id, type_, payload, *,
                           correlation_id=None, ttl_seconds=None):  # noqa: ANN001
        self.calls.append({"type": type_, "device": (device_type, device_id),
                           "payload": dict(payload), "correlation_id": correlation_id,
                           "ttl_seconds": ttl_seconds})
        ack = self.acks.pop(0) if self.acks else {"ok": True, "result": {"ok": True}}
        return SimpleNamespace(payload=ack)


def _approvals_ack(items: list[dict[str, Any]]) -> dict[str, Any]:
    return {"ok": True, "result": {
        "ok": True, "items": items,
        "pending": [item for item in items if item["status"] == "pending"],
        "count": len(items),
    }}


def _approve_ack(status: str, item: dict[str, Any], **extra: Any) -> dict[str, Any]:
    result = {"status": status, "approval_id": APPROVAL_ID, "item": item, **extra}
    return {"ok": True, "result": {"ok": True, "result": result}}


def test_approvals_list_needs_channels_read_and_exposes_contract_fields(
    app, client, admin_headers,
):
    _seed_channel(app)
    hub = FakeHub([_approvals_ack([PENDING])])
    original = app.state.hub
    app.state.hub = hub
    try:
        listed = client.get(f"/api/v1/channels/{CHANNEL_ID}/approvals", headers=admin_headers)
        assert listed.status_code == 200, listed.text
        body = listed.json()
        assert body["total"] == 1
        item = body["items"][0]
        for field in ("id", "status", "user_id", "chat_id", "msg_id", "text",
                      "created_at", "decided_at", "executed"):
            assert field in item, field
        assert item["id"] == APPROVAL_ID
        assert item["status"] == "pending" and item["executed"] is False
        assert item["user_id"] == "ZhuJun"
        call = hub.calls[-1]
        assert call["type"] == "CHANNEL_COMMAND"
        assert call["device"] == ("runtime", "rt-approval")
        assert call["payload"]["action"] == "approvals"
        assert call["payload"]["channel"] == "qa-test-wecom"
    finally:
        app.state.hub = original


def test_viewer_can_read_approvals_but_not_decide(app, client, viewer_headers):
    """观察者只有 ``channels:read``：列表可见，批准被 403 拒绝且不下发命令。"""
    _seed_channel(app)
    hub = FakeHub([_approvals_ack([EXECUTED])])
    original = app.state.hub
    app.state.hub = hub
    try:
        listed = client.get(f"/api/v1/channels/{CHANNEL_ID}/approvals", headers=viewer_headers)
        assert listed.status_code == 200, listed.text
        assert listed.json()["items"][0]["status"] == "executed"
        assert listed.json()["items"][0]["executed"] is True

        denied = client.post(
            f"/api/v1/channels/{CHANNEL_ID}/approve",
            json={"approval_id": APPROVAL_ID, "approved": True},
            headers=viewer_headers,
        )
        assert denied.status_code == 403, denied.text
        assert denied.json()["error"]["code"] == "FORBIDDEN"
        assert [call["payload"]["action"] for call in hub.calls] == ["approvals"]
    finally:
        app.state.hub = original


def test_approvals_list_filters_by_status_newest_first(app, client, admin_headers):
    _seed_channel(app)
    older = {**PENDING, "id": "old-1", "created_at": "2026-11-21T15:00:00Z"}
    newer = {**PENDING, "id": "new-1", "created_at": "2026-11-21T16:00:00Z"}
    hub = FakeHub([_approvals_ack([older, EXECUTED, newer])])
    original = app.state.hub
    app.state.hub = hub
    try:
        listed = client.get(f"/api/v1/channels/{CHANNEL_ID}/approvals?status=pending",
                            headers=admin_headers)
        assert listed.status_code == 200, listed.text
        body = listed.json()
        assert [item["id"] for item in body["items"]] == ["new-1", "old-1"]
        assert body["total"] == 2
        assert client.get(f"/api/v1/channels/{CHANNEL_ID}/approvals?status=bogus",
                          headers=admin_headers).status_code == 400
    finally:
        app.state.hub = original


def test_approve_uses_logged_in_user_and_replays_already_executed(
    app, client, admin_headers,
):
    _seed_channel(app)
    hub = FakeHub([
        _approve_ack("executed", EXECUTED, segments=["测试任务 R2-WRITE-B 已创建"],
                     reply="测试任务 R2-WRITE-B 已创建",
                     delivery={"ok": False, "mode": "ws"}),
        _approve_ack("already_executed", EXECUTED, replayed=True),
    ])
    original = app.state.hub
    app.state.hub = hub
    try:
        first = client.post(
            f"/api/v1/channels/{CHANNEL_ID}/approve",
            json={"approval_id": APPROVAL_ID, "approved": True},
            headers=admin_headers,
        )
        assert first.status_code == 200, first.text
        data = first.json()["data"]
        assert data["status"] == "executed" and data["executed"] is True
        assert data["approval_id"] == APPROVAL_ID
        assert data["approval"]["status"] == "executed"
        assert data["runtime_id"] == "rt-approval"
        assert data["message"]
        call = hub.calls[-1]
        assert call["payload"]["action"] == "approve"
        assert call["payload"]["approval_id"] == APPROVAL_ID
        assert call["payload"]["approved"] is True
        # decided_by 必须是登录用户名（body 不采信客户端伪造值）
        assert call["payload"]["decided_by"] == "admin"

        second = client.post(
            f"/api/v1/channels/{CHANNEL_ID}/approve",
            json={"approval_id": APPROVAL_ID, "approved": True, "decided_by": "attacker"},
            headers=admin_headers,
        )
        assert second.status_code == 200, second.text
        replay = second.json()["data"]
        assert replay["status"] == "already_executed"
        assert replay["executed"] is True and replay["ok"] is True
        assert hub.calls[-1]["payload"]["decided_by"] == "admin", "决策人不可由 body 冒名"

        # 拒绝也是合法决策（approved=false 透传），且同样以登录用户为决策人
        hub.acks = [_approve_ack("rejected", {**PENDING, "status": "rejected",
                                              "decided_at": "2026-11-21T16:42:00Z",
                                              "decided_by": "admin"})]
        rejected = client.post(
            f"/api/v1/channels/{CHANNEL_ID}/approve",
            json={"approval_id": APPROVAL_ID, "approved": False},
            headers=admin_headers,
        )
        assert rejected.status_code == 200, rejected.text
        assert rejected.json()["data"]["status"] == "rejected"
        assert hub.calls[-1]["payload"]["approved"] is False
    finally:
        app.state.hub = original

    # 审计留痕（决策人/结果可核查）
    from sqlalchemy import select

    from console.db.models import AuditEvent

    with app.state.session_factory() as session:
        events = session.scalars(
            select(AuditEvent).where(AuditEvent.action == "channel.approve")
        ).all()
    assert events, "审批决策必须写审计"
    assert {event.outcome for event in events} == {"success"}
    details = [json.loads(event.detail_json or "{}") for event in events]
    assert all(item.get("approval_id") == APPROVAL_ID for item in details)
    assert details[0]["decided_by"] == "admin"


def test_approve_maps_approval_not_found_to_404(app, client, admin_headers):
    _seed_channel(app)
    # Runtime 对不存在的审批返回 ok=False + error_code（fail-closed），Console 映射 404
    hub = FakeHub([{
        "ok": False, "error_code": "APPROVAL_NOT_FOUND",
        "result": {"ok": False, "error_code": "APPROVAL_NOT_FOUND",
                   "result": {"status": "not_found", "approval_id": "missing"}},
    }])
    original = app.state.hub
    app.state.hub = hub
    try:
        response = client.post(
            f"/api/v1/channels/{CHANNEL_ID}/approve",
            json={"approval_id": "missing", "approved": True},
            headers=admin_headers,
        )
        assert response.status_code == 404, response.text
        assert response.json()["error"]["code"] == "APPROVAL_NOT_FOUND"
    finally:
        app.state.hub = original


def test_approve_maps_already_decided_to_409(app, client, admin_headers):
    _seed_channel(app)
    rejected_item = {**PENDING, "status": "rejected", "decided_at": "2026-11-21T16:42:00Z",
                     "decided_by": "admin"}
    hub = FakeHub([_approve_ack("already_decided", rejected_item, replayed=True)])
    original = app.state.hub
    app.state.hub = hub
    try:
        response = client.post(
            f"/api/v1/channels/{CHANNEL_ID}/approve",
            json={"approval_id": APPROVAL_ID, "approved": True},
            headers=admin_headers,
        )
        assert response.status_code == 409, response.text
        error = response.json()["error"]
        assert error["code"] == "ALREADY_DECIDED"
        assert error["details"]["status"] == "already_decided"
        assert error["details"]["approval"]["status"] == "rejected"
    finally:
        app.state.hub = original


def test_approve_requires_channels_write_and_csrf(app, client, admin_headers):
    _seed_channel(app)
    hub = FakeHub()
    original = app.state.hub
    app.state.hub = hub
    try:
        # 缺 CSRF（只有 Origin，无 X-CSRF-Token）→ 403 CSRF_INVALID，且不下发命令
        no_csrf = client.post(
            f"/api/v1/channels/{CHANNEL_ID}/approve",
            json={"approval_id": APPROVAL_ID, "approved": True},
            headers={"Origin": ORIGIN},
        )
        assert no_csrf.status_code == 403, no_csrf.text
        assert no_csrf.json()["error"]["code"] == "CSRF_INVALID"
        assert hub.calls == []

        # 缺 approval_id → 400 VALIDATION_ERROR（不触达 Runtime）
        invalid = client.post(
            f"/api/v1/channels/{CHANNEL_ID}/approve", json={"approved": True},
            headers=admin_headers,
        )
        assert invalid.status_code == 400, invalid.text
        assert invalid.json()["error"]["code"] == "VALIDATION_ERROR"
        assert hub.calls == []

        # 通道不存在 → 404 CHANNEL_NOT_FOUND（先鉴权后查库：仍是 404 而非 403）
        missing = client.post(
            "/api/v1/channels/no-such-channel/approve",
            json={"approval_id": APPROVAL_ID, "approved": True},
            headers=admin_headers,
        )
        assert missing.status_code == 404, missing.text
        assert missing.json()["error"]["code"] == "CHANNEL_NOT_FOUND"
    finally:
        app.state.hub = original


def test_approve_and_list_report_runtime_offline(app, client, admin_headers):
    _seed_channel(app)
    original = app.state.hub
    app.state.hub = FakeHub(online=False)
    try:
        listed = client.get(f"/api/v1/channels/{CHANNEL_ID}/approvals", headers=admin_headers)
        assert listed.status_code == 503, listed.text
        assert listed.json()["error"]["code"] == "CHANNEL_RUNTIME_OFFLINE"
        approved = client.post(
            f"/api/v1/channels/{CHANNEL_ID}/approve",
            json={"approval_id": APPROVAL_ID, "approved": True},
            headers=admin_headers,
        )
        assert approved.status_code == 503, approved.text
        assert approved.json()["error"]["code"] == "CHANNEL_RUNTIME_OFFLINE"
    finally:
        app.state.hub = original


# ---------------------------------------------------------------------------
# MAJOR-01（DEF-015 R1）：执行失败路径 —— 502/503 后 release，列表如实 failed，可重试
# ---------------------------------------------------------------------------
FAILED_ITEM = {**PENDING, "status": "failed", "decided_at": "2026-11-21T16:41:00Z",
               "decided_by": "admin"}


def _audit_events(app, action: str = "channel.approve") -> list[dict[str, Any]]:
    from sqlalchemy import select

    from console.db.models import AuditEvent

    with app.state.session_factory() as session:
        events = session.scalars(select(AuditEvent).where(AuditEvent.action == action)).all()
    return [
        {"outcome": event.outcome,
         "detail": json.loads(event.detail_json or "{}")}
        for event in events
    ]


def test_approve_runner_failure_is_failed_in_list_and_retryable(app, client, admin_headers):
    """runner 抛错 → 502 ``COMMAND_REJECTED`` + 审计失败 → 列表 ``failed`` → 再次批准执行成功。"""
    _seed_channel(app)
    hub = FakeHub([
        # 真实 Runtime NACK（runner 抛错被 control_client 转 COMMAND_REJECTED，无 result）
        {"ok": False, "error_code": "COMMAND_REJECTED",
         "message": "通道命令执行失败: RuntimeError"},
        # 列表：该项如实 failed（旧实现报 approved，再批准永远 409 in_progress）
        _approvals_ack([FAILED_ITEM, PENDING]),
        _approvals_ack([FAILED_ITEM, PENDING]),
        # 重试 → 执行成功；第三次为幂等重放
        _approve_ack("executed", EXECUTED, segments=["已创建"], reply="已创建"),
        _approve_ack("already_executed", EXECUTED, replayed=True),
    ])
    original = app.state.hub
    app.state.hub = hub
    try:
        failed = client.post(
            f"/api/v1/channels/{CHANNEL_ID}/approve",
            json={"approval_id": APPROVAL_ID, "approved": True},
            headers=admin_headers,
        )
        assert failed.status_code == 502, failed.text
        assert failed.json()["error"]["code"] == "COMMAND_REJECTED"

        listed = client.get(f"/api/v1/channels/{CHANNEL_ID}/approvals", headers=admin_headers)
        assert listed.status_code == 200, listed.text
        by_id = {item["id"]: item for item in listed.json()["items"]}
        assert by_id[APPROVAL_ID]["status"] == "failed"
        assert by_id[APPROVAL_ID]["executed"] is False
        filtered = client.get(
            f"/api/v1/channels/{CHANNEL_ID}/approvals?status=failed", headers=admin_headers
        )
        assert filtered.status_code == 200, filtered.text
        assert [item["id"] for item in filtered.json()["items"]] == [APPROVAL_ID]

        retried = client.post(
            f"/api/v1/channels/{CHANNEL_ID}/approve",
            json={"approval_id": APPROVAL_ID, "approved": True},
            headers=admin_headers,
        )
        assert retried.status_code == 200, retried.text
        assert retried.json()["data"]["status"] == "executed"
        assert retried.json()["data"]["executed"] is True

        replay = client.post(
            f"/api/v1/channels/{CHANNEL_ID}/approve",
            json={"approval_id": APPROVAL_ID, "approved": True},
            headers=admin_headers,
        )
        assert replay.status_code == 200, replay.text
        assert replay.json()["data"]["status"] == "already_executed"
        assert len(hub.calls) == 5
    finally:
        app.state.hub = original

    # MINOR-01：未映射错误码（COMMAND_REJECTED）的失败也必须写审计
    events = _audit_events(app)
    failures = [event for event in events if event["outcome"] == "failure"]
    assert failures, "runner 失败必须留痕"
    assert failures[0]["detail"]["error_code"] == "COMMAND_REJECTED"
    assert failures[0]["detail"]["approval_id"] == APPROVAL_ID
    assert failures[0]["detail"]["decided_by"] == "admin"
    assert {event["outcome"] for event in events} == {"failure", "success"}


def test_approve_no_runner_is_503_and_retryable(app, client, admin_headers):
    """runner 不可用 → 503 ``APPROVAL_RUNNER_UNAVAILABLE``（可重试语义）→ 重试执行成功。"""
    _seed_channel(app)
    hub = FakeHub([
        {
            "ok": False,
            "error_code": "APPROVAL_RUNNER_UNAVAILABLE",
            "message": "",
            "result": {"ok": False, "error_code": "APPROVAL_RUNNER_UNAVAILABLE",
                       "result": {"status": "no_runner", "approval_id": APPROVAL_ID,
                                  "item": FAILED_ITEM}},
        },
        _approvals_ack([FAILED_ITEM]),
        _approve_ack("executed", EXECUTED, segments=["已创建"], reply="已创建"),
    ])
    original = app.state.hub
    app.state.hub = hub
    try:
        unavailable = client.post(
            f"/api/v1/channels/{CHANNEL_ID}/approve",
            json={"approval_id": APPROVAL_ID, "approved": True},
            headers=admin_headers,
        )
        assert unavailable.status_code == 503, unavailable.text
        assert unavailable.json()["error"]["code"] == "APPROVAL_RUNNER_UNAVAILABLE"

        listed = client.get(f"/api/v1/channels/{CHANNEL_ID}/approvals", headers=admin_headers)
        assert listed.json()["items"][0]["status"] == "failed"

        retried = client.post(
            f"/api/v1/channels/{CHANNEL_ID}/approve",
            json={"approval_id": APPROVAL_ID, "approved": True},
            headers=admin_headers,
        )
        assert retried.status_code == 200, retried.text
        assert retried.json()["data"]["status"] == "executed"
    finally:
        app.state.hub = original

    events = _audit_events(app)
    assert [event["outcome"] for event in events] == ["failure", "success"]
    assert events[0]["detail"]["error_code"] == "APPROVAL_RUNNER_UNAVAILABLE"


def test_approve_blank_approval_id_is_400_validation_error(app, client, admin_headers):
    """MINOR-04：空白串 approval_id 是参数错误（400），不得下发 Runtime 变成 502。"""
    _seed_channel(app)
    hub = FakeHub()
    original = app.state.hub
    app.state.hub = hub
    try:
        blank = client.post(
            f"/api/v1/channels/{CHANNEL_ID}/approve",
            json={"approval_id": "   ", "approved": True},
            headers=admin_headers,
        )
        assert blank.status_code == 400, blank.text
        assert blank.json()["error"]["code"] == "VALIDATION_ERROR"
        assert hub.calls == []
    finally:
        app.state.hub = original



# ---------------------------------------------------------------------------
# BUG-R3-001（R3 快验 P2）：Provider 故障 → 502 APPROVAL_EXECUTION_FAILED，
# 审批如实 failed 且可重试（旧实现 200 executed + 空回复 + already_executed）
# ---------------------------------------------------------------------------
def test_approve_provider_failure_is_502_failed_and_retryable(app, client, admin_headers):
    """Runtime 返回 ``status=failed``（审批已通过但执行失败）→ 502 可重试，不谎报 executed。"""
    provider_notice = "模型服务暂时不可用，本次执行未完成。"
    runtime_failure = {
        "ok": False,
        "error_code": "APPROVAL_EXECUTION_FAILED",
        "message": f"审批已通过，但本次执行失败：{provider_notice}（可再次批准重试）",
        "result": {
            "status": "failed",
            "approval_id": APPROVAL_ID,
            "item": FAILED_ITEM,
            "reply": provider_notice,
            "segments": [provider_notice],
            "error": "RUNNER_PROVIDER_ERROR",
        },
    }
    hub = FakeHub([
        # Runtime NACK：审批已通过但本次执行失败（ACK 结构与 control_client 一致）
        {"ok": False, "error_code": "APPROVAL_EXECUTION_FAILED",
         "message": runtime_failure["message"], "result": runtime_failure},
        _approvals_ack([FAILED_ITEM, PENDING]),
        _approvals_ack([FAILED_ITEM, PENDING]),
        # Provider 恢复后重试执行成功；第三次为幂等重放
        _approve_ack("executed", EXECUTED, segments=["已创建"], reply="已创建"),
        _approve_ack("already_executed", EXECUTED, replayed=True),
    ])
    _seed_channel(app)
    original = app.state.hub
    app.state.hub = hub
    try:
        failed = client.post(
            f"/api/v1/channels/{CHANNEL_ID}/approve",
            json={"approval_id": APPROVAL_ID, "approved": True},
            headers=admin_headers,
        )
        assert failed.status_code == 502, failed.text
        error = failed.json()["error"]
        assert error["code"] == "APPROVAL_EXECUTION_FAILED"
        assert provider_notice in error["message"], "故障提示（user_message）必须如实带给调用方"
        assert "可再次批准重试" in error["message"]
        # 明细里带有审批项真实状态与投递结果，便于前端/运维判定
        detail_result = error["details"]["result"]["result"]
        assert detail_result["status"] == "failed"
        assert detail_result["item"]["status"] == "failed"
        assert detail_result["item"]["executed"] is False
        assert detail_result["reply"] == provider_notice

        listed = client.get(f"/api/v1/channels/{CHANNEL_ID}/approvals", headers=admin_headers)
        by_id = {item["id"]: item for item in listed.json()["items"]}
        assert by_id[APPROVAL_ID]["status"] == "failed", "执行失败必须如实出现在 failed 列表"
        assert by_id[APPROVAL_ID]["executed"] is False
        filtered = client.get(
            f"/api/v1/channels/{CHANNEL_ID}/approvals?status=failed", headers=admin_headers
        )
        assert [item["id"] for item in filtered.json()["items"]] == [APPROVAL_ID]

        retried = client.post(
            f"/api/v1/channels/{CHANNEL_ID}/approve",
            json={"approval_id": APPROVAL_ID, "approved": True},
            headers=admin_headers,
        )
        assert retried.status_code == 200, retried.text
        assert retried.json()["data"]["status"] == "executed"
        assert retried.json()["data"]["executed"] is True

        replay = client.post(
            f"/api/v1/channels/{CHANNEL_ID}/approve",
            json={"approval_id": APPROVAL_ID, "approved": True},
            headers=admin_headers,
        )
        assert replay.status_code == 200, replay.text
        assert replay.json()["data"]["status"] == "already_executed"
        assert len(hub.calls) == 5, "approve + 两次列表 + 重试 + 幂等重放"
    finally:
        app.state.hub = original

    # 执行失败必须留痕（审计 failure + 稳定错误码）
    failures = [event for event in _audit_events(app) if event["outcome"] == "failure"]
    assert failures, "Provider 故障导致的审批失败必须写审计"
    assert failures[0]["detail"]["error_code"] == "APPROVAL_EXECUTION_FAILED"
    assert failures[0]["detail"]["approval_id"] == APPROVAL_ID
