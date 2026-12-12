"""t_a034411f 证伪探针：审查 4 MINOR 在基线（dc08f02）必须全红，修复树必须全绿。

不依赖 pytest、不改被测树：``PYTHONPATH=<tree> python <this>`` 即可。
每条打印 ``PASS/FAIL`` + 关键事实，最后汇总；有 FAIL 时退出码 1。
"""

from __future__ import annotations

import asyncio
import os
import stat
import sys
import traceback
from pathlib import Path
from typing import Any, Callable

ROOT = Path.cwd()

RESULTS: list[tuple[str, bool, str]] = []


def record(name: str, ok: bool, detail: str) -> None:
    RESULTS.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'} {name}: {detail}", flush=True)


class RecordingTransport:
    """最小传输替身：只记账 send_message / respond_update。"""

    def __init__(self) -> None:
        self.messages: list[tuple[str, dict[str, Any]]] = []
        self.connected = True
        self.kicked = False

    async def connect(self) -> None:
        self.connected = True

    async def recv(self):
        raise ConnectionError("no callbacks")

    async def heartbeat(self) -> None:
        return None

    async def respond(self, req_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return {"errcode": 0}

    async def respond_update(self, req_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return {"errcode": 0}

    async def send_message(self, chatid: str, body: dict[str, Any]) -> dict[str, Any]:
        self.messages.append((chatid, body))
        return {"errcode": 0}

    async def close(self) -> None:
        self.connected = False


def make_channel(tmp_path: Path, *, four_eyes: bool):
    from runtime.channels.wecom import WeComChannel, WeComConfig

    base: dict[str, Any] = {
        "bot_id": "bot-1", "runtime_id": "rt-wecom", "name": "wecom-main",
        "allowed_users": ["zhangsan", "ZhuJun"], "require_mention": False,
        "approvers": ["zhangsan=zhangsan", "ZhuJun=alice"], "approval_ttl_seconds": 900,
        "long_connection_url": "ws://127.0.0.1:9/ws",
    }
    if four_eyes:
        if "require_four_eyes" not in WeComConfig.__dataclass_fields__:
            raise AttributeError("WeComConfig 无 require_four_eyes 字段（基线）")
        base["require_four_eyes"] = True
    return WeComChannel(WeComConfig(**base), state_dir=tmp_path)


def seed_approval(channel, *, initiator: str = "zhangsan") -> dict[str, Any]:
    from runtime.channels.wecom import InboundMessage

    call = {
        "call_id": "call-1", "name": "local_exec", "risk_level": "privileged",
        "arguments": {"command": "echo hi"},
    }
    message = InboundMessage(
        msg_id="m-seed", user_id=initiator, chat_type="single", chat_id=initiator,
        text="请创建工单 T-1", msg_type="text",
    )
    return channel.approvals.create(
        message=message, session_key=message.session_key(channel.config.runtime_id),
        text=message.text, pending_tool_calls=[call], approval_reason="risk_level",
    )


def card_action(approval_id: str, user_id: str, msg_id: str = "evt-1"):
    from runtime.channels.wecom_protocol import Callback, parse_card_action

    body = {
        "msgid": msg_id, "chattype": "single", "from": {"userid": user_id},
        "create_time": 1796000000, "msgtype": "event",
        "event": {"eventtype": "template_card_event", "template_card_event": {
            "card_type": "button_interaction", "event_key": "approve",
            "task_id": approval_id}},
    }
    return parse_card_action(Callback(cmd="aibot_event_callback", req_id="cb-1", body=body))


# --- MINOR-1：四眼（自批）----------------------------------------------------
async def check_four_eyes(tmp_path: Path) -> None:
    try:
        channel = make_channel(tmp_path, four_eyes=True)
    except AttributeError as exc:
        record("MINOR-1 self-approval-denied", False, f"SETTING_MISSING: {exc}")
        return
    item = seed_approval(channel, initiator="zhangsan")
    action = card_action(item["id"], "zhangsan")
    outcome = await channel.handle_card_action(action)
    state = channel.approvals.get(item["id"])
    denied = (
        str(outcome.get("status")) == "approval_self_forbidden"
        and "四眼" in str(outcome.get("card", {}).get("main_title", {}).get("title", ""))
        and state is not None and state["status"] == "pending" and not state["executed"]
    )
    record("MINOR-1 self-approval-denied",
           denied, f"status={outcome.get('status')} approval={state['status']} executed={state['executed']}")


# --- MINOR-3：刷新/补发新 task_id + Mock 唯一校验 ------------------------------
async def check_refresh_task_id(tmp_path: Path) -> None:
    from runtime.channels.wecom import WeComLongConnection

    channel = make_channel(tmp_path, four_eyes=False)
    item = seed_approval(channel, initiator="ZhuJun")
    channel.approvals._items[item["id"]]["expires_at"] = "2020-01-01T00:00:00Z"
    channel.approvals.note_card(item["id"], tasks={item["id"]: {
        "userid": "ZhuJun", "chat_id": "ZhuJun", "sent_at": "x", "state": "pending"}})
    transport = RecordingTransport()
    connection = WeComLongConnection(channel, lambda: transport, sleep=lambda _s: asyncio.sleep(0))
    await connection._refresh_approval_cards(transport)
    sent = [body.get("template_card", {}).get("task_id") for _c, body in transport.messages]
    ok = bool(sent) and all(task_id and task_id != item["id"] for task_id in sent) and len(set(sent)) == len(sent)
    record("MINOR-3 refresh-uses-new-task-id", ok,
           f"sent={sent} original={item['id']}")


async def check_followup_task_id(tmp_path: Path) -> None:
    from runtime.channels.wecom import WeComLongConnection

    channel = make_channel(tmp_path, four_eyes=False)
    item = seed_approval(channel, initiator="ZhuJun")
    action = card_action(item["id"], "ZhuJun", msg_id="evt-slow")
    transport = RecordingTransport()
    connection = WeComLongConnection(channel, lambda: transport, sleep=lambda _s: asyncio.sleep(0))
    connection.transport = transport

    async def decision() -> dict[str, Any]:
        return {"state": "approved", "card": channel.render_card_for_task(
            action.task_id, state="approved", actor="ZhuJun")}

    task = asyncio.ensure_future(decision())
    await connection._finish_card_followup(task, action)
    sent = [body.get("template_card", {}).get("task_id") for _c, body in transport.messages]
    ok = bool(sent) and all(task_id and task_id != item["id"] for task_id in sent)
    record("MINOR-3 followup-uses-new-task-id", ok, f"sent={sent} original={item['id']}")


async def check_mock_duplicate() -> None:
    from runtime.channels.transports import WeComBotTransport
    from runtime.channels.wecom_protocol import RespondError
    from tests.test_wecom_runtime_wiring import MockWeComServer

    with MockWeComServer() as server:
        transport = WeComBotTransport(server.ws_url, bot_id="bot-1", secret="dev")
        await transport.connect()
        try:
            body = {"msgtype": "template_card", "template_card": {
                "card_type": "button_interaction", "main_title": {"title": "t"},
                "button_list": [{"text": "同意", "style": 1, "key": "approve"}],
                "task_id": "dup-1"}}
            await transport.send_message("ZhuJun", body)
            try:
                await transport.send_message("ZhuJun", dict(body))
                rejected = False
                detail = "第二次同 task_id 被接受（Mock 未校验）"
            except RespondError as exc:
                rejected = "40058" in str(exc)
                detail = f"second send rejected: {exc}"
        finally:
            await transport.close()
        record("MINOR-3 mock-rejects-duplicate-task-id", rejected, detail)


# --- MINOR-4：目录 fsync ------------------------------------------------------
def check_dir_fsync(tmp_path: Path) -> None:
    from runtime.channels import wecom as wecom_module

    seen: list[bool] = []
    real_fsync = os.fsync

    def spy(fd: int) -> None:
        try:
            seen.append(stat.S_ISDIR(os.fstat(fd).st_mode))
        except OSError:
            seen.append(False)
        real_fsync(fd)

    os.fsync = spy  # type: ignore[assignment]
    try:
        wecom_module._atomic_write(tmp_path / "probe.json", {"ok": 1})
    finally:
        os.fsync = real_fsync  # type: ignore[assignment]
    record("MINOR-4 directory-fsync", any(seen), f"fsync_kinds={seen}")


# --- MINOR-2：部署文档台账路径 ------------------------------------------------
def check_docs() -> None:
    doc = (ROOT / "docs/deployment/05_runtime.md").read_text(encoding="utf-8")
    has_bad = "FA_RUNTIME_DATA_DIR" in doc
    has_good = "$FA_RUNTIME_STATE_DIR/channels/<name>/wecom_card_events.json" in doc
    record("MINOR-2 docs-ledger-path", has_good and not has_bad,
           f"bad_var={has_bad} real_path={has_good}")


async def main() -> int:
    from tempfile import mkdtemp

    checks: list[tuple[str, Callable[[], Any]]] = [
        ("MINOR-1", lambda: check_four_eyes(Path(mkdtemp(prefix="probe-fe-")))),
        ("MINOR-3a", lambda: check_refresh_task_id(Path(mkdtemp(prefix="probe-rf-")))),
        ("MINOR-3b", lambda: check_followup_task_id(Path(mkdtemp(prefix="probe-fu-")))),
        ("MINOR-3c", lambda: check_mock_duplicate()),
        ("MINOR-4", lambda: check_dir_fsync(Path(mkdtemp(prefix="probe-fs-")))),
        ("MINOR-2", lambda: check_docs()),
    ]
    print(f"=== probe tree: {ROOT} ===", flush=True)
    for label, check in checks:
        try:
            value = check()
            if asyncio.iscoroutine(value):
                await value
        except Exception as exc:  # noqa: BLE001 - 探针要如实记录而不是崩掉
            record(label, False, f"EXC {type(exc).__name__}: {exc}")
            traceback.print_exc()
    failed = [name for name, ok, _ in RESULTS if not ok]
    print(f"SUMMARY total={len(RESULTS)} passed={len(RESULTS) - len(failed)} failed={len(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
