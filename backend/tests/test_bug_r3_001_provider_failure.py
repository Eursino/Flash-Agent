"""BUG-R3-001 回归：Provider 故障不得被记成「已执行」，且必须可重试。

根因（R3 快验 §B6 + ``docs/evidence/test_r3/b21_execute_provider_fault.txt``）：
``runtime/service.py::_channel_runner`` 只取 ``str(result.get("final_content") or "")``，
**丢弃 succeeded/user_message/error** → Provider 故障返回空串而不是失败信号 →
``WeComChannel.approve()`` 记 ``executed``（failed 分支只覆盖抛异常/取消）：
响应 ``status=executed``、``reply=""``、投递 ``MESSAGE_TEXT_REQUIRED``、session 无
assistant、再批准 ``already_executed`` —— 业务未完成却无重试入口（违反 WC-006 状态如实）。

本文件按三层取证：
1. 契约层：``ChannelRunResult.from_execute_result`` 保留失败字段（真实 B21 返回体）；
2. 通道层：结构化失败 → 派生状态 ``failed`` + 释放 claim + 故障提示投递；
   重试成功只执行一次；入站普通消息路径同样不得把故障报成 ``replied``；
3. 端到端：真实 Runtime app + 真实 HTTP mock-llm，注入 ``error_500`` → 批准 → ``failed``
   → 切回 ``text`` 重试 → ``executed``（mock-llm 请求计数证明只有一次成功执行）。
"""

from __future__ import annotations

import asyncio
import socket
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from fastapi import FastAPI, Request

from mocks import mock_llm
from runtime.channels.runner_result import (
    DEFAULT_FAILURE_NOTICE,
    ChannelRunResult,
    normalize_runner_result,
)
from runtime.channels.wecom import (
    InboundMessage,
    WeComChannel,
    WeComConfig,
    approval_payload,
)
from runtime.config_store import RuntimeStateStore
from runtime.flash_runner import USER_MESSAGE_PROVIDER
from runtime.service import (
    create_app as create_runtime_app,
    drop_trailing_duplicate_user_instruction,
)

#: R3 证据 ``b21_execute_provider_fault.txt`` 里 Runtime ``/v1/execute`` 的真实返回体
PROVIDER_FAULT_RESULT: dict[str, Any] = {
    "state": "failed",
    "stop_reason": "provider_error",
    "final_content": None,
    "mode": "fast_tool",
    "engine": "flash",
    "succeeded": False,
    "trace": {},
    "budget": {},
    "tools_used": [],
    "tool_results": [],
    "error": "http_status: Provider 返回 500",
    "user_message": USER_MESSAGE_PROVIDER,
    "metadata": {},
}


def _config(**overrides: Any) -> WeComConfig:
    base = dict(
        bot_id="bot-1",
        runtime_id="rt-wecom",
        allowed_users=["ZhuJun"],
        allowed_groups=[],
        require_mention=False,
        ack_message="",
        max_segment_chars=1200,
        write_approval_required=True,
        dedupe_ttl_seconds=300,
    )
    base.update(overrides)
    return WeComConfig(**base)


def _msg(text: str = "你好", *, msg_id: str = "m-1") -> InboundMessage:
    return InboundMessage(msg_id=msg_id, user_id="ZhuJun", chat_type="single", text=text)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _Server:
    """在同一事件循环里起一个 uvicorn 服务（真实 HTTP，供 Provider/出站使用）。"""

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
    """出站 HTTP 黑洞：记录投递的每条 payload（验证故障提示真的发给了用户）。"""
    app = FastAPI(title="wecom outbound sink")
    received: list[dict[str, Any]] = []

    @app.post("/out")
    async def out(request: Request) -> dict[str, Any]:  # noqa: D401
        received.append(await request.json())
        return {"errcode": 0}

    return app, received


def _request_messages(record: dict[str, Any]) -> list[dict[str, Any]]:
    """mock-llm 记录的一次请求体里的 ``messages``（证明上下文里到底注入了什么）。"""
    return list((record.get("body") or {}).get("messages") or [])


