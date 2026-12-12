"""BUG-R4-002 复现/修复探针：写审批「拒绝」是否向用户投递回执（真实 Runtime 链路）。

链路（与 R4 J2 一致，全部真实进程内协议，无外部依赖）：
    企微网关 Mock（真实 WebSocket）→ Runtime 长连接 → 写审批挂起
    → ``ChannelManager.approve(approved=False)`` → Runtime 主动发送（``aibot_send_msg``）
    → 网关 outbound 记录

跑法（在 backend/flash-agent-backend 下）：
    .venv/bin/python docs/evidence/bug_r4_002/probe_reject_receipt.py

输出：同目录 ``probe_after_fix.json``（replies / outbound / 审批结果 / 幂等复检）。
"""

from __future__ import annotations

import asyncio
import json
import re
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import uvicorn

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mocks import mock_llm  # noqa: E402
from mocks.mock_wecom import app as mock_wecom_app  # noqa: E402
from mocks.mock_wecom import reset_state as reset_wecom_state  # noqa: E402
from runtime.config_store import RuntimeStateStore  # noqa: E402
from runtime.service import create_app as create_runtime_app  # noqa: E402

EVIDENCE_DIR = Path(__file__).resolve().parent
#: 临时状态放 scratch（探针结束即清理，不污染证据目录）
STATE_DIR = Path(tempfile.mkdtemp(prefix="r4b2_probe_"))


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class ThreadServer:
    """线程内 uvicorn（真实 HTTP/WS 服务）。"""

    def __init__(self, app: Any, *, label: str) -> None:
        self.app = app
        self.label = label
        self.port = _free_port()
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None

    def __enter__(self) -> "ThreadServer":
        config = uvicorn.Config(self.app, host="127.0.0.1", port=self.port,
                                log_level="error", lifespan="off", access_log=False)
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"http://127.0.0.1:{self.port}/health", timeout=0.5).status_code == 200:
                    return self
            except Exception:  # noqa: BLE001
                time.sleep(0.05)
        raise RuntimeError(f"{self.label} 启动超时")

    def __exit__(self, *exc: Any) -> None:
        if self._server is not None:
            self._server.should_exit = True
            self._server.force_exit = True
        if self._thread is not None:
            self._thread.join(timeout=10)


async def wait_for(predicate, *, timeout: float = 20.0, label: str = "") -> Any:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        value = predicate()
        if asyncio.iscoroutine(value):
            value = await value
        last = value
        if value:
            return value
        await asyncio.sleep(0.05)
    raise AssertionError(f"等待超时：{label}（最后值={last!r}）")


def _gateway_state(server: ThreadServer) -> dict[str, Any]:
    return httpx.get(f"http://127.0.0.1:{server.port}/__mock/state", timeout=5).json()


def _push(server: ThreadServer, **payload: Any) -> dict[str, Any]:
    return httpx.post(f"http://127.0.0.1:{server.port}/__mock/push", json=payload, timeout=5).json()


def _replies_for(server: ThreadServer, msgid: str) -> list[dict[str, Any]]:
    return [item for item in _gateway_state(server)["replies"] if item.get("msgid") == msgid]


async def main() -> int:
    mock_llm.reset()
    reset_wecom_state()
    try:
        return await _run()
    finally:
        import shutil
        shutil.rmtree(STATE_DIR, ignore_errors=True)


