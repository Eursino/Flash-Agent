"""AUD-004 / AUD-005 效果级回归：白名单 fail-closed + degraded 配置自愈。

背景（``docs/requirements_coverage_audit.md``）：

* **AUD-004（P1）**：``allowed_users`` 默认空 = 放行所有人（fail-open），实测未授权用户
  消息被完整处理，违反需求 §6.4「禁止默认任意用户」。当年修复后空白名单是**未配置**：
  拒绝处理 + 如实回执，绝无 runner 调用。
  **v1.1.1 FIX-D9（人类裁决 2026-11-27，安全权衡已告知）明确覆盖本条**：空白名单
  回到「允许所有人入站」，一旦登记用户则仅白名单内用户可触发；本文件只保留 AUD-005
  设备侧回归，白名单语义的可执行用例见 ``tests/test_fix_d9_open_whitelist.py``。
* **AUD-005（P1）**：坏配置 → Runtime degraded → ``_collect_config_pushes`` 只对
  ``online`` 下发 → 修复版本再也到不了设备，rollback/reapply 同样卡死（不自愈死锁）。
  修复后 degraded 也下发，设备上报 CONFIG_APPLIED 即收敛回 ``online``。

AUD-005 的用例走**真实控制面链路**：真实 DB / 真实 Envelope / Hub + ControlPlane +
handlers（只把 WebSocket 换成进程内 FakeWebSocket，与 ``test_control_protocol`` 同一套
设备侧驱动方式），不 mock 被测函数本身。
"""

from __future__ import annotations

import copy
import uuid
from datetime import datetime, timezone

import pytest

from console.db.models import ConfigAssignment, ConfigVersion, Runtime
from console.services import config_service
from shared.protocols.config_schema import default_runtime_config
from shared.protocols.envelope import Envelope, EnvelopeType, make_envelope
from tests.test_control_protocol import (  # noqa: F401 - 复用设备侧驱动工具
    ack_command,
    connect,
    hello,
    make_runtime,
    send,
)

pytestmark = pytest.mark.asyncio


def now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def make_template(app, runtime_id: str, body: dict) -> str:
    """同一 Runtime 只用一个 runtime 作用域模板：避免多层同 scope 模板互相覆盖。"""
    with app.state.session_factory() as db:
        template = config_service.create_template(
            db, name=f"tpl-aud-{uuid.uuid4().hex[:8]}", scope_type="runtime",
            scope_id=runtime_id, body=body, created_by=None,
        )
        db.commit()
        return template.id


def publish(app, template_id: str, body: dict, summary: str) -> str:
    """产品路径发布：建版本 → validate → publish（publish 即把 desired 写向该版本）。"""
    with app.state.session_factory() as db:
        version = config_service.create_version(
            db, template_id=template_id, body=body, change_summary=summary, created_by=None,
        )
        config_service.validate_version(db, version.id)
        config_service.publish_version(db, version_id=version.id, publisher_id="system")
        db.commit()
        return version.id


def apply_baseline(app, runtime_id: str, version_id: str) -> None:
    """设备已应用某版本（有效配置哈希 = 合并后 body，与真实 CONFIG_APPLIED 同口径）。"""
    with app.state.session_factory() as db:
        effective = config_service.effective_config(db, runtime_id)
        config_service.mark_applied(
            db, runtime_id, version_id,
            sha256=config_service.body_sha256(effective), applied_body_value=effective,
        )
        db.commit()


def snapshot(app, runtime_id: str) -> dict:
    with app.state.session_factory() as db:
        runtime = db.get(Runtime, runtime_id)
        assignment = db.query(ConfigAssignment).filter_by(runtime_id=runtime_id).one()
        return {
            "status": runtime.status,
            "applied": runtime.applied_version_id,
            "desired": runtime.desired_version_id,
            "reconcile": assignment.reconcile_status,
        }


async def beat(app, connection, ws, runtime_id: str, *, seq: int, status: str,
               components: dict | None = None) -> Envelope:
    payload: dict = {"status": status, "version": "0.1.0"}
    if components:
        payload["components"] = components
    envelope = make_envelope(
        EnvelopeType.HEARTBEAT, payload=payload, sequence=seq, runtime_id=runtime_id,
    )
    await app.state.hub.handle_raw(connection, envelope.wire())
    return await ws.wait_for(
        lambda e: e.type is EnvelopeType.ACK
        and e.payload.get("acked_message_id") == envelope.message_id
    )