# ---------------------------------------------------------------------------
# 1. 契约层：失败字段不得被丢弃
# ---------------------------------------------------------------------------
def test_execute_result_mapping_keeps_failure_fields() -> None:
    run = ChannelRunResult.from_execute_result(PROVIDER_FAULT_RESULT)
    assert run.succeeded is False
    assert run.reply == ""
    assert run.user_message == USER_MESSAGE_PROVIDER
    assert run.stop_reason == "provider_error"
    assert run.state == "failed"
    assert run.notice == USER_MESSAGE_PROVIDER, "失败时对外文案必须是 Runtime 的 user_message"
    assert run.failure_code == "RUNNER_PROVIDER_ERROR"


def test_empty_completion_is_a_failure_not_a_success() -> None:
    """空回复（INCOMPLETE）旧实现回空串被当成功 → 投递 MESSAGE_TEXT_REQUIRED。"""
    run = ChannelRunResult.from_execute_result({
        "state": "incomplete", "stop_reason": "max_iterations", "final_content": "",
        "succeeded": False, "user_message": "", "error": None,
    })
    assert run.succeeded is False
    assert run.notice == DEFAULT_FAILURE_NOTICE, "没有 user_message 时也不得回空串"


def test_legacy_string_runner_is_still_treated_as_success() -> None:
    """兼容既有注入（``Callable[..., str]``）：字符串结果语义不变。"""
    run = normalize_runner_result("工单已创建：T-1")
    assert run.succeeded is True
    assert run.reply == "工单已创建：T-1"


# ---------------------------------------------------------------------------
# 2. 通道层：失败 → failed + 释放 claim + 可重试；入站消息如实
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_runner_provider_failure_marks_failed_and_retry_executes_once(tmp_path: Path) -> None:
    calls: list[str] = []
    fault = {"on": True}

    async def runner(session_key: str, text: str) -> ChannelRunResult:
        calls.append(text)
        if fault["on"]:
            return ChannelRunResult(
                succeeded=False, user_message=USER_MESSAGE_PROVIDER,
                error="ProviderError: http 500", stop_reason="provider_error", state="failed",
            )
        return ChannelRunResult(reply="测试任务已创建：T-300")

    channel = WeComChannel(_config(), runner=runner, state_dir=tmp_path)
    created = await channel.handle(_msg("帮我创建一个测试任务"))
    approval_id = created.approval_id
    assert approval_id

    first = await channel.approve(approval_id, approved=True, decided_by="admin")
    assert first["status"] == "failed", first
    assert first["reply"] == USER_MESSAGE_PROVIDER, "user_message 必须如实回给用户"
    assert first["segments"] == [USER_MESSAGE_PROVIDER]
    assert first["item"]["status"] == "failed" and first["item"]["executed"] is False
    stored = channel.approvals.get(approval_id)
    assert stored is not None
    assert stored["executed"] is False, "执行失败绝不能记成已执行（BUG-R3-001 的核心断言）"
    assert stored["claimed"] is False and stored["claimed_at"] is None, "失败必须释放领取权"
    assert stored["failed"] is True and stored["result"] is None

    # 落盘一致：重新加载仍是 failed 且未占用 claim（进程重启后仍可重试）
    from runtime.channels.wecom import ApprovalStore

    reloaded = ApprovalStore(tmp_path / "wecom_approvals.json").get(approval_id)
    assert reloaded is not None
    assert reloaded["failed"] is True and reloaded["executed"] is False and reloaded["claimed"] is False

    # Provider 恢复 → 再次批准：执行成功且只执行一次
    fault["on"] = False
    retried = await channel.approve(approval_id, approved=True, decided_by="ops")
    assert retried["status"] == "executed", retried
    assert retried["reply"] == "测试任务已创建：T-300"
    assert retried["item"]["status"] == "executed" and retried["item"]["executed"] is True
    assert stored["failed"] is False, "成功执行后清除失败标记"

    replay = await channel.approve(approval_id, approved=True, decided_by="ops")
    assert replay["status"] == "already_executed"
    assert calls == ["帮我创建一个测试任务", "帮我创建一个测试任务"], "成功执行只有一次"
    assert approval_payload(stored)["status"] == "executed"


