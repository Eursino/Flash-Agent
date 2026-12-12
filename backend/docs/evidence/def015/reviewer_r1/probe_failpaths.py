"""DEF-015 失败路径探针：runner 抛错 / 无 runner 时的审批终态可判定性。"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path("/opt/data/projects/flash-agent/backend/flash-agent-backend")
sys.path.insert(0, str(ROOT))

from runtime.service import create_app as create_runtime_app
from runtime.channels.manager import ChannelRuntime
from runtime.channels.wecom import InboundMessage, WeComChannel, WeComConfig

tmp = Path(tempfile.mkdtemp(prefix="def015-fail-"))
stub = SimpleNamespace(config=SimpleNamespace(capabilities=["flash"]), runtime_id="rt-fail", store=None)
create_runtime_app(client=stub, state_dir=str(tmp / "rt"), enable_channels=True)
handler, mgr = stub.channel_command_handler, stub.channel_manager


def mk(name, runner):
    s = {"bot_id": f"bot-{name}", "allowed_users": ["ZhuJun"], "max_segment_chars": 200,
         "write_approval_required": True}
    cfg = WeComConfig.from_settings(s, runtime_id=mgr.runtime_id)
    ch = WeComChannel(cfg, state_dir=str(tmp / "rt" / f"c-{name}"), runner=runner)
    mgr.channels[name] = ChannelRuntime(config=cfg, fingerprint=name, channel=ch, status="connected")
    return ch


def boom(session_key: str, text: str):
    raise RuntimeError("runner 临时故障")


broken = mk("wecom-broken", boom)
norunner = mk("wecom-norunner", None)


async def go():
    for ch, msg in ((broken, "m-b"), (norunner, "m-n")):
        r = await ch.handle(InboundMessage(msg_id=msg, user_id="ZhuJun", chat_type="single",
                                          text="新建一个测试任务：X"))
        print(ch.config.bot_id, "handle:", r.status, r.approval_id)
        approval_id = r.approval_id
        try:
            res = await handler("approve", {"channel": ch.config.bot_id if False else
                                            ("wecom-broken" if ch is broken else "wecom-norunner"),
                                            "approval_id": approval_id, "approved": True,
                                            "decided_by": "admin"})
            print("  approve#1:", json.dumps(res, ensure_ascii=False)[:200])
        except Exception as exc:  # runner 抛错会穿透 _channel_command
            print("  approve#1 raised:", type(exc).__name__, exc)
        item = ch.approvals.get(approval_id)
        print("  stored after #1:", {k: item[k] for k in ("status", "executed", "claimed")})
        print("  derived payload status#1:", json.dumps(
            [i for i in mgr.approvals("wecom-broken" if ch is broken else "wecom-norunner")["items"]
             if i["id"] == approval_id], ensure_ascii=False)[:260])
        try:
            res2 = await handler("approve", {"channel": ("wecom-broken" if ch is broken else "wecom-norunner"),
                                             "approval_id": approval_id, "approved": True,
                                             "decided_by": "admin"})
            print("  approve#retry:", json.dumps(res2, ensure_ascii=False)[:220])
        except Exception as exc:
            print("  approve#retry raised:", type(exc).__name__, exc)


asyncio.run(go())
