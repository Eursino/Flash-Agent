"""BUG-R4-002 回归：写审批「拒绝」必须与「批准」对称地投递回执。

缺陷（R4 J2-11，``docs/evidence/test_r4/api/j2_wecom_gateway_transcript.json``）：
``WeComChannel.approve(approved=False)`` 直接 ``return {"status": "rejected"}``，
``ChannelManager.approve()`` 也只对 ``executed``/``failed`` 投递 —— 用户被拒绝后
收不到任何说明（网关侧 replies 只有 ack + 待审批提示，outbound 只有批准的那条）。

本文件按三层取证：
1. 通道层：拒绝返回拒绝说明（含「审批已拒绝」+ 任务摘要 + 审批人），按
   ``max_segment_chars`` 同一规则分段；重放（already_decided）不重复发；
2. 批准路径不回归：仍然是 runner 的执行结果回执；
3. 管理器层：拒绝真的走 ``send()`` 投递到出站（HTTP 网关形态），重复拒绝不重发。
"""

from __future__ import annotations

import asyncio
import socket
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from fastapi import FastAPI, Request

from runtime.channels.manager import ChannelManager
from runtime.channels.wecom import (
    InboundMessage,
    WeComChannel,
    WeComConfig,
    chunk_message,
    rejection_notice,
)
from runtime.config_store import RuntimeStateStore


def _config(**overrides: Any) -> WeComConfig:
    base = dict(
        bot_id="bot-1",
        runtime_id="rt-wecom",
        allowed_users=["ZhuJun"],
        allowed_groups=[],
        require_mention=False,
        ack_message="",
        max_segment_chars=120,
        write_approval_required=True,
        dedupe_ttl_seconds=300,
    )
    base.update(overrides)
    return WeComConfig(**base)


def _msg(text: str = "帮我创建一张工单", *, msg_id: str = "m-1") -> InboundMessage:
    return InboundMessage(msg_id=msg_id, user_id="ZhuJun", chat_type="single", text=text)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _Server:
    """同一事件循环里的真实 HTTP 服务（出站网关形态）。"""

    def __init__(self, app: Any) -> None:
        self.app = app
        self.port = _free_port()
        self._server: uvicorn.Server | None = None
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        config = uvicorn.Config(self.app, host="127.0.0.1", port=self.port,
                                log_level="warning", lifespan="off", access_log=False)
        self._server = uvicorn.Server(config)
        self._task = asyncio.create_task(self._server.serve(), name=f"uvicorn-{self.port}")
        for _ in range(300):
            if self._server.started:
                return
            await asyncio.sleep(0.02)
        raise TimeoutError("uvicorn 启动超时")

    async def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
            self._server.force_exit = True
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=10)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()


def _outbound_sink() -> tuple[FastAPI, list[dict[str, Any]]]:
    """出站接收端：把 POST 的 payload 记下来（模拟企微网关）。"""
    delivered: list[dict[str, Any]] = []
    app = FastAPI()

    @app.post("/out")
    async def _receive(request: Request) -> dict[str, Any]:
        delivered.append(await request.json())
        return {"status": "sent"}

    return app, delivered


def _manager_config(*, outbound_url: str, **settings: Any) -> dict[str, Any]:
    base = {
        "bot_id": "bot-1",
        # v1.1.1 FIX-D9：白名单留空=允许所有人（覆盖 AUD-004 fail-closed），这里仍显式
        # 登记被测用户，保持本用例「非空白名单语义」不变（不依赖安全策略默认值）。
        "allowed_users": ["ZhuJun"],
        "allowed_groups": [],
        "require_mention": False,
        "ack_message": "",
        "max_segment_chars": 120,
        "write_approval_required": True,
        "dedupe_ttl_seconds": 300,
        "outbound_url": outbound_url,
    }
    base.update(settings)
    return {"channels": [{"name": "qa-test-wecom", "channel_type": "wecom",
                          "enabled": True, "settings": base}]}