@pytest.mark.asyncio
async def test_inbound_runner_failure_is_reported_as_failed_not_replied(tmp_path: Path) -> None:
    """入站普通消息路径同样吞过 Provider 故障（回空串仍报 replied）。"""
    async def runner(session_key: str, text: str) -> dict[str, Any]:
        return PROVIDER_FAULT_RESULT

    channel = WeComChannel(_config(write_approval_required=False), runner=runner,
                           state_dir=tmp_path)
    result = await channel.handle(_msg("你好"))
    assert result.status == "failed", "Provider 故障不得报成 replied"
    assert result.reply == USER_MESSAGE_PROVIDER
    assert result.segments == [USER_MESSAGE_PROVIDER], "用户必须收到故障提示，而不是空回复"
    assert result.reason == "RUNNER_PROVIDER_ERROR"


@pytest.mark.asyncio
async def test_inbound_success_is_still_replied(tmp_path: Path) -> None:
    async def runner(session_key: str, text: str) -> ChannelRunResult:
        return ChannelRunResult(reply="你好，我是助手")

    channel = WeComChannel(_config(write_approval_required=False), runner=runner,
                           state_dir=tmp_path)
    result = await channel.handle(_msg("你好"))
    assert result.status == "replied"
    assert result.reply == "你好，我是助手"


