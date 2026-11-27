"""AUD-004/005 审查 R1（``code_review_report_aud004_005_r1.md``）修复的护栏用例。

审查结论 approved=false，除 BLOCKER-1（夹带他卡断言，已由 t_76f86906 处置）外，
本文件覆盖本卡修复的 4 条问题，全部按「效果级」断言，而不是只看函数返回值：

* **MAJOR-1**：设备 ``CONFIG_FAILED`` 后每个 tick 无退避重推同一版本（实测 3 tick =
  3 次）。修复后按 ``(runtime, desired_version)`` 记失败次数 → 指数退避 + 上限；
  超限落明确失败态（``APPLY_RETRY_EXHAUSTED(...)``）+ ``config.apply.retry_exhausted``
  审计告警；新版本发布重置计数（自愈路径不受影响）。
* **MINOR-1**：空白名单的「未配置」回执绕过群/@ 门禁 → 群聊逐条回执刷屏。修复后
  群聊不投递回执，且门禁原因（``GROUP_NOT_ALLOWED`` / ``MENTION_REQUIRED``）如实落库。
  **v1.1.1 FIX-D9（人类裁决 2026-11-27）**：空白名单本身已从 fail-closed 改为
  「允许所有用户」，本文件的对应用例改为断言「开放态**仍**受群/@ 门禁约束」。
* **MINOR-2**：``mark_applied`` 无条件置 ``online`` → 组件故障型 degraded 在应用配置
  后被短暂抹平（假 online 窗口）。修复后只有「配置失败导致的 degraded」才收敛 online。
* **MINOR-3**：dedupe 先于鉴权 → 被拒消息的 ``msg_id`` 已被消费，补白名单后重投被判
  duplicate 且无回执。修复后鉴权通过才落 dedupe。

MAJOR-1 的用例走真实控制面链路（真实 DB / Envelope / Hub + ControlPlane + handlers，
只把 WebSocket 换成进程内 FakeWebSocket），时间窗口用可控时钟驱动，不靠 ``sleep``
赌时序。
"""

from __future__ import annotations

import copy
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from console.db.models import AuditEvent, ConfigAssignment, Runtime
from console.services import config_service
from runtime.channels.wecom import (
    InboundMessage,
    WeComChannel,
    WeComConfig,
)
from shared.protocols.config_schema import default_runtime_config
from shared.protocols.envelope import EnvelopeType
from tests.test_audit_aud004_005 import (  # noqa: F401 - 复用 AUD-004/005 的设备侧工具
    apply_baseline,
    make_template,
    publish,
    snapshot,
)
from tests.test_control_protocol import ack_command, connect, hello, make_runtime, send

pytestmark = pytest.mark.asyncio

#: 测试用退避参数。基值取秒级，让「窗口内/窗口外」的判定不被用例自身的毫秒级开销
#: 干扰（时间由可控时钟推进，不需要 sleep，所以数值大不拖慢用例）。
RETRY_BASE = 5.0
RETRY_FACTOR = 2.0
RETRY_CAP = 20.0
MAX_ATTEMPTS = 3


# ---------------------------------------------------------------------------
# 企微通道层：MINOR-1 / MINOR-3
# ---------------------------------------------------------------------------


def _config(**overrides) -> WeComConfig:
    base = dict(
        bot_id="bot-1",
        runtime_id="rt-wecom",
        allowed_users=["zhangsan", "lisi"],
        allowed_groups=["group-1"],
        require_mention=True,
        ack_message="已收到，处理中…",
        max_segment_chars=120,
        write_approval_required=True,
        dedupe_ttl_seconds=300,
    )
    base.update(overrides)
    return WeComConfig(**base)


def _msg(text: str = "你好", *, msg_id: str = "m-1", chat_type: str = "single",
         user_id: str = "zhangsan", chat_id: str = "", mentions: bool = False) -> InboundMessage:
    return InboundMessage(
        msg_id=msg_id, user_id=user_id, chat_type=chat_type, chat_id=chat_id,
        text=text, mentions_bot=mentions,
    )