async def test_degraded_runtime_receives_fix_and_converges_online(app) -> None:
    """AUD-005：degraded 也下发配置；设备应用修复版本后自动收敛 online。"""
    runtime_id, _ = await make_runtime(app, name="rt-aud005")
    body_good = default_runtime_config()
    template_id = make_template(app, runtime_id, body_good)

    # 1) 基线：良好版本已应用
    good_id = publish(app, template_id, body_good, "aud005 baseline")
    apply_baseline(app, runtime_id, good_id)
    assert snapshot(app, runtime_id)["status"] == "online"

    ws, connection = await connect(app, "runtime", runtime_id)
    await hello(app, connection, ws, device_type="runtime", device_id=runtime_id)

    # 2) 坏配置被应用后，Runtime 心跳上报通道组件异常 → Console 置 degraded
    body_bad = copy.deepcopy(body_good)
    body_bad["provider"]["base_url"] = "http://127.0.0.1:9/v1"
    bad_id = publish(app, template_id, body_bad, "aud005 bad config")
    apply_baseline(app, runtime_id, bad_id)
    ack = await beat(app, connection, ws, runtime_id, seq=2, status="degraded",
                     components={"channels": "error", "provider": "ok", "runner": "ok"})
    assert ack.payload["ok"] is True
    state = snapshot(app, runtime_id)
    assert state["status"] == "degraded", state
    assert state["applied"] == bad_id

    # 3) 发布修复版本：degraded 状态下 Console 必须继续下发（修复前此处死锁）
    body_fix = copy.deepcopy(body_good)
    body_fix["provider"]["base_url"] = "http://127.0.0.1:8/v1"
    fix_id = publish(app, template_id, body_fix, "aud005 fix")
    assert snapshot(app, runtime_id)["desired"] == fix_id

    await app.state.plane.tick()
    desired = await ws.wait_for(
        lambda e: e.type is EnvelopeType.CONFIG_DESIRED and e.payload.get("version_id") == fix_id
    )
    assert desired.correlation_id == fix_id
    # 设备确认收到 CONFIG_DESIRED（真实 Runtime 同样会回 ACK）
    await ack_command(app, connection, desired, sequences=[2], runtime_id=runtime_id)

    # 4) 设备按真实双阶段协议应用修复版本（FETCH → PREPARED → APPLIED）
    await send(app, connection, 3, EnvelopeType.CONFIG_FETCH, {"version_id": fix_id},
               runtime_id=runtime_id, correlation_id=fix_id)
    fetch_ack = await ws.wait_for(
        lambda e: e.type is EnvelopeType.ACK
        and (e.payload.get("result") or {}).get("body") is not None
    )
    fetched = fetch_ack.payload["result"]

    await send(app, connection, 4, EnvelopeType.CONFIG_PREPARED,
               {"version_id": fix_id, "sha256": fetched["sha256"],
                "change_class": fetched["change_class"]},
               runtime_id=runtime_id, correlation_id=fix_id)
    await ws.wait_for(
        lambda e: e.type is EnvelopeType.ACK
        and (e.payload.get("result") or {}).get("stage") == "prepared"
    )

    await send(app, connection, 5, EnvelopeType.CONFIG_APPLIED,
               {"version_id": fix_id, "sha256": fetched["sha256"],
                "change_class": fetched["change_class"]},
               runtime_id=runtime_id, correlation_id=fix_id)
    await ws.wait_for(
        lambda e: e.type is EnvelopeType.ACK
        and (e.payload.get("result") or {}).get("applied_version_id") == fix_id
    )
    await app.state.plane.wait_idle()

    # 5) 收敛：版本指针/对账一致，且版本终态 applied。
    # MINOR-2（审查 R1）：本次 degraded 的成因是**组件异常**（心跳上报 channels=error），
    # 应用配置不能把它抹成 online —— 旧实现无条件 ``status="online"``，控制台会看到
    # 最长一个心跳周期的假 online。状态只由心跳按 components 复算。
    applied_state = snapshot(app, runtime_id)
    assert applied_state["status"] == "degraded", applied_state
    assert applied_state["applied"] == fix_id
    assert applied_state["desired"] == fix_id
    assert applied_state["reconcile"] == "in_sync"

    # 组件恢复的心跳 → 收敛 online（自愈闭环不变）
    await beat(app, connection, ws, runtime_id, seq=6, status="online",
               components={"channels": "ok", "provider": "ok", "runner": "ok"})
    converged = snapshot(app, runtime_id)
    assert converged["status"] == "online", converged
    assert converged["applied"] == fix_id
    assert converged["desired"] == fix_id
    assert converged["reconcile"] == "in_sync"
    with app.state.session_factory() as db:
        version = db.get(ConfigVersion, fix_id)
        assert config_service.version_lifecycle(version) == "applied"

    # 6) 自愈后进入稳态：applied == desired，再 tick 不重复下发
    launches_before = len(ws.find(EnvelopeType.CONFIG_DESIRED))
    launched = await app.state.plane.tick()
    await app.state.plane.wait_idle()
    assert [spec for spec in launched if spec.kind == "config"] == []
    assert len(ws.find(EnvelopeType.CONFIG_DESIRED)) == launches_before


async def test_offline_runtime_still_gets_no_config_push(app) -> None:
    """AUD-005 的边界：offline（设备确实收不到命令）仍不下发，不能靠失败重试刷屏。"""
    runtime_id, _ = await make_runtime(app, name="rt-aud005-offline")
    body = default_runtime_config()
    template_id = make_template(app, runtime_id, body)
    first_id = publish(app, template_id, body, "aud005 offline baseline")
    apply_baseline(app, runtime_id, first_id)

    # 不建立控制连接 = 设备离线；desired 指向新版本但设备收不到
    body_next = copy.deepcopy(body)
    body_next["runner"]["max_model_calls"] = 1
    next_id = publish(app, template_id, body_next, "aud005 offline next")
    with app.state.session_factory() as db:
        runtime = db.get(Runtime, runtime_id)
        runtime.status = "offline"
        db.add(runtime)
        db.commit()

    launched = await app.state.plane.tick()
    await app.state.plane.wait_idle()
    assert [spec for spec in launched if spec.kind == "config"] == []
    state = snapshot(app, runtime_id)
    assert state["desired"] == next_id
    assert state["applied"] == first_id
    assert state["reconcile"] != "in_sync"