# ---------------------------------------------------------------------------
# 1. 通道层：拒绝必须有回执（文案 + 分段规则与批准一致）
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_rejection_returns_receipt_with_task_summary(tmp_path: Path) -> None:
    async def runner(session_key: str, text: str) -> str:  # pragma: no cover - 拒绝不执行
        raise AssertionError("拒绝路径不得执行 runner")

    channel = WeComChannel(_config(), runner=runner, state_dir=tmp_path)
    created = await channel.handle(_msg("请删除测试记录 B：R4-J2 审批旅程 B", msg_id="r4-1"))
    assert created.status == "approval_required" and created.approval_id

    decision = await channel.approve(created.approval_id, approved=False, decided_by="qa_tester")
    assert decision["status"] == "rejected"
    assert decision["item"]["status"] == "rejected"

    reply = decision["reply"]
    assert "审批已拒绝" in reply, f"拒绝回执必须明确告知被拒绝：{reply!r}"
    assert "请删除测试记录 B：R4-J2 审批旅程 B" in reply, "拒绝回执必须带任务摘要"
    assert "qa_tester" in reply, "拒绝回执应说明审批人"
    assert created.approval_id in reply, "拒绝回执应能对回审批单号"
    assert decision["segments"] == chunk_message(reply, max_chars=120)


@pytest.mark.asyncio
async def test_rejection_receipt_uses_same_segmentation_rule(tmp_path: Path) -> None:
    """长任务摘要 + 小分段上限 → 拒绝回执同样分段，且不丢内容。"""
    long_text = "请创建一条测试记录：" + "很长的任务描述" * 60

    channel = WeComChannel(_config(max_segment_chars=100), state_dir=tmp_path)
    created = await channel.handle(_msg(long_text, msg_id="r4-long"))
    decision = await channel.approve(created.approval_id, approved=False, decided_by="ops")

    segments = decision["segments"]
    assert len(segments) > 1, f"应按 100 字符分段，实际 {segments}"
    assert all(len(item) <= 100 for item in segments)
    assert "".join(segments) == decision["reply"]
    assert "审批已拒绝" in segments[0]
    assert len(decision["reply"]) < len(long_text), "摘要应截断，避免拒绝回执本身超长"


@pytest.mark.asyncio
async def test_repeated_rejection_does_not_resend(tmp_path: Path) -> None:
    """already_decided 是重放：不再生成回执（避免重复打扰）。"""
    channel = WeComChannel(_config(), state_dir=tmp_path)
    created = await channel.handle(_msg("创建工单 X", msg_id="r4-2"))
    first = await channel.approve(created.approval_id, approved=False, decided_by="admin")
    assert first["status"] == "rejected" and first.get("reply")

    again = await channel.approve(created.approval_id, approved=False, decided_by="admin")
    assert again["status"] == "already_decided"
    assert again.get("replayed") is True
    assert not again.get("reply"), "重放不得再生成拒绝回执"
    assert not again.get("segments"), "重放不得再分段投递"


@pytest.mark.asyncio
async def test_approved_path_receipt_is_unchanged(tmp_path: Path) -> None:
    """批准路径不回归：回执仍是 runner 的执行结果。"""
    async def runner(session_key: str, text: str) -> str:
        return "工单已创建：T-001"

    channel = WeComChannel(_config(), runner=runner, state_dir=tmp_path)
    created = await channel.handle(_msg("帮我创建一张工单", msg_id="r4-3"))
    executed = await channel.approve(created.approval_id, approved=True, decided_by="admin")
    assert executed["status"] == "executed"
    assert executed["reply"] == "工单已创建：T-001"
    assert executed["segments"] == ["工单已创建：T-001"]
    assert "审批已拒绝" not in executed["reply"]


def test_rejection_notice_is_plain_and_bounded() -> None:
    long_item = {"id": "ap-1", "text": "长" * 800, "decided_by": "ops"}
    notice = rejection_notice(long_item)
    assert "审批已拒绝" in notice
    assert "ap-1" in notice
    assert len(notice) < 500, f"拒绝回执不应超长：{len(notice)}"