async def test_open_whitelist_still_respects_group_gates(tmp_path) -> None:
    """空白名单（v1.1.1 FIX-D9：允许所有用户）**不绕过群聊门禁**。

    MINOR-1 的原始诉求是「空白名单不能绕过群/@ 门禁刷屏/收到不该处理的消息」；
    v1.1.1 人类裁决把空白名单从 fail-closed 改为开放态后，这条诉求依然成立：
    允许的群 + @机器人 → 正常处理；未登记群 / 未 @ → 仍是 GROUP_NOT_ALLOWED /
    MENTION_REQUIRED（静默忽略，0 回执 0 runner 调用）。
    """
    calls: list[str] = []

    async def runner(session_key: str, text: str) -> str:
        calls.append(text)
        return "答复"

    channel = WeComChannel(_config(allowed_users=[]), runner=runner, state_dir=tmp_path)

    # 1) 群在允许列表 + @ 了机器人：开放态下正常处理（基线 b81a007 这里是「未配置」拒绝）。
    mentioned = await channel.handle(_msg(
        msg_id="empty-g1", chat_type="group", chat_id="group-1", mentions=True,
    ))
    assert mentioned.status == "replied"
    assert mentioned.reply == "答复"

    # 2) 群不在允许列表 / 未 @ 机器人：门禁原因如实（门禁优先，与用户白名单无关）。
    wrong_group = await channel.handle(_msg(
        msg_id="empty-g2", chat_type="group", chat_id="group-x", mentions=True,
    ))
    assert wrong_group.status == "ignored"
    assert wrong_group.reason == "GROUP_NOT_ALLOWED"
    assert wrong_group.segments == [] and wrong_group.reply == ""

    no_mention = await channel.handle(_msg(
        msg_id="empty-g3", chat_type="group", chat_id="group-1", mentions=False,
    ))
    assert no_mention.status == "ignored"
    assert no_mention.reason == "MENTION_REQUIRED"
    assert no_mention.segments == [] and no_mention.reply == ""

    # 3) 私聊：开放态下同样放行（任何 userid 都能触发）。
    dm = await channel.handle(_msg(msg_id="empty-dm", chat_type="single", user_id="intruder"))
    assert dm.status == "replied"
    assert dm.reply == "答复"

    assert calls == ["你好", "你好"], "只有通过门禁的两条消息可以进 runner"


async def test_rejected_message_is_not_dedupe_marked(tmp_path) -> None:
    """MINOR-3：被拒消息不消费 msg_id —— 补上白名单后同 msg_id 重投必须被处理。"""
    calls: list[str] = []

    async def runner(session_key: str, text: str) -> str:
        calls.append(text)
        return "答复"

    # 非空白名单才有「拒绝」：stranger 不在 ["zhangsan"] 内 → USER_NOT_ALLOWED。
    channel = WeComChannel(_config(allowed_users=["zhangsan"]), runner=runner,
                           state_dir=tmp_path)
    rejected = await channel.handle(_msg(msg_id="redeliver-1", user_id="stranger"))
    assert rejected.status == "ignored"
    assert rejected.reason == "USER_NOT_ALLOWED"

    # 管理员把 stranger 加进白名单后，网关按同一 msg_id 重投（同一通道实例）。
    channel.config = _config(allowed_users=["zhangsan", "stranger"])
    redelivered = await channel.handle(_msg(msg_id="redeliver-1", user_id="stranger"))
    assert redelivered.status != "duplicate", (
        "被拒消息的 msg_id 不应被 dedupe 消费，否则补白名单后重投会被静默丢弃"
    )
    assert redelivered.status == "replied"
    assert calls == ["你好"]

    # 通过鉴权后的重复投递仍然去重（幂等护栏不回退）。
    again = await channel.handle(_msg(msg_id="redeliver-1", user_id="stranger"))
    assert again.status == "duplicate"
    assert len(calls) == 1


# ---------------------------------------------------------------------------
# 控制面：MAJOR-1 退避 + 上限
# ---------------------------------------------------------------------------


class _Clock:
    """可控时钟：``plane._now()`` 的偏移量由用例逐步推进（不 sleep）。"""

    def __init__(self) -> None:
        self.offset = 0.0

    def __call__(self) -> datetime:
        return datetime.now(timezone.utc) + timedelta(seconds=self.offset)


def _shrink_retry_windows(app) -> None:
    """把退避参数压到测试量级（plane 与 handlers 共用同一个 Settings 实例）。"""
    settings = app.state.plane.settings
    settings.control_config_max_apply_attempts = MAX_ATTEMPTS
    settings.control_config_retry_base_seconds = RETRY_BASE
    settings.control_config_retry_backoff_factor = RETRY_FACTOR
    settings.control_config_retry_max_seconds = RETRY_CAP


def _assignment(app, runtime_id: str) -> tuple[ConfigAssignment, dict]:
    with app.state.session_factory() as db:
        assignment = db.query(ConfigAssignment).filter_by(runtime_id=runtime_id).one()
        return (
            assignment,
            {
                "reconcile": assignment.reconcile_status,
                "error_code": assignment.last_error_code,
                "attempts": assignment.apply_attempts,
                "attempts_version": assignment.apply_attempts_version_id,
            },
        )


