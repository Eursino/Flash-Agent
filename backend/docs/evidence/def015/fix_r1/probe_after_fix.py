"""DEF-015 R1 MAJOR-01 修复验证探针：失败路径释放 claim + failed 派生 + 重试成功。

与审查方 ``reviewer_r1/probe_failpaths.py`` 同一套真实装配（真实 Runtime ``create_app`` →
真实 ``_channel_command`` 闭包 → 真实 ``ChannelManager`` → 真实 ``WeComChannel`` →
真实 ``ApprovalStore`` 落盘），但区分「临时故障」：

- 场景 A：runner 第一次抛错、第二次正常 → approve#1 抛出（Runtime NACK 路径）→ 存储应
  ``claimed=false/failed=true``，列表派生 ``status=failed`` → approve#retry 应 ``executed``
  且业务写只成功一次；
- 场景 B：无 runner → approve#1 返回 ``APPROVAL_RUNNER_UNAVAILABLE``（Console 503）且
  ``claimed=false/failed=true`` → 接入 runner 后 approve#retry 应 ``executed``。

输出为纯文本，供修复证据留档（``probe_after_fix_stdout.txt``）。
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path("/opt/data/projects/flash-agent/backend/flash-agent-backend")
sys.path.insert(0, str(ROOT))

from runtime.channels.manager import ChannelRuntime  # noqa: E402
from runtime.channels.wecom import InboundMessage, WeComChannel, WeComConfig  # noqa: E402
from runtime.service import create_app as create_runtime_app  # noqa: E402

tmp = Path(tempfile.mkdtemp(prefix="def015-fix-"))
stub = SimpleNamespace(
    config=SimpleNamespace(capabilities=["flash"]), runtime_id="rt-fix", store=None
)
create_runtime_app(client=stub, state_dir=str(tmp / "rt"), enable_channels=True)
handler, mgr = stub.channel_command_handler, stub.channel_manager

CALLS: dict[str, list[str]] = {"wecom-broken": [], "wecom-norunner": []}


def mk(name, runner):
    settings = {
        "bot_id": f"bot-{name}",
        "allowed_users": ["ZhuJun"],
        "max_segment_chars": 200,
        "write_approval_required": True,
    }
    cfg = WeComConfig.from_settings(settings, runtime_id=mgr.runtime_id)
    ch = WeComChannel(cfg, state_dir=str(tmp / "rt" / f"c-{name}"), runner=runner)
    mgr.channels[name] = ChannelRuntime(
        config=cfg, fingerprint=name, channel=ch, status="connected"
    )
    return ch


class FlakyRunner:
    """第一次抛错（临时故障），之后正常；记录每次调用。"""

    def __init__(self, name: str) -> None:
        self.name = name
        self.attempts = 0

    def __call__(self, session_key: str, text: str) -> str:
        self.attempts += 1
        CALLS[self.name].append(text)
        if self.attempts == 1:
            raise RuntimeError("runner 临时故障")
        return "工单已创建：T-走通"


def report(label: str, name: str, ch, approval_id: str) -> None:
    item = ch.approvals.get(approval_id)
    print(f"  {label} stored:", {k: item[k] for k in ("status", "executed", "claimed", "failed")})
    listed = [i for i in mgr.approvals(name)["items"] if i["id"] == approval_id]
    print(f"  {label} 派生 status:", listed[0]["status"] if listed else "<none>")


async def go() -> int:
    failures: list[str] = []

    # ---------------- 场景 A：runner 抛错后恢复 ----------------
    name_a = "wecom-broken"
    ch_a = mk(name_a, FlakyRunner(name_a))
    r_a = await ch_a.handle(InboundMessage(msg_id="m-a", user_id="ZhuJun", chat_type="single",
                                          text="新建一个测试任务：A"))
    aid_a = r_a.approval_id
    print(name_a, "handle:", r_a.status, aid_a)
    try:
        res = await handler("approve", {"channel": name_a, "approval_id": aid_a,
                                        "approved": True, "decided_by": "admin"})
        print("  approve#1 返回:", json.dumps(res, ensure_ascii=False)[:160])
        failures.append("A: runner 抛错应穿透为 NACK，却返回了结果")
    except Exception as exc:  # noqa: BLE001 - 预期：Runtime NACK 前抛出
        print("  approve#1 raised:", type(exc).__name__, exc)
    report("A#1", name_a, ch_a, aid_a)
    item_a = ch_a.approvals.get(aid_a)
    if item_a["claimed"] is not False:
        failures.append(f"A: 失败后 claim 未释放（claimed={item_a['claimed']}）")
    if item_a["failed"] is not True:
        failures.append("A: 失败后未标记 failed")
    listed = [i for i in mgr.approvals(name_a)["items"] if i["id"] == aid_a]
    if listed and listed[0]["status"] != "failed":
        failures.append(f"A: 列表派生状态应为 failed，实际 {listed[0]['status']}")
    res_retry = await handler("approve", {"channel": name_a, "approval_id": aid_a,
                                         "approved": True, "decided_by": "admin"})
    status_retry = res_retry["result"].get("status")
    print("  approve#retry:", json.dumps(res_retry, ensure_ascii=False)[:200])
    if status_retry != "executed":
        failures.append(f"A: 恢复后重试应 executed，实际 {status_retry}")
    if len(CALLS[name_a]) != 2:
        failures.append(f"A: runner 调用次数应为 2（1 失败 + 1 成功），实际 {len(CALLS[name_a])}")
    item_after = ch_a.approvals.get(aid_a)
    if not (item_after["executed"] is True and item_after["failed"] is False):
        failures.append("A: 执行成功后应 executed=true / failed=false")

    # ---------------- 场景 B：no_runner 后接入 runner ----------------
    name_b = "wecom-norunner"
    ch_b = mk(name_b, None)
    r_b = await ch_b.handle(InboundMessage(msg_id="m-b", user_id="ZhuJun", chat_type="single",
                                          text="新建一个测试任务：B"))
    aid_b = r_b.approval_id
    print(name_b, "handle:", r_b.status, aid_b)
    res_b = await handler("approve", {"channel": name_b, "approval_id": aid_b,
                                      "approved": True, "decided_by": "admin"})
    status_b = res_b["result"].get("status")
    print("  approve#1:", json.dumps(res_b, ensure_ascii=False)[:200])
    if res_b.get("ok") is not False or status_b != "no_runner":
        failures.append(f"B: 无 runner 应返回 ok=false/no_runner，实际 {status_b}")
    if res_b.get("error_code") != "APPROVAL_RUNNER_UNAVAILABLE":
        failures.append(f"B: 错误码应为 APPROVAL_RUNNER_UNAVAILABLE，实际 {res_b.get('error_code')}")
    report("B#1", name_b, ch_b, aid_b)
    item_b = ch_b.approvals.get(aid_b)
    if item_b["claimed"] is not False:
        failures.append(f"B: no_runner 后 claim 未释放（claimed={item_b['claimed']}）")
    if item_b["failed"] is not True:
        failures.append("B: no_runner 后未标记 failed")

    async def ok_runner(session_key: str, text: str) -> str:
        CALLS[name_b].append(text)
        return "工单已创建：T-恢复"

    ch_b.runner = ok_runner
    res_retry_b = await handler("approve", {"channel": name_b, "approval_id": aid_b,
                                            "approved": True, "decided_by": "admin"})
    status_retry_b = res_retry_b["result"].get("status")
    print("  approve#retry:", json.dumps(res_retry_b, ensure_ascii=False)[:200])
    if status_retry_b != "executed":
        failures.append(f"B: 接入 runner 后重试应 executed，实际 {status_retry_b}")
    if len(CALLS[name_b]) != 1:
        failures.append(f"B: 业务写应只执行 1 次，实际 {len(CALLS[name_b])}")

    # 落盘一致（重启后仍是终态，可读）
    from runtime.channels.wecom import ApprovalStore

    reload_a = ApprovalStore(tmp / "rt" / f"c-{name_a}" / "wecom_approvals.json").get(aid_a)
    print("  A 落盘重载:", {k: reload_a[k] for k in ("executed", "claimed", "failed")})
    if reload_a["executed"] is not True:
        failures.append("A: 落盘重载后应 executed=true")

    print()
    if failures:
        print("RESULT: FAIL")
        for line in failures:
            print(" -", line)
        return 1
    print("RESULT: PASS（A: 释放→failed→重试成功仅一次；B: 503 后可重试成功）")
    return 0


raise SystemExit(asyncio.run(go()))