# ---------------------------------------------------------------------------
# 3. 端到端：真实 Runtime + 真实 HTTP mock-llm（error_500 注入）
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_end_to_end_provider_500_approval_failed_then_retry(tmp_path: Path) -> None:
    mock_llm.app.state.requests = []
    mock_llm.app.state.scenario_override = None
    llm = _Server(mock_llm.app)
    sink_app, delivered = _outbound_sink()
    sink = _Server(sink_app)
    await llm.start()
    await sink.start()
    try:
        store = RuntimeStateStore(tmp_path / "runtime")
        body = {
            "provider": {
                "base_url": f"http://127.0.0.1:{llm.port}/v1",
                "model": "mock-small",
                "context_window": 32768,
            },
            "runner": {"engine": "flash", "max_model_calls": 2, "max_tool_rounds": 0},
            # 本用例验证的是「无工具场景」关键词兜底审批（t_a7e0a397 之后内置
            # local_exec 默认存在，会进入工具目录使兜底分支不再触发；这里显式禁用，
            # 还原「一个工具都没有」的场景，与用例原始意图一致）。
            "tools": {"local_exec": False},
            "channels": [{
                "name": "qa-test-wecom",
                "channel_type": "wecom",
                "settings": {
                    "bot_id": "bot-local",
                    "allowed_users": ["ZhuJun"],
                    "write_approval_required": True,
                    "ack_message": "",
                    "require_mention": False,
                    "max_segment_chars": 1200,
                    "outbound_url": f"http://127.0.0.1:{sink.port}/out",
                },
            }],
        }
        store.apply_config(version_id="v-bug-r3-1", version_no=1, sha256="0" * 64,
                           body=body, change_class="minor")
        app = create_runtime_app(store=store, client=None,
                                 state_dir=str(tmp_path / "runtime"), enable_channels=True)
        manager = app.state.channel_manager
        assert manager is not None
        await manager.apply_config(store.effective_config())
        channel = manager.channels["qa-test-wecom"].channel
        created = await channel.handle(InboundMessage(
            msg_id="m-bug-r3-1", user_id="ZhuJun", chat_type="single",
            text="新建一个测试任务：BUG-R3-001",
        ))
        assert created.status == "approval_required"
        approval_id = created.approval_id
        assert approval_id

        # --- Provider 故障窗口：批准必须 failed（不是 executed） ---
        mock_llm.app.state.scenario_override = "error_500"
        failed = await manager.approve("qa-test-wecom", approval_id=approval_id,
                                       approved=True, decided_by="qa_tester")
        assert failed["ok"] is False, failed
        assert failed["error_code"] == "APPROVAL_EXECUTION_FAILED", failed
        outcome = failed["result"]
        assert outcome["status"] == "failed", outcome
        assert outcome["item"]["status"] == "failed"
        assert outcome["item"]["executed"] is False
        assert outcome["reply"] == USER_MESSAGE_PROVIDER, "故障提示文案必须如实透传"
        delivery = outcome["delivery"]
        assert delivery["ok"] is True, f"故障提示必须真的投递出去：{delivery}"
        assert delivery["mode"] == "http" and delivery["sent"] == 1
        assert USER_MESSAGE_PROVIDER in delivered[-1]["text"]
        assert len(mock_llm.app.state.requests) == 1, "故障期间只尝试了一次模型调用"
        stored = channel.approvals.get(approval_id)
        assert stored is not None
        assert stored["executed"] is False and stored["claimed"] is False
        assert stored["failed"] is True
        # MINOR-01：失败尝试**不落 user 轮** —— 失败即无 assistant 回复/无业务结果，
        # 落盘只会造出「没人回答的 user 轮」，重试时被 history + messages[-1:] 再注入一次。
        session = store.get_session(created.session_key) or {}
        assert session.get("messages") or [] == [], \
            f"失败尝试不得在会话里留下 user 轮：{session}"
        assert store.session_messages(created.session_key) == []
        # 人类指令 t_e8b3677c：通道现在固定注入一份 system_prompt（Profile 拼装 + 模型自述行），
        # 因此断言只看**对话消息**，同时要求 system 只有一份（不重复注入）。
        first_roles = [m["role"] for m in _request_messages(mock_llm.app.state.requests[0])]
        assert first_roles.count("system") == 1, f"system_prompt 必须注入且只有一份：{first_roles}"
        assert [role for role in first_roles if role != "system"] == ["user"], \
            "单次尝试只带单份指令"

        # --- Provider 恢复：再次批准 → executed（只执行一次） ---
        mock_llm.app.state.scenario_override = None
        retried = await manager.approve("qa-test-wecom", approval_id=approval_id,
                                        approved=True, decided_by="qa_tester")
        assert retried["ok"] is True, retried
        assert retried["result"]["status"] == "executed"
        assert retried["result"]["item"]["executed"] is True
        assert retried["result"]["reply"], "成功回复不得为空"
        assert retried["result"]["delivery"]["ok"] is True
        assert len(mock_llm.app.state.requests) == 2, "重试路径只多了一次成功调用"
        assert stored["executed"] is True and stored["failed"] is False

        # MINOR-01/02：重试请求的上下文必须只有**单份指令**（实测旧实现 roles=[user,user]）
        retry_messages = _request_messages(mock_llm.app.state.requests[-1])
        retry_roles = [m["role"] for m in retry_messages]
        assert retry_roles.count("system") == 1, f"重试也要带且只带一份 system_prompt：{retry_roles}"
        assert [role for role in retry_roles if role != "system"] == ["user"], \
            f"重试上下文不得重复注入同一 user 指令：{retry_messages}"
        assert [m["content"] for m in retry_messages if m["role"] != "system"] == [
            "新建一个测试任务：BUG-R3-001"
        ]
        session = store.get_session(created.session_key) or {}
        assert [m["role"] for m in session.get("messages") or []] == ["user", "assistant"]
        assert [m["content"] for m in session["messages"]].count("新建一个测试任务：BUG-R3-001") == 1

        replay = await manager.approve("qa-test-wecom", approval_id=approval_id,
                                       approved=True, decided_by="qa_tester")
        assert replay["result"]["status"] == "already_executed"
        assert len(mock_llm.app.state.requests) == 2, "幂等重放不得再次执行"
    finally:
        mock_llm.app.state.scenario_override = None
        await llm.stop()
        await sink.stop()