def _config_pushes(specs) -> list:
    return [spec for spec in specs if spec.kind == "config"]


async def _report_config_failed(app, connection, ws, runtime_id: str, version_id: str,
                                *, seq: int, expected_attempts: int, error: str = "SCHEMA_INVALID") -> dict:
    """设备上报 CONFIG_FAILED（真实协议），返回 ACK 里的 result。"""
    await send(
        app, connection, seq, EnvelopeType.CONFIG_FAILED,
        {"version_id": version_id, "error_code": error, "message": "设备校验失败，拒绝应用"},
        runtime_id=runtime_id, correlation_id=version_id,
    )
    ack = await ws.wait_for(
        lambda e: e.type is EnvelopeType.ACK
        and (e.payload.get("result") or {}).get("attempts") == expected_attempts
        and (e.payload.get("result") or {}).get("version_id") == version_id,
        timeout=5.0,
    )
    return ack.payload["result"]


async def _tick(app, connection, ws, *, ack_sequences: list[int], runtime_id: str,
                expect_push: bool, expect_version: str | None = None) -> list:
    """一次 tick：``expect_push`` 时等到 CONFIG_DESIRED 真正落地并如实 ACK 掉。"""
    before = len(ws.find(EnvelopeType.CONFIG_DESIRED))
    seen_ids = {envelope.message_id for envelope in ws.find(EnvelopeType.CONFIG_DESIRED)}
    launched = await app.state.plane.tick()
    pushes = _config_pushes(launched)
    if expect_push:
        assert len(pushes) == 1, f"预期下发 1 条配置，实际 {len(pushes)}"
        # dispatch 是异步任务：等它真的把**新的一条** CONFIG_DESIRED 发到设备。
        desired = await ws.wait_for(
            lambda e: e.type is EnvelopeType.CONFIG_DESIRED
            and e.message_id not in seen_ids
            and (expect_version is None or e.correlation_id == expect_version),
            timeout=5.0,
        )
        assert len(ws.find(EnvelopeType.CONFIG_DESIRED)) == before + 1
        await ack_command(app, connection, desired, sequences=ack_sequences,
                          runtime_id=runtime_id)
    else:
        assert pushes == [], f"不应下发配置，实际下发 {len(pushes)} 条"
    await app.state.plane.wait_idle()
    assert len(ws.find(EnvelopeType.CONFIG_DESIRED)) == (
        before + 1 if expect_push else before
    ), "CONFIG_DESIRED 下发次数与预期不符"
    return pushes


