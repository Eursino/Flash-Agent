"""BUG-R3-001 修复验证探针：Provider 故障时审批必须 failed（不是 executed）且可重试。

复刻 R3 快验 §B6 的真实链路 —— 不是手工搓的假 runner，而是：

真实 Runtime ``create_app``（真实 ``_channel_runner`` → 真实 ``/v1/execute`` →
真实 ``OpenAICompatibleProvider`` → 真实 HTTP ``mock-llm``）+ 真实 ``ChannelManager``
→ 真实 ``WeComChannel`` → 真实 ``ApprovalStore`` 落盘 → 真实 HTTP 出站投递。

步骤与判定（对应缺陷报告的「重现步骤/预期/实际」）：

1. Provider 故障窗口（mock-llm ``error_500`` 注入）→ 批准：
   期望 ``status=failed``、``item.executed=false``、存储 ``claimed=false``、
   ``reply`` = Runtime 的 ``user_message``（故障提示）、出站**真的**收到该提示、
   模型只被调用 1 次（一次尝试、零业务结果）；
   —— 修复前（旧 ``_channel_runner`` 只取 ``final_content``）这里是 ``executed``、
   ``reply=""``、投递 ``MESSAGE_TEXT_REQUIRED``、模型调用后 session 无 assistant；
2. Provider 恢复（``auto``）→ 再次批准：期望 ``executed``、回复非空、模型调用 +1；
3. 再次批准：期望 ``already_executed``，模型调用不再增加（成功执行只有一次）。

输出纯文本，供修复证据留档（``probe_after_fix_stdout.txt``）；任何一条不满足即
``exit 1``。
"""

from __future__ import annotations

import asyncio
import json
import socket
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path("/opt/data/projects/flash-agent/backend/flash-agent-backend")
sys.path.insert(0, str(ROOT))

import uvicorn  # noqa: E402
from fastapi import FastAPI, Request  # noqa: E402

from mocks import mock_llm  # noqa: E402
from runtime.channels.wecom import InboundMessage  # noqa: E402
from runtime.config_store import RuntimeStateStore  # noqa: E402
from runtime.service import create_app as create_runtime_app  # noqa: E402

FAILURES: list[str] = []


def check(name: str, condition: bool, detail: Any = "") -> None:
    mark = "PASS" if condition else "FAIL"
    print(f"[{mark}] {name}" + (f" — {detail}" if detail != "" else ""))
    if not condition:
        FAILURES.append(name)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class Server:
    def __init__(self, app: Any) -> None:
        self.app = app
        self.port = free_port()
        self._server: uvicorn.Server | None = None
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        cfg = uvicorn.Config(self.app, host="127.0.0.1", port=self.port,
                             log_level="warning", lifespan="off", access_log=False)
        self._server = uvicorn.Server(cfg)
        self._task = asyncio.create_task(self._server.serve())
        for _ in range(400):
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


def outbound_sink() -> tuple[FastAPI, list[dict[str, Any]]]:
    app = FastAPI(title="wecom outbound sink")
    received: list[dict[str, Any]] = []

    @app.post("/out")
    async def out(request: Request) -> dict[str, Any]:  # noqa: D401
        received.append(await request.json())
        return {"errcode": 0}

    return app, received


