"""v1.3.1 F3 P1 FIX（t_a034411f）：审查 4 MINOR 的**证伪用例**。

审查依据 ``docs/code_review_report_v131_f3_card_be_r1.md`` 缺陷清单：

- MINOR-1（安全）：四眼/自批防护未实现（fix_log 声称复用四眼）——
  本文件证伪「``require_four_eyes`` 关闭时自批放行、开启时卡片与文本两路都拒绝，
  且审批单保持 pending、零执行」；
- MINOR-2（文档）：部署文档把台账路径写成不存在的 ``$FA_RUNTIME_DATA_DIR`` ——
  证伪「文档路径 = 代码真实路径」；
- MINOR-3（真机风险）：刷新/补发复用同一 ``task_id`` —— 证伪「新消息派生新
  ``task_id`` + Mock 网关按真机语义拒绝重复 ``task_id``」；
- MINOR-4（持久性）：``_atomic_write`` 未 fsync 目录 —— 证伪「rename 后 fsync 父目录」。

**基线（dc08f02）全红**：四眼开关是未知键/无判定；刷新补发复用原 task_id；
Mock 不校验重复 task_id；原子写只 fsync 文件。修后全绿。
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest

import runtime.channels.wecom as wecom_module
from runtime.channels.manager import ChannelManager, ChannelRuntime
from runtime.channels.wecom import (
    InboundMessage,
    WeComChannel,
    WeComConfig,
    WeComLongConnection,
    card_followup_task_id,
    parse_approval_command,
    self_approval_forbidden,
)
from runtime.channels.wecom_protocol import CARD_ACTION_APPROVE, Callback
from runtime.channels.transports import WeComBotTransport
from shared.protocols.channel_schema import (
    ChannelSettingError,
    channel_settings_defaults,
    normalize_channel_settings,
)
from tests.test_v131_f3_card import (
    PENDING_CALL,
    BlockingTransport,
    FakeToolRuntime,
    FakeTransport,
    _card_callback,
    _config,
    _run,
)
from tests.test_wecom_runtime_wiring import MockWeComServer

REPO_ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# 夹具：由「另一名 userid」发起的审批单（发起人 ≠ 审批人，四眼才有意义）
# ---------------------------------------------------------------------------
def _approval_from(channel: WeComChannel, *, initiator: str = "zhangsan",
                   text: str = "请创建工单 T-1") -> dict[str, Any]:
    message = InboundMessage(
        msg_id="m-seed-other", user_id=initiator, chat_type="single",
        chat_id=initiator, text=text, msg_type="text",
    )
    return channel.approvals.create(
        message=message, session_key=message.session_key(channel.config.runtime_id),
        text=text, pending_tool_calls=[dict(PENDING_CALL)],
        approval_reason="risk_level",
    )


# ---------------------------------------------------------------------------
# MINOR-1：四眼（自批）真正生效 —— 契约键 + 两条决策路径
# ---------------------------------------------------------------------------
def test_require_four_eyes_is_contract_setting_and_roundtrips():
    """契约键真实存在（旧实现未知键 → 400 INVALID_SETTING，审查 P35 现状）。"""
    normalized = normalize_channel_settings("wecom", {"require_four_eyes": True})
    assert normalized["require_four_eyes"] is True
    assert channel_settings_defaults("wecom")["require_four_eyes"] is False  # D9：默认关闭

    with pytest.raises(ChannelSettingError):
        normalize_channel_settings("wecom", {"require_four_eye": True})  # 拼错照拒

    config = WeComConfig.from_settings(
        {"bot_id": "bot-1", "require_four_eyes": True}, runtime_id="rt-wecom"
    )
    assert config.require_four_eyes is True

    # 重建通道（任务结束 → _settings_of round-trip）不能把开关丢掉。
    record = ChannelRuntime(config=config, fingerprint="f", channel=WeComChannel(config))
    manager = ChannelManager(runtime_id="rt-wecom")
    assert manager._settings_of(record)["require_four_eyes"] is True


def test_self_approval_decision_maps_both_sides_through_approvers():
    item = {"user_id": "ZhuJun"}
    approvers = ["ZhuJun=alice"]
    # 企微 userid 两侧都映射到同一 Console 账号 → 自批
    assert self_approval_forbidden(item, "alice", approvers) is True
    assert self_approval_forbidden(item, "ZhuJun", approvers) is False
    # 发起人不在 approvers（无映射）时按 userid 原值比较
    assert self_approval_forbidden({"user_id": "zhangsan"}, "zhangsan", approvers) is True
    assert self_approval_forbidden({"user_id": "zhangsan"}, "alice", approvers) is False
    # 无发起人身份（Console 侧创建/历史脏数据）不做判定，绝不放宽别的授权
    assert self_approval_forbidden({"user_id": ""}, "alice", approvers) is False


async def test_card_self_approval_denied_when_four_eyes_enabled(tmp_path):
    """发起人点自己的卡 → SELF_APPROVAL_FORBIDDEN，零执行，审批单保持 pending。"""
    runtime = FakeToolRuntime()
    channel = WeComChannel(
        _config(require_four_eyes=True), approval_runner=runtime, state_dir=tmp_path
    )
    item = _approval_from(channel, initiator="zhangsan")
    channel.approvals.note_card(
        item["id"], tasks={item["id"]: {"userid": "zhangsan", "chat_id": "zhangsan",
                                        "sent_at": "x", "state": "pending"}},
    )
    # 让 zhangsan 也成为审批人（否则会先被 NOT_APPROVER 拦掉，测不到四眼分支）
    channel.config.approvers = ["zhangsan=zhangsan", "ZhuJun=alice"]
    channel.config.allowed_users = ["zhangsan", "ZhuJun"]

    transport = FakeTransport([
        _card_callback(item["id"], event_key=CARD_ACTION_APPROVE, user_id="zhangsan",
                       msg_id="evt-self", req_id="cb-self")
    ])
    assert await _run(channel, transport, max_frames=1) == 1

    outcome = json.loads(json.dumps(transport.updates[-1][1]["template_card"]))
    assert "四眼" in outcome["main_title"]["title"]
    assert "发起人不能审批" in outcome["sub_title_text"]
    state = channel.approvals.get(item["id"])
    assert state is not None
    assert state["status"] == "pending"      # 未决策
    assert state["executed"] is False
    assert runtime.executed == []            # 零执行
    assert channel.card_decision_denied == 1
    event = channel.card_events.get("evt-self")
    assert event is not None
    assert event["outcome"] == "approval_self_forbidden"
    denial = [entry for entry in channel.log if entry.get("event") == "approval_command_denied"]
    assert denial and denial[-1]["reason"] == "SELF_APPROVAL_FORBIDDEN"


async def test_card_self_approval_allowed_when_flag_off(tmp_path):
    """D9 默认关闭：同一张自批卡在 flag 关闭时照旧执行（证明修复不放宽默认口径）。"""
    runtime = FakeToolRuntime()
    channel = WeComChannel(_config(require_four_eyes=False), approval_runner=runtime,
                           state_dir=tmp_path)
    item = _approval_from(channel, initiator="ZhuJun")
    transport = FakeTransport([
        _card_callback(item["id"], event_key=CARD_ACTION_APPROVE, user_id="ZhuJun",
                       msg_id="evt-off", req_id="cb-off")
    ])
    assert await _run(channel, transport, max_frames=1) == 1
    state = channel.approvals.get(item["id"])
    assert state is not None and state["executed"] is True
    assert runtime.executed == [dict(PENDING_CALL)]


async def test_text_command_self_approval_denied_when_four_eyes_enabled(tmp_path):
    """文本指令（P0 路径）共用同一入口，因此同样受四眼约束。"""
    runtime = FakeToolRuntime()
    channel = WeComChannel(
        _config(require_four_eyes=True), approval_runner=runtime, state_dir=tmp_path
    )
    item = _approval_from(channel, initiator="zhangsan")
    channel.config.approvers = ["zhangsan=zhangsan", "ZhuJun=alice"]
    channel.config.allowed_users = ["zhangsan", "ZhuJun"]

    command = parse_approval_command(f"批准 {item['id']}")
    assert command == (True, item["id"])
    message = InboundMessage(
        msg_id="m-text-self", user_id="zhangsan", chat_type="single",
        chat_id="zhangsan", text=f"批准 {item['id']}", msg_type="text",
    )
    result = await channel._handle_approval_command(
        message, message.session_key(channel.config.runtime_id), "trace-self", command
    )
    assert result is not None
    assert result.status == "approval_self_forbidden"
    assert result.reason == "SELF_APPROVAL_FORBIDDEN"
    state = channel.approvals.get(item["id"])
    assert state is not None
    assert state["status"] == "pending" and state["executed"] is False
    assert runtime.executed == []


# ---------------------------------------------------------------------------
# MINOR-2：部署文档台账路径与代码一致（不存在的 $FA_RUNTIME_DATA_DIR 清零）
# ---------------------------------------------------------------------------
def test_deployment_docs_use_real_runtime_state_dir_for_card_events():
    runtime_doc = (REPO_ROOT / "docs/deployment/05_runtime.md").read_text(encoding="utf-8")
    assert "$FA_RUNTIME_STATE_DIR/channels/<name>/wecom_card_events.json" in runtime_doc
    assert "FA_RUNTIME_DATA_DIR" not in runtime_doc

    # 运维文档面（docs/deployment）不得再出现这个不存在的变量（审查 MINOR-2：仅此一处，必须清零）
    offenders = [
        str(path.relative_to(REPO_ROOT))
        for path in (REPO_ROOT / "docs/deployment").rglob("*.md")
        if "FA_RUNTIME_DATA_DIR" in path.read_text(encoding="utf-8", errors="ignore")
    ]
    assert offenders == []

    # 与代码真实落盘位置一致：<FA_RUNTIME_STATE_DIR>/channels/<name>/wecom_card_events.json
    source = (REPO_ROOT / "runtime/channels/wecom.py").read_text(encoding="utf-8")
    assert '"wecom_card_events.json"' in source
    assert 'os.path.join(root, "channels")' in (
        REPO_ROOT / "runtime/service.py"
    ).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# MINOR-3：刷新/补发用新 task_id（真机同 bot 不可重复）+ Mock 补唯一校验
# ---------------------------------------------------------------------------
def test_followup_task_id_is_derived_and_distinct():
    assert card_followup_task_id("abc", 1) == "abc#r1"
    assert card_followup_task_id("abc", 2) != card_followup_task_id("abc", 1)


async def test_refresh_derives_new_task_ids_each_time(tmp_path):
    """两次刷新（expired → failed）必须各派生新 task_id，且根卡不翻倍发送。"""
    channel = WeComChannel(_config(approval_ttl_seconds=60), state_dir=tmp_path)
    item = _approval_from(channel, initiator="zhangsan")
    channel.approvals._items[item["id"]]["expires_at"] = "2020-01-01T00:00:00Z"
    channel.approvals.note_card(
        item["id"], tasks={item["id"]: {"userid": "ZhuJun", "chat_id": "ZhuJun",
                                        "sent_at": "x", "state": "pending"}},
    )
    transport = FakeTransport([])
    assert await _run(channel, transport) == 0
    first = transport.messages[-1][1]["template_card"]["task_id"]
    assert first != item["id"]

    channel.approvals.set_card_state(item["id"], "pending")  # 让状态再次变化
    channel.approvals._items[item["id"]]["expires_at"] = "2999-01-01T00:00:00Z"
    channel.approvals._items[item["id"]]["status"] = "approved"
    transport2 = FakeTransport([])
    assert await _run(channel, transport2) == 0
    second = transport2.messages[-1][1]["template_card"]["task_id"]
    assert second not in {item["id"], first}, "每次新消息都必须派生新的 task_id"

    sent_ids = [
        body["template_card"]["task_id"]
        for _chatid, body in transport.messages + transport2.messages
    ]
    assert len(sent_ids) == len(set(sent_ids)), "同 bot 不得重复 task_id"
    state = channel.approvals.get(item["id"])
    assert state is not None
    assert set(sent_ids) <= set(state["card_tasks"])
    for task_id in sent_ids:
        found = channel.approvals.get_by_task_id(task_id)
        assert found is not None and found["id"] == item["id"]


async def test_slow_decision_followup_uses_new_task_id(tmp_path, monkeypatch):
    monkeypatch.setattr(wecom_module, "CARD_ACK_BUDGET_SECONDS", 0.05)
    runtime = FakeToolRuntime(authorized_delay=0.2)
    channel = WeComChannel(_config(), approval_runner=runtime, state_dir=tmp_path)
    item = _approval_from(channel, initiator="ZhuJun")

    transport = BlockingTransport([
        _card_callback(item["id"], event_key="approve", user_id="ZhuJun", msg_id="evt-slow")
    ])
    connection = WeComLongConnection(
        channel, lambda: transport, sleep=lambda _s: asyncio.sleep(0)
    )
    task = asyncio.create_task(connection.run_once())
    try:
        for _ in range(300):
            if any(
                "已同意" in str(body.get("template_card", {}).get("main_title", {}).get("title", ""))
                for _chatid, body in transport.messages
            ):
                break
            await asyncio.sleep(0.01)
        followups = [
            body["template_card"] for _chatid, body in transport.messages
            if "已同意" in str(body.get("template_card", {}).get("main_title", {}).get("title", ""))
        ]
        assert followups, "超预算后必须补发最终状态卡"
        assert followups[-1]["task_id"] != item["id"], "补发不得复用原卡 task_id"
        state = channel.approvals.get(item["id"])
        assert state is not None
        assert followups[-1]["task_id"] in state["card_tasks"]
        found = channel.approvals.get_by_task_id(followups[-1]["task_id"])
        assert found is not None and found["id"] == item["id"]
    finally:
        task.cancel()
        from contextlib import suppress

        with suppress(asyncio.CancelledError):
            await task


async def test_mock_gateway_rejects_duplicate_task_id_and_accepts_derived():
    """Mock 补真机语义：同 bot 复用 task_id → 40058（旧 Mock 不校验，故原实现测不出）。"""
    from runtime.channels.wecom_protocol import RespondError

    with MockWeComServer() as server:
        transport = WeComBotTransport(server.ws_url, bot_id="bot-1", secret="dev")
        await transport.connect()
        try:
            item = {"id": "task-dup", "text": "t", "risk_level": "privileged",
                    "pending_tool_calls": [dict(PENDING_CALL)]}
            body = wecom_module.build_approval_card(item, task_id="task-dup", ttl_seconds=900)
            ack = await transport.send_message(
                "ZhuJun", {"msgtype": "template_card", "template_card": body}
            )
            assert ack.get("errcode") == 0

            # 同 task_id 再发一次（旧实现的刷新/补发行为）→ 真机语义 40058
            with pytest.raises(RespondError) as excinfo:
                await transport.send_message(
                    "ZhuJun", {"msgtype": "template_card", "template_card": dict(body)}
                )
            assert "40058" in str(excinfo.value)
            assert server.state()["rejected"][-1]["reason"] == "duplicate_task_id"

            # 派生新 task_id（修复后的行为）→ 接受，且两个 id 都在台账里
            derived = wecom_module.build_approval_card(
                item, task_id=card_followup_task_id("task-dup", 1), ttl_seconds=900,
                state="expired",
            )
            ack2 = await transport.send_message(
                "ZhuJun", {"msgtype": "template_card", "template_card": derived}
            )
            assert ack2.get("errcode") == 0
            assert set(server.state()["card_task_ids"]) == {"task-dup", "task-dup#r1"}
        finally:
            await transport.close()


# ---------------------------------------------------------------------------
# MINOR-4：_atomic_write 在 rename 后 fsync 父目录
# ---------------------------------------------------------------------------
async def test_atomic_write_fsyncs_parent_directory_after_rename(tmp_path, monkeypatch):
    fsynced: list[tuple[int, bool]] = []
    real_fsync = os.fsync
    real_replace = os.replace

    def spy_fsync(fd: int) -> None:
        is_dir = stat.S_ISDIR(os.fstat(fd).st_mode)
        fsynced.append((fd, is_dir))
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", spy_fsync)
    channel = WeComChannel(_config(), state_dir=tmp_path)
    _approval_from(channel, initiator="zhangsan")

    assert any(is_dir for _fd, is_dir in fsynced), "rename 后必须 fsync 父目录（MINOR-4）"
    # 目录 fsync 发生在 rename 之后（先内容后目录项）
    order: list[str] = []
    monkeypatch.setattr(os, "replace", lambda src, dst: (order.append("replace"), real_replace(src, dst))[1])
    monkeypatch.setattr(
        wecom_module,
        "_fsync_directory",
        lambda directory: order.append(f"fsync:{Path(directory).name}"),
    )
    channel.approvals.set_card_state(next(iter(channel.approvals.snapshot()))["id"], "approved")
    assert order == ["replace", f"fsync:{tmp_path.name}"]