async def test_config_failed_retries_backoff_then_exhaust_and_reset(app, monkeypatch) -> None:
    """MAJOR-1：CONFIG_FAILED → 指数退避 → 有界重试 → 耗尽即停 → 新版本重置计数。

    审查 R1 的实测缺陷：设备连续 CONFIG_FAILED 后，3 个 tick 产生 3 次 config 下发
    （无退避、无上限），每轮再写 ``mark_failed`` + ``config.apply.failed`` 审计。
    """
    clock = _Clock()
    monkeypatch.setattr("console.control.plane._now", clock)
    _shrink_retry_windows(app)

    runtime_id, _ = await make_runtime(app, name="rt-aud005-retry")
    body_good = default_runtime_config()
    template_id = make_template(app, runtime_id, body_good)

    baseline_id = publish(app, template_id, body_good, "retry baseline")
    apply_baseline(app, runtime_id, baseline_id)
    assert snapshot(app, runtime_id)["status"] == "online"

    ws, connection = await connect(app, "runtime", runtime_id)
    await hello(app, connection, ws, device_type="runtime", device_id=runtime_id)
    sequences = [1]

    # 1) 发布一份设备会拒绝的版本 → 正常下发一次
    body_bad = copy.deepcopy(body_good)
    body_bad["provider"]["base_url"] = "http://127.0.0.1:9/v1"
    bad_id = publish(app, template_id, body_bad, "bad config")
    await _tick(app, connection, ws, ack_sequences=sequences, runtime_id=runtime_id, expect_push=True)
    first = ws.find(EnvelopeType.CONFIG_DESIRED)[-1]
    assert first.correlation_id == bad_id

    # 2) 设备明确拒绝应用 → 第 1 次失败（attempts=1）
    result = await _report_config_failed(
        app, connection, ws, runtime_id, bad_id, seq=5, expected_attempts=1,
    )
    assert result["retry_exhausted"] is False
    state = _assignment(app, runtime_id)[1]
    assert state["reconcile"] == "failed" and state["attempts"] == 1
    assert state["error_code"] == "SCHEMA_INVALID"

    # 3) 退避窗口内：连续 3 个 tick 都不下发（旧实现此处 3 tick = 3 次重推）
    for _ in range(3):
        await _tick(app, connection, ws, ack_sequences=sequences, runtime_id=runtime_id, expect_push=False)
    assert _assignment(app, runtime_id)[1]["attempts"] == 1

    # 4) 退避窗口未满（0.5×窗口）仍被挡住；过了窗口才允许第 2 次尝试。
    clock.offset = RETRY_BASE * 0.5
    await _tick(app, connection, ws, ack_sequences=sequences, runtime_id=runtime_id, expect_push=False)
    clock.offset = RETRY_BASE * 1.2
    await _tick(app, connection, ws, ack_sequences=sequences, runtime_id=runtime_id, expect_push=True)

    # 5) 第 2 次失败 → 退避窗口翻倍（base×factor）；1.2×base 时仍应被挡住
    #    → 断言的是「间隔按指数增长」，而不是固定间隔重推。
    await _report_config_failed(
        app, connection, ws, runtime_id, bad_id, seq=6, expected_attempts=2,
    )
    clock.offset = RETRY_BASE * 1.2
    await _tick(app, connection, ws, ack_sequences=sequences, runtime_id=runtime_id, expect_push=False)
    clock.offset = RETRY_BASE * RETRY_FACTOR * 1.2
    await _tick(app, connection, ws, ack_sequences=sequences, runtime_id=runtime_id, expect_push=True)

    # 6) 第 3 次失败 = 上限 → 明确失败态 + 审计告警，且此后不再重推同一版本
    result = await _report_config_failed(
        app, connection, ws, runtime_id, bad_id, seq=7, expected_attempts=MAX_ATTEMPTS,
    )
    assert result["retry_exhausted"] is True
    state = _assignment(app, runtime_id)[1]
    assert state["reconcile"] == "failed"
    assert state["attempts"] == MAX_ATTEMPTS
    assert str(state["error_code"]).startswith(config_service.APPLY_RETRY_EXHAUSTED_CODE)

    with app.state.session_factory() as db:
        exhausted = db.query(AuditEvent).filter_by(
            action="config.apply.retry_exhausted", target_id=bad_id,
        ).all()
        assert len(exhausted) == 1, "重试耗尽必须留一条审计告警"
        assert '"attempts": 3' in exhausted[0].detail_json.replace("'", '"')
        # 审计增长有界：只有 3 条 apply.failed（旧实现逐 tick 累加）
        failed = db.query(AuditEvent).filter_by(
            action="config.apply.failed", target_id=bad_id,
        ).all()
        assert len(failed) == MAX_ATTEMPTS

    # 7) 退避窗口早已过期也不再自动重推（上限是硬约束）
    clock.offset = 30.0  # < 45s 离线阈值，避免 runtime 被判 offline 干扰本断言
    await _tick(app, connection, ws, ack_sequences=sequences, runtime_id=runtime_id, expect_push=False)

    # 8) 人工修复后发布新版本 → 计数重置，下发恢复（自愈路径不被上限堵死）
    body_fix = copy.deepcopy(body_good)
    body_fix["provider"]["base_url"] = "http://127.0.0.1:8/v1"
    fix_id = publish(app, template_id, body_fix, "retry fix")
    assert _assignment(app, runtime_id)[1]["attempts"] == 0
    await _tick(app, connection, ws, ack_sequences=sequences, runtime_id=runtime_id, expect_push=True)
    assert ws.find(EnvelopeType.CONFIG_DESIRED)[-1].correlation_id == fix_id

    # 9) 设备按真实双阶段协议应用修复版 → 收敛 online / in_sync，失败账本清空
    await send(app, connection, 20, EnvelopeType.CONFIG_FETCH, {"version_id": fix_id},
               runtime_id=runtime_id, correlation_id=fix_id)
    fetch_ack = await ws.wait_for(
        lambda e: e.type is EnvelopeType.ACK
        and (e.payload.get("result") or {}).get("body") is not None
    )
    fetched = fetch_ack.payload["result"]
    await send(app, connection, 21, EnvelopeType.CONFIG_PREPARED,
               {"version_id": fix_id, "sha256": fetched["sha256"],
                "change_class": fetched["change_class"]},
               runtime_id=runtime_id, correlation_id=fix_id)
    await ws.wait_for(
        lambda e: e.type is EnvelopeType.ACK
        and (e.payload.get("result") or {}).get("stage") == "prepared"
    )
    await send(app, connection, 22, EnvelopeType.CONFIG_APPLIED,
               {"version_id": fix_id, "sha256": fetched["sha256"],
                "change_class": fetched["change_class"]},
               runtime_id=runtime_id, correlation_id=fix_id)
    await ws.wait_for(
        lambda e: e.type is EnvelopeType.ACK
        and (e.payload.get("result") or {}).get("applied_version_id") == fix_id
    )
    await app.state.plane.wait_idle()

    converged = snapshot(app, runtime_id)
    # 「配置失败导致的 degraded」应用修复版后可以收敛 online（MINOR-2 的例外分支）。
    assert converged["status"] == "online", converged
    assert converged["reconcile"] == "in_sync"
    assert converged["applied"] == fix_id == converged["desired"]
    assert _assignment(app, runtime_id)[1]["attempts"] == 0