# ---------------------------------------------------------------------------
# 4. 重试上下文（MINOR-01 / MINOR-02）：同一指令只能出现一次
# ---------------------------------------------------------------------------
def test_retry_context_helper_keeps_normal_dialogue_intact() -> None:
    """读取侧兜底只吃「末尾连续同文 user 轮」，正常多轮对话不得被合并。"""
    instruction = {"role": "user", "content": "再跑一次"}
    # 存量脏数据：失败尝试残留在末尾（可能不止一轮）
    assert drop_trailing_duplicate_user_instruction(
        [{"role": "user", "content": "再跑一次"}, {"role": "user", "content": "再跑一次"}],
        instruction,
    ) == []
    # 正常对话：user → assistant → user（同文追问）必须保留历史
    assert drop_trailing_duplicate_user_instruction(
        [{"role": "user", "content": "再跑一次"},
         {"role": "assistant", "content": "已完成"}],
        instruction,
    ) == [{"role": "user", "content": "再跑一次"}, {"role": "assistant", "content": "已完成"}]
    # 不同文本的末尾 user 轮不动
    assert drop_trailing_duplicate_user_instruction(
        [{"role": "user", "content": "别的事"}], instruction,
    ) == [{"role": "user", "content": "别的事"}]
    # 非 user 入站（system/assistant）不参与去重
    assert drop_trailing_duplicate_user_instruction(
        [{"role": "user", "content": "hi"}], {"role": "system", "content": "hi"},
    ) == [{"role": "user", "content": "hi"}]


@pytest.mark.asyncio
async def test_legacy_duplicate_user_turn_is_merged_on_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """存量会话（修复前落盘）里的重复 user 轮必须被合并，真实请求只带单份指令。

    这条覆盖「读取侧兜底」：即便会话文件里已经存在同一指令的残留 user 轮，
    ``/v1/execute`` 发给模型的 ``messages`` 也只能有一份，否则模型可能在同一轮里
    重复调用写工具（``EffectLedger`` 的 ``name:call.id`` 不跨调用去重）。
    """
    import httpx

    instruction = "新建一个测试任务：LEGACY-DUP"
    monkeypatch.setenv("FA_RUNTIME_INTERNAL_TOKEN", "test-internal-token")
    mock_llm.app.state.requests = []
    mock_llm.app.state.scenario_override = None
    llm = _Server(mock_llm.app)
    await llm.start()
    try:
        store = RuntimeStateStore(tmp_path / "runtime")
        store.apply_config(
            version_id="v-legacy-dup", version_no=1, sha256="0" * 64,
            body={
                "schema_version": "1.0",
                "provider": {
                    "base_url": f"http://127.0.0.1:{llm.port}/v1",
                    "model": "mock-small",
                    "context_window": 32768,
                },
                "runner": {"engine": "flash", "mode": "fast_tool",
                           "max_model_calls": 1, "max_tool_rounds": 0},
            },
            change_class="minor",
        )
        session_key = "channel|ZhuJun|single|legacy-dup"
        # 模拟修复前的落盘：失败尝试把 user 轮写进了会话（两轮同文）
        store.append_session_turn(session_key, [
            {"role": "user", "content": instruction},
            {"role": "user", "content": instruction},
        ])
        app = create_runtime_app(store=store, client=None,
                                 state_dir=str(tmp_path / "runtime"), enable_channels=False)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://runtime") as client:
            response = await client.post(
                "/v1/execute",
                json={"messages": [{"role": "user", "content": instruction}],
                      "session_key": session_key, "mode": "fast_tool"},
                headers={"x-runtime-token": "test-internal-token"},
            )
        assert response.status_code == 200, response.text
        assert response.json()["succeeded"] is True, response.text
        assert len(mock_llm.app.state.requests) == 1
        messages = _request_messages(mock_llm.app.state.requests[0])
        assert [m["role"] for m in messages] == ["user"], \
            f"存量重复 user 轮必须被合并：{messages}"
        assert [m["content"] for m in messages] == [instruction]
    finally:
        mock_llm.app.state.scenario_override = None
        await llm.stop()
