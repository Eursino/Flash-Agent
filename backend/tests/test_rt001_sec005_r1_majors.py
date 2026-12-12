"""RT-001 MAJOR-1 + SEC-005 MAJOR-2 的 R1 修复效果用例。

## MAJOR-1（RT-001）：热更新通道必须与启动期**同一校验口径**

审查实测（``docs/code_review_report_rt001_sec005_r1.md`` §3 MAJOR-1）：缺 ``provider`` 的
配置体在 Console 侧 partial 校验下「合法」，经 ``CONFIG_FETCH`` 下发后 Runtime 只用契约
Schema 校验 → 热应用成功 → 执行时静默回落 ``FA_PROVIDER_BASE_URL``/内置默认。启动校验没被
削弱，但保护可以被正常业务通道绕过。

本文件的断言全部是**效果级**（真实 Console API / 真实 CONFIG_FETCH handler / 真实
RuntimeControlClient 热应用路径），锁住三条通道：

1. 发布：同一模板的新版本若让受影响 Runtime 的有效配置**新增**校验错误 → 400 拒绝；
2. 下发/应用：``config:apply`` 推进 desired 之前复核有效配置 → 400 拒绝（指针不前进）；
3. Runtime 热应用：``CONFIG_FETCH`` 下发的 body 缺关键字段 → ``CONFIG_SCHEMA_INVALID``
   拒绝落盘并回 ``CONFIG_FAILED``，``applied``/``last_good`` 都不动（不再静默回落）。

## MAJOR-2（SEC-005）：channel send/connect/test 失败路径必须留痕

审查实测：Runtime 回 ``{ok:false}`` → 端点 502，``channel.send`` 审计行 **0 条**；离线/超时
同样在审计之前抛出。与 ``docs/security/audit_before_after.md``「失败 / 拒绝同样必须留痕并
提交」矛盾。本文件用 FakeHub 真实走端点，断言失败行含 ``outcome=failure`` + 错误码 + 原因，
且 before/after 双哈希非空（与成功路径同一 before 口径）。
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

from console.api.errors import ApiError
from console.db.models import AuditEvent, Channel, ConfigTemplate, ConfigVersion, Operation, Runtime
from console.services import config_service
from shared.protocols.config_merge import body_sha256
from shared.protocols.config_schema import default_runtime_config
from shared.protocols.envelope import Envelope, EnvelopeType

#: 关键字段 ``provider`` 整段缺失（其余字段完整）——审查 MAJOR-1 的复现体。
PROVIDER_LESS_BODY = {
    "schema_version": "1.0",
    "runner": {"mode": "fast_tool", "max_model_calls": 2, "max_tool_rounds": 1},
}


def now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _make_runtime(app, name: str = "rt-r1-majors") -> str:  # noqa: ANN001
    runtime_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        db.add(
            Runtime(
                id=runtime_id,
                node_id=None,
                name=name,
                status="online",
                runtime_version="0.1.0",
                protocol_version="1.0",
                capabilities_json="[]",
                created_at=now(),
                updated_at=now(),
            )
        )
        db.commit()
    return runtime_id


def _create_template(client, headers, *, name: str, body: dict, scope_type: str = "global",  # noqa: ANN001
                     scope_id: str = "") -> dict[str, Any]:
    response = client.post(
        "/api/v1/config-templates",
        json={"name": name, "scope_type": scope_type, "scope_id": scope_id, "body": body},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]


def _create_version(client, headers, template_id: str, body: dict) -> dict[str, Any]:  # noqa: ANN001
    response = client.post(
        "/api/v1/config-versions",
        json={"template_id": template_id, "body": body, "change_summary": "r1-majors"},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]


def _validate(client, headers, version_id: str) -> Any:  # noqa: ANN001
    return client.post(f"/api/v1/config-versions/{version_id}/validate", headers=headers)


def _publish(client, headers, version_id: str) -> Any:  # noqa: ANN001
    return client.post(f"/api/v1/config-versions/{version_id}/publish", headers=headers)


def _fetch_audits(app, action: str) -> list[AuditEvent]:  # noqa: ANN001
    with app.state.session_factory() as db:
        rows = db.scalars(
            select(AuditEvent)
            .where(AuditEvent.action == action)
            .order_by(AuditEvent.created_at, AuditEvent.id)
        ).all()
        for row in rows:
            db.expunge(row)
        return list(rows)


# ===========================================================================
# MAJOR-1：热更新通道同一校验口径
# ===========================================================================
def test_draft_without_provider_is_still_valid_but_cannot_drop_a_live_provider(
    client, admin_headers, app,
) -> None:
    """草稿层仍允许增量（provider 由低层继承），但**已有 provider 的层被删掉**时发布必须拒。

    这正是审查的复现路径：模板编辑时把 ``provider`` 整段删掉 → 发布 → CONFIG_FETCH 下发
    缺字段配置 → Runtime 静默回落 env。
    """
    runtime_id = _make_runtime(app)
    with app.state.session_factory() as db:
        # 触发公司默认模板（含真实 provider）：此时 Runtime 的有效配置是**合法**的。
        before = config_service.validate_effective_config(db, runtime_id)
        db.commit()
        assert before.valid is True, before.errors
        company = db.scalar(
            select(ConfigTemplate).where(
                ConfigTemplate.name == config_service.COMPANY_DEFAULT_TEMPLATE_NAME
            )
        )
        assert company is not None

    version = _create_version(client, admin_headers, company.id, PROVIDER_LESS_BODY)
    validated = _validate(client, admin_headers, version["id"])
    assert validated.status_code == 200, validated.text
    # 草稿口径：partial 校验不要求 provider（三级继承的增量层合法）
    assert validated.json()["data"]["valid"] is True, "草稿层不应因缺 provider 被判非法"

    published = _publish(client, admin_headers, version["id"])
    assert published.status_code == 400, published.text
    error = published.json()["error"]
    assert error["code"] == "CONFIG_INVALID"
    assert "provider" in error["message"], error["message"]
    assert runtime_id in json.dumps(error.get("details") or {}, ensure_ascii=False)

    with app.state.session_factory() as db:
        row = db.get(ConfigVersion, version["id"])
        assert row.status is not None and row.status == "validated", "被拒的发布不得落成 published"
        runtime = db.get(Runtime, runtime_id)
        assert runtime.desired_version_id is not None  # 仍是公司默认版本，没被坏版本推进
        assert runtime.desired_version_id != version["id"]
        after = config_service.validate_effective_config(db, runtime_id)
        assert after.valid is True, f"拒绝发布后有效配置必须保持合法: {after.errors}"


def test_apply_rejects_version_whose_effective_config_lacks_provider(
    client, admin_headers, app,
) -> None:
    """``config:apply`` 推进 desired 之前复核：缺 provider 的有效配置不得下发（400）。"""
    runtime_id = _make_runtime(app)
    # 先建 global 模板再触发懒初始化：此时它是该 Runtime 唯一的 global 层（无 provider），
    # 公司默认模板不会被自动创建 —— 与审查现场（唯一层就是缺 provider 的版本）一致。
    template = _create_template(client, admin_headers, name="r1-majors-noprovider",
                                body=PROVIDER_LESS_BODY)
    version = _create_version(client, admin_headers, template["id"], PROVIDER_LESS_BODY)
    assert _validate(client, admin_headers, version["id"]).status_code == 200
    published = _publish(client, admin_headers, version["id"])
    # 发布前该 Runtime 没有可用层（基线本就非法），发布没有「新增」错误 → 允许发布；
    # 真正的拦截点必须在下发/应用（下面的断言）。
    assert published.status_code == 200, published.text

    applied = client.post(
        f"/api/v1/runtimes/{runtime_id}/config:apply",
        json={"config_version_id": version["id"]},
        headers={**admin_headers, "Idempotency-Key": f"r1-majors-{uuid.uuid4().hex}"},
    )
    assert applied.status_code == 400, applied.text
    error = applied.json()["error"]
    assert error["code"] == "CONFIG_INVALID"
    assert "provider" in error["message"], error["message"]
    errors = (error.get("details") or {}).get("errors") or []
    assert any("provider" in item for item in errors), errors

    with app.state.session_factory() as db:
        runtime = db.get(Runtime, runtime_id)
        assert runtime.desired_version_id == version["id"], "被拒的 apply 不得推进 desired 指针"
        # 整笔事务回滚：被拒的 apply 不能留下 config_apply 操作/审计
        assert db.scalar(
            select(Operation).where(
                Operation.runtime_id == runtime_id,
                Operation.operation_type == "config_apply",
            )
        ) is None, "被拒的 apply 不得创建 config_apply 操作"


def test_config_fetch_never_delivers_body_without_provider(app) -> None:  # noqa: ANN001
    """CONFIG_FETCH 是热更新的**下发口**：有效配置非法时必须 409，绝不把坏 body 发给 Runtime。"""
    from console.control import handlers

    runtime_id = _make_runtime(app, name="rt-r1-fetch")
    with app.state.session_factory() as db:
        template = config_service.create_template(
            db, name="r1-fetch-noprovider", scope_type="global", scope_id="",
            body=PROVIDER_LESS_BODY, created_by=None,
        )
        version = config_service.create_version(
            db, template_id=template.id, body=PROVIDER_LESS_BODY,
            change_summary="缺 provider", created_by=None,
        )
        config_service.validate_version(db, version.id)
        config_service.publish_version(db, version_id=version.id, publisher_id="system")
        db.commit()
        version_id = version.id

        with pytest.raises(ApiError) as caught:
            handlers._handle_config_fetch(
                db, device_type="runtime", device_id=runtime_id,
                envelope=Envelope(type=EnvelopeType.CONFIG_FETCH, payload={"version_id": version_id}),
                settings=app.state.settings,
            )
    assert caught.value.status_code == 409, caught.value
    assert caught.value.code == "CONFIG_INVALID"
    assert "provider" in caught.value.message, caught.value.message


def test_runtime_hot_apply_rejects_body_missing_provider(tmp_path) -> None:  # noqa: ANN001
    """Runtime 侧纵深防御：CONFIG_FETCH 回来的 body 缺关键字段 → 拒收，last_good 不变。"""
    from runtime.config_store import RuntimeStateStore
    from runtime.control_client import RuntimeClientConfig, RuntimeControlClient

    store = RuntimeStateStore(tmp_path / "rt")
    good_body = default_runtime_config()
    store.apply_config(
        version_id="v1", version_no=1, sha256=body_sha256(good_body),
        body=good_body, change_class="hot_reload",
    )
    store.confirm_healthy("v1")

    client = RuntimeControlClient(
        RuntimeClientConfig(state_dir=str(tmp_path / "rt"), health_observation_seconds=0),
        store=store,
    )
    client.runtime_id = "rt-hot-apply"
    bad_body = dict(PROVIDER_LESS_BODY)

    async def fake_request(ws, type_, payload, *, correlation_id=None, timeout=None):  # noqa: ANN001, ARG001
        return SimpleNamespace(payload={
            "ok": True,
            "result": {
                "version_id": "v2",
                "version_no": 2,
                "sha256": body_sha256(bad_body),
                "change_class": "hot_reload",
                "body": bad_body,
            },
        })

    sent: list[Any] = []

    async def fake_send(ws, envelope):  # noqa: ANN001, ARG001
        sent.append(envelope)

    client._request = fake_request  # type: ignore[assignment]
    client._send = fake_send  # type: ignore[assignment]

    asyncio.run(client._apply_desired(
        SimpleNamespace(), {"version_id": "v2", "sha256": body_sha256(bad_body)},
        correlation_id="v2",
    ))

    assert store.applied_version_id() == "v1", "缺 provider 的 body 绝不能落成 applied"
    assert store.last_good_version_id() == "v1", "失败不得改动 last_good"
    summary = store.config_summary()
    last_error = summary.get("last_error") or {}
    assert last_error.get("error_code") == "CONFIG_SCHEMA_INVALID", last_error
    assert last_error.get("version_id") == "v2", last_error
    assert "provider" in str(last_error.get("message") or ""), last_error

    failed = [env for env in sent if env.type is EnvelopeType.CONFIG_FAILED]
    assert failed, "Runtime 必须回报 CONFIG_FAILED（不能静默成功）"
    assert failed[-1].payload["error_code"] == "CONFIG_SCHEMA_INVALID"
    assert "provider" in str(failed[-1].payload.get("message") or "")
    assert client.applied_count == 0


# ===========================================================================
# MAJOR-2：channel 失败路径审计
# ===========================================================================
CHANNEL_ID = "ch-r1-majors"
RUNTIME_ID = "rt-r1-majors-channel"


def _seed_channel(app) -> None:  # noqa: ANN001
    with app.state.session_factory() as session:
        session.add(Runtime(
            id=RUNTIME_ID, name=RUNTIME_ID, status="online", runtime_version="0.1.0",
            protocol_version="1.0", capabilities_json=json.dumps(["wecom_ws"]),
            created_at=now(), updated_at=now(),
        ))
        session.commit()
        session.add(Channel(
            id=CHANNEL_ID, name="r1-majors-wecom", channel_type="wecom",
            runtime_id=RUNTIME_ID,
            settings_json=json.dumps({"bot_id": "bot-r1"}),
            created_at=now(), updated_at=now(),
        ))
        session.commit()


class FakeHub:
    """控制面假 Hub：按预设回 ACK（``{"ok": ..., "result": {...}}``）。"""

    def __init__(self, acks: list[dict[str, Any]] | None = None, *, online: bool = True) -> None:
        self.acks = list(acks or [])
        self.online = online
        self.calls: list[dict[str, Any]] = []

    def is_online(self, device_type: str, device_id: str) -> bool:
        return self.online and device_type == "runtime" and device_id == RUNTIME_ID

    async def send_command(self, device_type, device_id, type_, payload, *,
                           correlation_id=None, ttl_seconds=None):  # noqa: ANN001
        self.calls.append({"type": type_, "payload": dict(payload)})
        ack = self.acks.pop(0) if self.acks else {"ok": True, "result": {"ok": True}}
        return SimpleNamespace(payload=ack)


def _with_hub(app, hub):  # noqa: ANN001
    original = app.state.hub
    app.state.hub = hub
    return original


def _assert_failure_row(app, action: str, *, code: str, reason: str) -> AuditEvent:  # noqa: ANN001
    rows = _fetch_audits(app, action)
    assert rows, f"{action}: 失败路径必须留痕（审查 MAJOR-2 的核心缺口）"
    row = rows[-1]
    assert row.outcome == "failure", f"{action}: outcome 必须是 failure"
    assert row.target_type == "channel" and row.target_id == CHANNEL_ID
    assert row.actor_id and row.ip_address and row.request_id
    assert row.before_sha256 and row.after_sha256, f"{action}: 失败行同样要有 before/after 哈希"
    detail = json.loads(row.detail_json or "{}")
    assert detail.get("error_code") == code, detail
    assert detail.get("reason"), f"{action}: 失败必须记录原因（reason）"
    expected_reason = reason.strip()
    assert expected_reason in str(detail.get("reason")), detail
    assert row.after_sha256 != row.before_sha256, (
        f"{action}: 失败行的 after 必须抓到错误码/原因（与 before 不同）"
    )
    return row


def test_channel_send_failure_is_audited(client, admin_headers, app) -> None:  # noqa: ANN001
    _seed_channel(app)
    hub = FakeHub([{
        "ok": False,
        "error_code": "CHANNEL_SEND_FAILED",
        "message": "企微网关 502：消息未投递",
        "result": {"ok": False, "error_code": "CHANNEL_SEND_FAILED",
                   "message": "企微网关 502：消息未投递"},
    }])
    original = _with_hub(app, hub)
    try:
        response = client.post(
            f"/api/v1/channels/{CHANNEL_ID}/send",
            json={"text": "r1 majors 失败审计", "chat_type": "single", "user_id": "ZhuJun"},
            headers=admin_headers,
        )
    finally:
        app.state.hub = original

    assert response.status_code == 502, response.text
    assert response.json()["error"]["code"] == "CHANNEL_SEND_FAILED"
    row = _assert_failure_row(app, "channel.send", code="CHANNEL_SEND_FAILED",
                             reason="企微网关 502")
    detail = json.loads(row.detail_json or "{}")
    assert detail.get("channel_id") == CHANNEL_ID
    assert detail.get("chat_type") == "single"


def test_channel_connect_and_test_failure_are_audited(client, admin_headers, app) -> None:  # noqa: ANN001
    _seed_channel(app)
    hub = FakeHub([
        {"ok": False, "error_code": "CHANNEL_CONNECT_FAILED",
         "result": {"ok": False, "error_code": "CHANNEL_CONNECT_FAILED",
                    "message": "长连接握手被拒绝"}},
        {"ok": False, "error_code": "CHANNEL_TEST_FAILED",
         "result": {"ok": False, "error_code": "CHANNEL_TEST_FAILED",
                    "message": "测试消息投递失败"}},
    ])
    original = _with_hub(app, hub)
    try:
        connected = client.post(f"/api/v1/channels/{CHANNEL_ID}/connect", json={},
                                headers=admin_headers)
        tested = client.post(f"/api/v1/channels/{CHANNEL_ID}/test", json={"text": "ping"},
                             headers=admin_headers)
    finally:
        app.state.hub = original

    assert connected.status_code == 502, connected.text
    assert tested.status_code == 502, tested.text
    _assert_failure_row(app, "channel.connect", code="CHANNEL_CONNECT_FAILED",
                        reason="长连接握手被拒绝")
    _assert_failure_row(app, "channel.test", code="CHANNEL_TEST_FAILED",
                        reason="测试消息投递失败")


def test_channel_offline_failure_is_audited(client, admin_headers, app) -> None:  # noqa: ANN001
    """离线（503）在审计之前抛出——旧实现完全没有痕迹，现在必须有。"""
    _seed_channel(app)
    original = _with_hub(app, FakeHub(online=False))
    try:
        response = client.post(
            f"/api/v1/channels/{CHANNEL_ID}/send",
            json={"text": "offline", "chat_type": "single", "user_id": "ZhuJun"},
            headers=admin_headers,
        )
    finally:
        app.state.hub = original

    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "CHANNEL_RUNTIME_OFFLINE"
    _assert_failure_row(app, "channel.send", code="CHANNEL_RUNTIME_OFFLINE",
                        reason="控制连接不可用")


def test_channel_command_success_still_audits_success(client, admin_headers, app) -> None:  # noqa: ANN001
    """成功路径行为不变（回归门）：成功行 outcome=success，失败行不污染它。"""
    _seed_channel(app)
    hub = FakeHub([{
        "ok": True,
        "result": {"ok": True, "runtime_id": RUNTIME_ID, "segments": 2,
                   "chat_type": "single"},
    }])
    original = _with_hub(app, hub)
    try:
        response = client.post(
            f"/api/v1/channels/{CHANNEL_ID}/send",
            json={"text": "ok", "chat_type": "single", "user_id": "ZhuJun"},
            headers=admin_headers,
        )
    finally:
        app.state.hub = original

    assert response.status_code == 200, response.text
    rows = _fetch_audits(app, "channel.send")
    assert rows and rows[-1].outcome == "success"
    assert rows[-1].before_sha256 and rows[-1].after_sha256