async def main() -> int:
    mock_llm.app.state.requests = []
    mock_llm.app.state.scenario_override = None
    llm = Server(mock_llm.app)
    sink_app, delivered = outbound_sink()
    sink = Server(sink_app)
    await llm.start()
    await sink.start()
    try:
        tmp = Path(tempfile.mkdtemp(prefix="bug-r3-001-"))
        store = RuntimeStateStore(tmp / "runtime")
        body = {
            "provider": {"base_url": f"http://127.0.0.1:{llm.port}/v1",
                         "model": "mock-small", "context_window": 32768},
            "runner": {"engine": "flash", "max_model_calls": 2, "max_tool_rounds": 0},
            "channels": [{
                "name": "qa-test-wecom",
                "channel_type": "wecom",
                "settings": {
                    "bot_id": "bot-local",
                    "write_approval_required": True,
                    "ack_message": "",
                    "require_mention": False,
                    "max_segment_chars": 1200,
                    "outbound_url": f"http://127.0.0.1:{sink.port}/out",
                },
            }],
        }
        store.apply_config(version_id="v-probe", version_no=1, sha256="0" * 64,
                           body=body, change_class="minor")
        app = create_runtime_app(store=store, client=None,
                                 state_dir=str(tmp / "runtime"), enable_channels=True)
        manager = app.state.channel_manager
        await manager.apply_config(store.effective_config())
        channel = manager.channels["qa-test-wecom"].channel

        print("== 装配 ==")
        print(f"provider={body['provider']['base_url']} channel=qa-test-wecom "
              f"outbound={body['channels'][0]['settings']['outbound_url']}")

        created = await channel.handle(InboundMessage(
            msg_id="m-probe-r3-001", user_id="ZhuJun", chat_type="single",
            text="新建一个测试任务：BUG-R3-001",
        ))
        approval_id = created.approval_id
        print(f"\n== 入站写任务 ==\nstatus={created.status} approval_id={approval_id}")
        check("入站写任务挂起为待审批", created.status == "approval_required" and bool(approval_id))

        # --- 1. Provider 故障窗口：批准 ---
        mock_llm.app.state.scenario_override = "error_500"
        failed = await manager.approve("qa-test-wecom", approval_id=approval_id,
                                       approved=True, decided_by="qa_probe")
        print("\n== 步骤1：error_500 注入后批准 ==")
        print(json.dumps(failed, ensure_ascii=False, indent=2, default=str))
        outcome = failed.get("result") or {}
        stored = channel.approvals.get(approval_id) or {}
        check("Runtime 返回 ok=false", failed.get("ok") is False)
        check("错误码 APPROVAL_EXECUTION_FAILED",
              failed.get("error_code") == "APPROVAL_EXECUTION_FAILED", failed.get("error_code"))
        check("审批状态 failed（不是 executed）", outcome.get("status") == "failed",
              outcome.get("status"))
        check("审批项 executed=false", outcome.get("item", {}).get("executed") is False)
        check("存储未记已执行", stored.get("executed") is False, stored.get("executed"))
        check("领取权已释放（claimed=false）", stored.get("claimed") is False)
        check("失败原因落盘（failed=true）", stored.get("failed") is True)
        notice = "模型服务暂时不可用，本次执行未完成。"
        check("reply 为 Runtime user_message（故障提示）", outcome.get("reply") == notice,
              outcome.get("reply"))
        delivery = outcome.get("delivery") or {}
        check("故障提示真的投递出去", delivery.get("ok") is True and delivery.get("sent") == 1,
              json.dumps(delivery, ensure_ascii=False))
        check("出站方收到故障提示", bool(delivered) and notice in delivered[-1].get("text", ""))
        session = store.get_session(created.session_key) or {}
        roles = [m["role"] for m in session.get("messages") or []]
        # BUG-R3-001 MINOR-01（本轮修复）：失败尝试不再落 user 轮 —— 失败既无 assistant
        # 回复也无业务结果，落盘只会在重试时让同一指令进入上下文两次。
        check("session 不伪造 assistant", "assistant" not in roles, roles)
        check("失败尝试不落 user 轮（MINOR-01）", roles == [], roles)
        check("故障期间模型只调用 1 次", len(mock_llm.app.state.requests) == 1,
              len(mock_llm.app.state.requests))

        # --- 2. Provider 恢复：重试 ---
        mock_llm.app.state.scenario_override = None
        retried = await manager.approve("qa-test-wecom", approval_id=approval_id,
                                       approved=True, decided_by="qa_probe")
        print("\n== 步骤2：Provider 恢复后重试批准 ==")
        print(json.dumps(retried, ensure_ascii=False, indent=2, default=str))
        retried_outcome = retried.get("result") or {}
        check("重试执行成功（executed）", retried.get("ok") is True
              and retried_outcome.get("status") == "executed", retried_outcome.get("status"))
        check("重试回复非空", bool(retried_outcome.get("reply")), retried_outcome.get("reply"))
        check("重试投递成功", (retried_outcome.get("delivery") or {}).get("ok") is True)
        stored = channel.approvals.get(approval_id) or {}
        check("存储 executed=true 且失败标记清除",
              stored.get("executed") is True and stored.get("failed") is False)
        check("模型调用次数 1→2（只多一次）", len(mock_llm.app.state.requests) == 2,
              len(mock_llm.app.state.requests))
        # MINOR-01/02：重试请求上下文里同一指令只能出现一次
        retry_messages = (mock_llm.app.state.requests[-1].get("body") or {}).get("messages") or []
        retry_roles = [m.get("role") for m in retry_messages]
        retry_texts = [m.get("content") for m in retry_messages]
        check("重试上下文角色序列只含单份 user", retry_roles == ["user"], retry_roles)
        check("重试指令不重复", retry_texts.count(
            "新建一个测试任务：BUG-R3-001") == 1, retry_texts)
        session = store.get_session(created.session_key) or {}
        session_roles = [m["role"] for m in session.get("messages") or []]
        check("成功后会话为 user→assistant", session_roles == ["user", "assistant"],
              session_roles)

        # --- 3. 幂等重放 ---
        replay = await manager.approve("qa-test-wecom", approval_id=approval_id,
                                      approved=True, decided_by="qa_probe")
        print("\n== 步骤3：再次批准（幂等重放） ==")
        print(json.dumps(replay, ensure_ascii=False, indent=2, default=str))
        check("重放返回 already_executed",
              (replay.get("result") or {}).get("status") == "already_executed")
        check("重放不再调用模型", len(mock_llm.app.state.requests) == 2,
              len(mock_llm.app.state.requests))
    finally:
        mock_llm.app.state.scenario_override = None
        await llm.stop()
        await sink.stop()

    print("\n== 结论 ==")
    if FAILURES:
        print(f"FAIL：{len(FAILURES)} 项不满足 → {FAILURES}")
        return 1
    print("PASS：Provider 故障 → failed（不 executed）+ 故障提示投递 + 可重试且只执行一次")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