# ---------------------------------------------------------------------------
# 2. 管理器层：拒绝真的投递到出站（HTTP 网关形态），重复拒绝不重发
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_manager_delivers_rejection_and_is_idempotent(tmp_path: Path) -> None:
    sink_app, delivered = _outbound_sink()
    sink = _Server(sink_app)
    await sink.start()
    try:
        calls: list[str] = []

        async def runner(session_key: str, text: str) -> str:
            calls.append(text)
            return "执行结果：已处理"

        manager = ChannelManager(
            runtime_id="rt-wecom",
            store=RuntimeStateStore(tmp_path / "rt"),
            state_dir=tmp_path / "channels",
            runner=runner,
            environ={},
        )
        await manager.apply_config(
            _manager_config(outbound_url=f"http://127.0.0.1:{sink.port}/out")
        )
        channel = manager.channels["qa-test-wecom"].channel
        rejected_task = await channel.handle(_msg("请删除测试记录 B", msg_id="r4-m1"))
        approved_task = await channel.handle(_msg("请创建工单", msg_id="r4-m2"))
        assert rejected_task.approval_id and approved_task.approval_id
        assert delivered == [], "审批挂起阶段不应有出站"

        rejected = await manager.approve(
            "qa-test-wecom", approval_id=rejected_task.approval_id,
            approved=False, decided_by="qa_tester",
        )
        assert rejected["ok"] is True and rejected["result"]["status"] == "rejected"
        delivery = rejected["result"]["delivery"]
        assert delivery["ok"] is True, f"拒绝回执必须真的投递出去：{delivery}"
        assert delivery["mode"] == "http" and delivery["sent"] >= 1
        assert calls == [], "拒绝路径不得执行业务写"
        assert len(delivered) == delivery["sent"]
        assert "审批已拒绝" in delivered[-1]["text"]
        assert "请删除测试记录 B" in delivered[-1]["text"]

        # 幂等：重复拒绝不再投递
        before = len(delivered)
        again = await manager.approve(
            "qa-test-wecom", approval_id=rejected_task.approval_id,
            approved=False, decided_by="qa_tester",
        )
        assert again["result"]["status"] == "already_decided"
        assert len(delivered) == before, "already_decided 不得重复投递拒绝说明"

        # 批准路径不回归：仍然投递执行结果
        approved = await manager.approve(
            "qa-test-wecom", approval_id=approved_task.approval_id,
            approved=True, decided_by="qa_tester",
        )
        assert approved["result"]["status"] == "executed"
        assert approved["result"]["delivery"]["ok"] is True
        assert "执行结果：已处理" in delivered[-1]["text"]
        assert calls == ["请创建工单"]
    finally:
        await sink.stop()


@pytest.mark.asyncio
async def test_manager_rejection_receipt_covers_all_segments(tmp_path: Path) -> None:
    """段数 > 1 时拒绝回执逐段投递（与批准回执同投递机制）。"""
    sink_app, delivered = _outbound_sink()
    sink = _Server(sink_app)
    await sink.start()
    try:
        manager = ChannelManager(
            runtime_id="rt-wecom",
            store=RuntimeStateStore(tmp_path / "rt"),
            state_dir=tmp_path / "channels",
            runner=None,
            environ={},
        )
        await manager.apply_config(_manager_config(
            outbound_url=f"http://127.0.0.1:{sink.port}/out", max_segment_chars=60,
        ))
        channel = manager.channels["qa-test-wecom"].channel
        created = await channel.handle(_msg("请创建一条很长的测试记录：" + "描述" * 60,
                                            msg_id="r4-m3"))
        result = await manager.approve(
            "qa-test-wecom", approval_id=created.approval_id,
            approved=False, decided_by="ops",
        )
        delivery = result["result"]["delivery"]
        assert delivery["ok"] is True and delivery["segments"] > 1
        assert delivery["sent"] == delivery["segments"] == len(delivered)
        assert [item["segment_index"] for item in delivered] == list(range(len(delivered)))
        assert "审批已拒绝" in delivered[0]["text"]
        assert all(len(item["text"]) <= 60 for item in delivered)
    finally:
        await sink.stop()