async def _run() -> int:
    with ThreadServer(mock_llm.app, label="mock-llm") as llm, \
            ThreadServer(mock_wecom_app, label="mock-wecom") as gw:
        store = RuntimeStateStore(STATE_DIR / "runtime")
        body = {
            "provider": {
                "base_url": f"http://127.0.0.1:{llm.port}/v1",
                "model": "mock-small",
                "context_window": 32768,
            },
            "runner": {"engine": "flash", "max_model_calls": 2, "max_tool_rounds": 0},
            "channels": [{
                "name": "qa-test-wecom",
                "channel_type": "wecom",
                "enabled": True,
                "settings": {
                    "bot_id": "bot-r4-bug-002",
                    "secret_env": "",
                    "secret_ref_name": "",
                    "allowed_users": ["qa-r4-user"],
                    "allowed_groups": [],
                    "require_mention": False,
                    "ack_message": "已收到，正在处理",
                    "max_segment_chars": 1200,
                    "write_approval_required": True,
                    "reconnect_max_seconds": 1.0,
                    "heartbeat_seconds": 1.0,
                    "long_connection_url": f"ws://127.0.0.1:{gw.port}/ws",
                },
            }],
        }
        store.apply_config(version_id="v-bug-r4-002", version_no=1, sha256="0" * 64,
                           body=body, change_class="minor")
        app = create_runtime_app(store=store, client=None,
                                 state_dir=str(STATE_DIR / "runtime"), enable_channels=True)
        manager = app.state.channel_manager
        assert manager is not None
        await manager.apply_config(store.effective_config())
        await wait_for(lambda: manager.state("qa-test-wecom")["connected"], label="长连接")

        evidence: dict[str, Any] = {"scenario": "BUG-R4-002 拒绝回执", "steps": {}}

        # --- 场景 1：拒绝（R4 J2-10/J2-11） ---
        _push(gw, text="请删除测试记录 B：R4-J2 审批旅程 B", user_id="qa-r4-user",
              msg_id="r4-b2-reject")
        replies = await wait_for(lambda: _replies_for(gw, "r4-b2-reject"), label="挂起回包")
        approval_id = re.search(r"approval_id=([0-9a-f-]{36})", replies[-1]["text"]).group(1)
        outbound_before = list(_gateway_state(gw)["outbound"])
        rejected = await manager.approve("qa-test-wecom", approval_id=approval_id,
                                         approved=False, decided_by="qa_tester")
        outbound_after = list(_gateway_state(gw)["outbound"])
        evidence["steps"]["reject"] = {
            "approval_id": approval_id,
            "inbound_replies": [item["text"] for item in replies],
            "approve_result": {
                "status": rejected["result"]["status"],
                "reply": rejected["result"].get("reply"),
                "segments": rejected["result"].get("segments"),
                "delivery": rejected["result"].get("delivery"),
            },
            "outbound_before_count": len(outbound_before),
            "outbound_after_count": len(outbound_after),
            "outbound_texts": [
                item.get("body", {}).get("markdown", {}).get("content")
                or item.get("text") for item in outbound_after
            ],
            "approval_item_status": rejected["result"]["item"]["status"],
        }
        assert rejected["result"]["status"] == "rejected"
        delivery = rejected["result"].get("delivery")
        assert delivery and delivery.get("ok") is True, (
            f"BUG-R4-002：拒绝后没有任何投递（delivery={delivery!r}，"
            f"outbound {len(outbound_before)}→{len(outbound_after)}）"
        )
        assert outbound_after, "拒绝后必须有主动发送（旧实现为空 → BUG-R4-002）"
        assert "审批已拒绝" in evidence["steps"]["reject"]["outbound_texts"][-1]

        # --- 场景 2：幂等（重复拒绝不再投递） ---
        before = len(_gateway_state(gw)["outbound"])
        again = await manager.approve("qa-test-wecom", approval_id=approval_id,
                                      approved=False, decided_by="qa_tester")
        evidence["steps"]["reject_replay"] = {
            "status": again["result"]["status"],
            "outbound_before": before,
            "outbound_after": len(_gateway_state(gw)["outbound"]),
        }
        assert again["result"]["status"] == "already_decided"
        assert len(_gateway_state(gw)["outbound"]) == before

        # --- 场景 3：批准路径不回归（执行结果仍投递） ---
        _push(gw, text="请创建一条测试记录：R4-J2 审批旅程 A", user_id="qa-r4-user",
              msg_id="r4-b2-approve")
        replies = await wait_for(lambda: _replies_for(gw, "r4-b2-approve"), label="挂起回包2")
        approval_id = re.search(r"approval_id=([0-9a-f-]{36})", replies[-1]["text"]).group(1)
        approved = await manager.approve("qa-test-wecom", approval_id=approval_id,
                                         approved=True, decided_by="qa_tester")
        texts = [item.get("body", {}).get("markdown", {}).get("content")
                 for item in _gateway_state(gw)["outbound"]]
        evidence["steps"]["approve"] = {
            "approval_id": approval_id,
            "status": approved["result"]["status"],
            "reply": approved["result"].get("reply"),
            "delivery": approved["result"].get("delivery"),
            "outbound_texts": texts[-len(approved["result"].get("segments") or [""]):],
        }
        assert approved["result"]["status"] == "executed"
        assert approved["result"]["delivery"]["ok"] is True

        evidence["gateway"] = {
            "replies_total": len(_gateway_state(gw)["replies"]),
            "outbound_total": len(_gateway_state(gw)["outbound"]),
            "rejected_frames": _gateway_state(gw)["rejected"],
        }
        evidence["verdict"] = "PASS：拒绝有回执、幂等、批准路径不回归"

    (EVIDENCE_DIR / "probe_after_fix.json").write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(evidence, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