async def test_component_degraded_is_not_masked_by_mark_applied(app, monkeypatch) -> None:
    """MINOR-2：组件故障型 degraded 应用配置后**保持** degraded，只由心跳复算 online。"""
    clock = _Clock()
    monkeypatch.setattr("console.control.plane._now", clock)
    _shrink_retry_windows(app)

    runtime_id, _ = await make_runtime(app, name="rt-aud005-degraded")
    body = default_runtime_config()
    template_id = make_template(app, runtime_id, body)
    first_id = publish(app, template_id, body, "component baseline")
    apply_baseline(app, runtime_id, first_id)

    ws, connection = await connect(app, "runtime", runtime_id)
    await hello(app, connection, ws, device_type="runtime", device_id=runtime_id)
    sequences = [1]

    # 1) 心跳上报通道组件异常 → degraded（成因不是配置应用失败）
    heartbeat = await _beat(app, connection, ws, runtime_id, seq=2,
                            components={"channels": "error", "runner": "ok"})
    assert heartbeat.payload["ok"] is True
    assert snapshot(app, runtime_id)["status"] == "degraded"

    # 2) 发布新配置并成功应用：状态不得被抹成 online（假 online 窗口）
    body_next = copy.deepcopy(body)
    body_next["runner"]["max_model_calls"] = 1
    next_id = publish(app, template_id, body_next, "component next")
    await _tick(app, connection, ws, ack_sequences=sequences, runtime_id=runtime_id, expect_push=True)
    await _apply_version(app, connection, ws, runtime_id, next_id, seq_base=10)

    applied = snapshot(app, runtime_id)
    assert applied["applied"] == next_id
    assert applied["status"] == "degraded", (
        "组件仍异常时应用配置不得无条件置 online（审查 MINOR-2 的假 online 窗口）"
    )

    # 3) 组件恢复的心跳才是收敛 online 的唯一来源
    await _beat(app, connection, ws, runtime_id, seq=30,
                components={"channels": "ok", "runner": "ok"})
    assert snapshot(app, runtime_id)["status"] == "online"


async def _beat(app, connection, ws, runtime_id: str, *, seq: int,
                status: str = "online", components: dict | None = None):
    from shared.protocols.envelope import make_envelope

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


async def _apply_version(app, connection, ws, runtime_id: str, version_id: str, *,
                         seq_base: int) -> None:
    """设备侧双阶段应用（FETCH → PREPARED → APPLIED），真实协议。"""
    await send(app, connection, seq_base, EnvelopeType.CONFIG_FETCH, {"version_id": version_id},
               runtime_id=runtime_id, correlation_id=version_id)
    fetch_ack = await ws.wait_for(
        lambda e: e.type is EnvelopeType.ACK
        and (e.payload.get("result") or {}).get("body") is not None
    )
    fetched = fetch_ack.payload["result"]
    await send(app, connection, seq_base + 1, EnvelopeType.CONFIG_PREPARED,
               {"version_id": version_id, "sha256": fetched["sha256"],
                "change_class": fetched["change_class"]},
               runtime_id=runtime_id, correlation_id=version_id)
    await ws.wait_for(
        lambda e: e.type is EnvelopeType.ACK
        and (e.payload.get("result") or {}).get("stage") == "prepared"
    )
    await send(app, connection, seq_base + 2, EnvelopeType.CONFIG_APPLIED,
               {"version_id": version_id, "sha256": fetched["sha256"],
                "change_class": fetched["change_class"]},
               runtime_id=runtime_id, correlation_id=version_id)
    await ws.wait_for(
        lambda e: e.type is EnvelopeType.ACK
        and (e.payload.get("result") or {}).get("applied_version_id") == version_id
    )
    await app.state.plane.wait_idle()
