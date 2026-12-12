"""AUD-007：审批的**最终回执必须落进会话历史**（不是只走主动发送）。

审计现象（真机 E4）：写任务批准后，回执确实通过 ``aibot_send_msg`` 发出去了
（delivery ok / sent=1），但**用户会话侧的消息历史**里只有

- ``已收到，正在处理``（即时确认）
- ``该任务涉及写操作，需人工审批（approval_id=…）``

执行结果不在会话里；拒绝路径更是连一行说明都没有，会话与用户实际看到的回执
序列不一致（WC-006「明确最终执行状态」无法核验，下一轮对话的模型上下文也看不到
「上次那个写任务最后怎么了」）。

本文件的效果级断言（都用真实 ``RuntimeStateStore`` + ``GET /v1/sessions/{key}``
这个产品读出口）：

1. 批准并执行成功 → 会话里出现 assistant 执行结果（用户指令 + 结果成对）；
2. Runtime 已经落过盘时**不重复**（批准执行的正常路径不产生重复轮次）；
3. 拒绝 → 会话里出现拒绝说明（含任务摘要）；
4. 执行失败 → 会话里出现如实失败提示（不是假装成功）；
5. 重复审批不追加会话消息（幂等）。
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from runtime.channels.manager import ChannelManager
from runtime.channels.runner_result import ChannelRunResult
from runtime.channels.wecom import InboundMessage
from runtime.config_store import RuntimeStateStore
from runtime.service import create_app as create_runtime_app
from runtime.session_journal import record_approval_outcome

RUNTIME_ID = "rt-aud007"
CHANNEL = "wecom-main"
SESSION_KEY = f"{RUNTIME_ID}|wecom|zhangsan|dm:zhangsan"
TASK_TEXT = "请创建一张测试工单：AUD-007 审批回执入会话"


def channel_config(**settings: Any) -> dict[str, Any]:
    base = {
        "bot_id": "bot-1",
        "allowed_users": ["zhangsan"],
        "allowed_groups": [],
        "require_mention": False,
        "ack_message": "",
        "max_segment_chars": 200,
        "write_approval_required": True,
        "dedupe_ttl_seconds": 300,
        "reconnect_max_seconds": 1.0,
        "heartbeat_seconds": 1.0,
        "secret_env": "",
    }
    base.update(settings)
    return {"channels": [{"name": CHANNEL, "channel_type": "wecom",
                          "enabled": True, "settings": base}]}


def make_manager(tmp_path, *, runner=None) -> ChannelManager:
    return ChannelManager(
        runtime_id=RUNTIME_ID,
        store=RuntimeStateStore(tmp_path / "rt"),
        state_dir=tmp_path / "channels",
        runner=runner,
        environ={},
    )


async def create_pending_approval(manager: ChannelManager, text: str = TASK_TEXT) -> str:
    """按通道真实存储结构造一条待审批项（入站挂起等价物）。"""
    await manager.apply_config(channel_config())
    record = manager.channels[CHANNEL]
    message = InboundMessage(
        msg_id="aud007-1", user_id="zhangsan", chat_type="single",
        chat_id="zhangsan", text=text,
    )
    item = record.channel.approvals.create(
        message=message, session_key=SESSION_KEY, text=text
    )
    return str(item["id"])


def session_messages(manager: ChannelManager) -> list[dict[str, Any]]:
    return manager.store.session_messages(SESSION_KEY)


# ---------------------------------------------------------------------------
# 1. 批准 → 执行结果入会话
# ---------------------------------------------------------------------------
async def test_approved_result_is_journaled_into_session(tmp_path):
    calls: list[str] = []

    async def runner(session_key: str, text: str) -> str:
        calls.append(text)
        return "工单已创建 T-100"

    manager = make_manager(tmp_path, runner=runner)
    try:
        approval_id = await create_pending_approval(manager)
        decided = await manager.approve(
            CHANNEL, approval_id=approval_id, approved=True, decided_by="qa_tester"
        )
        assert decided["ok"] is True
        assert decided["result"]["status"] == "executed"
        assert calls == [TASK_TEXT]

        journal = decided["result"]["session_journal"]
        assert journal["recorded"] is True, journal
        assert journal["session_key"] == SESSION_KEY

        messages = session_messages(manager)
        assert [m["role"] for m in messages] == ["user", "assistant"], messages
        assert messages[0]["content"] == TASK_TEXT
        assert messages[1]["content"] == "工单已创建 T-100"
    finally:
        await manager.aclose()


async def test_approved_result_visible_via_session_api(tmp_path):
    """产品读出口：``GET /v1/sessions/{key}`` 必须能看到执行结果（AUD-007 验收）。"""

    async def runner(session_key: str, text: str) -> str:
        return "工单已创建 T-101"

    manager = make_manager(tmp_path, runner=runner)
    try:
        approval_id = await create_pending_approval(manager)
        await manager.approve(
            CHANNEL, approval_id=approval_id, approved=True, decided_by="qa_tester"
        )
        app = create_runtime_app(store=manager.store, enable_channels=False)
        with TestClient(app) as api:
            response = api.get(f"/v1/sessions/{SESSION_KEY}")
        assert response.status_code == 200, response.text
        messages = response.json()["messages"]
        assert any(
            m["role"] == "assistant" and "工单已创建 T-101" in str(m["content"])
            for m in messages
        ), messages
        assert any(m["role"] == "user" and TASK_TEXT == m["content"] for m in messages)
    finally:
        await manager.aclose()


# ---------------------------------------------------------------------------
# 2. Runtime 已落盘时不重复（批准执行的正常路径）
# ---------------------------------------------------------------------------
async def test_runtime_persisted_turn_is_not_duplicated(tmp_path):
    manager = make_manager(tmp_path)

    async def runner(session_key: str, text: str) -> ChannelRunResult:
        # 模拟 runtime/_v1/execute：成功时自己把 [user, assistant] 落盘
        manager.store.append_session_turn(
            session_key,
            [{"role": "user", "content": text},
             {"role": "assistant", "content": "工单已创建 T-200"}],
        )
        return ChannelRunResult(reply="工单已创建 T-200", succeeded=True)

    manager._runner = runner
    try:
        approval_id = await create_pending_approval(manager)
        decided = await manager.approve(
            CHANNEL, approval_id=approval_id, approved=True, decided_by="qa_tester"
        )
        assert decided["result"]["status"] == "executed"
        assert decided["result"]["session_journal"]["reason"] == "already_recorded"
        messages = session_messages(manager)
        assert [m["content"] for m in messages] == [TASK_TEXT, "工单已创建 T-200"], messages
    finally:
        await manager.aclose()


# ---------------------------------------------------------------------------
# 3. 拒绝 → 拒绝说明入会话
# ---------------------------------------------------------------------------
async def test_rejection_notice_is_journaled_into_session(tmp_path):
    manager = make_manager(tmp_path)
    try:
        approval_id = await create_pending_approval(manager)
        decided = await manager.approve(
            CHANNEL, approval_id=approval_id, approved=False, decided_by="qa_tester"
        )
        assert decided["result"]["status"] == "rejected"
        journal = decided["result"]["session_journal"]
        assert journal["recorded"] is True, journal

        messages = session_messages(manager)
        assert [m["role"] for m in messages] == ["user", "assistant"], messages
        assert messages[0]["content"] == TASK_TEXT
        notice = messages[1]["content"]
        assert "审批已拒绝" in notice
        assert TASK_TEXT in notice
        assert "qa_tester" in notice
    finally:
        await manager.aclose()


# ---------------------------------------------------------------------------
# 4. 执行失败 → 如实失败提示入会话
# ---------------------------------------------------------------------------
async def test_failure_notice_is_journaled_into_session(tmp_path):
    manager = make_manager(tmp_path)

    async def runner(session_key: str, text: str) -> ChannelRunResult:
        return ChannelRunResult(
            reply="", succeeded=False,
            user_message="模型服务暂时不可用，本次执行未完成。",
            state="failed",
        )

    manager._runner = runner
    try:
        approval_id = await create_pending_approval(manager)
        decided = await manager.approve(
            CHANNEL, approval_id=approval_id, approved=True, decided_by="qa_tester"
        )
        assert decided["result"]["status"] == "failed"
        journal = decided["result"]["session_journal"]
        assert journal["recorded"] is True and journal["kind"] == "receipt", journal

        receipts = manager.store.session_receipts(SESSION_KEY)
        assert len(receipts) == 1
        assert receipts[0]["kind"] == "approval_failed"
        assert "本次执行未完成" in receipts[0]["text"]
        assert receipts[0]["approval_id"] == approval_id
        # 失败可重试 → 不得污染模型历史（BUG-R3-001/MINOR-01）
        assert manager.store.session_messages(SESSION_KEY) == []
    finally:
        await manager.aclose()


# ---------------------------------------------------------------------------
# 5. 幂等 & 存储边界
# ---------------------------------------------------------------------------
async def test_repeated_approval_does_not_duplicate_session_messages(tmp_path):
    async def runner(session_key: str, text: str) -> str:
        return "工单已创建 T-300"

    manager = make_manager(tmp_path, runner=runner)
    try:
        approval_id = await create_pending_approval(manager)
        await manager.approve(
            CHANNEL, approval_id=approval_id, approved=True, decided_by="qa_tester"
        )
        before = session_messages(manager)
        again = await manager.approve(
            CHANNEL, approval_id=approval_id, approved=True, decided_by="qa_tester"
        )
        assert again["result"]["status"] == "already_executed"
        assert session_messages(manager) == before, "重复审批不得重复写会话"
    finally:
        await manager.aclose()


def test_journal_skips_without_store_or_reply():
    item = {"id": "a-1", "session_key": SESSION_KEY, "text": TASK_TEXT}
    assert record_approval_outcome(None, item, status="executed", reply="x")["reason"] == (
        "no_session_store"
    )

    class Store:
        def __init__(self) -> None:
            self.written: list[Any] = []

        def get_session(self, session_key: str):  # noqa: ANN001
            return None

        def append_session_turn(self, session_key, messages):  # noqa: ANN001
            self.written.append(messages)
            return {}

    store = Store()
    assert record_approval_outcome(store, item, status="executed", reply="  ")["reason"] == (
        "empty_reply"
    )
    assert record_approval_outcome(store, item, status="approved", reply="x")["reason"] == (
        "status_not_journaled"
    )
    assert store.written == []


@pytest.mark.parametrize("status", ["executed", "rejected"])
def test_journal_records_terminal_status_into_messages(tmp_path, status: str):
    store = RuntimeStateStore(tmp_path / "rt")
    item = {"id": "a-2", "session_key": SESSION_KEY, "text": TASK_TEXT}
    outcome = record_approval_outcome(store, item, status=status, reply=f"回执-{status}")
    assert outcome["recorded"] is True
    messages = store.session_messages(SESSION_KEY)
    assert [m["role"] for m in messages] == ["user", "assistant"]
    assert messages[-1]["content"] == f"回执-{status}"


def test_journal_failure_goes_to_receipts_only(tmp_path):
    store = RuntimeStateStore(tmp_path / "rt")
    item = {"id": "a-3", "session_key": SESSION_KEY, "text": TASK_TEXT}
    outcome = record_approval_outcome(store, item, status="failed", reply="执行失败说明")
    assert outcome["recorded"] is True and outcome["kind"] == "receipt"
    assert store.session_messages(SESSION_KEY) == []
    receipts = store.session_receipts(SESSION_KEY)
    assert [r["text"] for r in receipts] == ["执行失败说明"]
    # ``/new`` 连回执一起清空
    store.reset_session(SESSION_KEY)
    assert store.session_receipts(SESSION_KEY) == []
