"""DEF-015 R1 MAJOR-01 修复复审探针（backend_reviewer / t_5c317f8c，独立自建）。

不采信修复方自报：本人从零编写，走真实代码路径
  runtime.service._channel_command（真实闭包） → ChannelManager → WeComChannel
  → ApprovalStore（真实落盘 wecom_approvals.json）

覆盖：
  A runner 抛错后的 claim 释放 / failed 派生 / 落盘重载 / 重试只执行一次 / 重放幂等
  B no_runner 可重试（503 语义）→ 接入 runner 后执行成功
  C 连续失败仍可重试（不永久卡死）
  D 并发批准（正常路径）只执行一次
  E 失败后并发重试只执行一次（不引入双重执行）
  F failed 项再次「拒绝」的行为（如实性）
  G fail-closed 未弱化（写任务先审批、不预执行）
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

from runtime.service import create_app as create_runtime_app
from runtime.channels.manager import ChannelRuntime
from runtime.channels.wecom import (
    ApprovalStore, InboundMessage, WeComChannel, WeComConfig, approval_payload,
)

CHECKS: list[dict] = []


def check(name: str, ok: bool, detail) -> None:
    CHECKS.append({"check": name, "ok": bool(ok), "detail": detail})
    print(("PASS " if ok else "FAIL ") + name + " :: " + json.dumps(detail, ensure_ascii=False)[:400])


tmp = Path(tempfile.mkdtemp(prefix="def015-r2-"))
stub = SimpleNamespace(config=SimpleNamespace(capabilities=["flash"]), runtime_id="rt-r2", store=None)
create_runtime_app(client=stub, state_dir=str(tmp / "rt"), enable_channels=True)
handler, mgr = stub.channel_command_handler, stub.channel_manager
check("runtime._channel_command 已装配", callable(handler) and mgr is not None, {})


def mk(name: str, runner):
    settings = {
        "bot_id": f"bot-{name}", "allowed_users": ["ZhuJun"], "max_segment_chars": 200,
        "write_approval_required": True,
    }
    cfg = WeComConfig.from_settings(settings, runtime_id=mgr.runtime_id)
    ch = WeComChannel(cfg, state_dir=str(tmp / "rt" / f"c-{name}"), runner=runner)
    mgr.channels[name] = ChannelRuntime(config=cfg, fingerprint=name, channel=ch, status="connected")
    return ch


def inbound(msg_id: str, text: str = "新建一个测试任务：X") -> InboundMessage:
    return InboundMessage(msg_id=msg_id, user_id="ZhuJun", chat_type="single", text=text)


async def approve(name: str, approval_id: str, approved: bool = True):
    return await handler("approve", {"channel": name, "approval_id": approval_id,
                                     "approved": approved, "decided_by": "admin"})


def store_view(ch, approval_id: str) -> dict:
    item = ch.approvals.get(approval_id) or {}
    return {k: item.get(k) for k in ("status", "executed", "claimed", "failed")}


def reloaded(ch, approval_id: str) -> dict:
    """从磁盘重新加载 ApprovalStore（模拟 Runtime 重启后的真实状态）。"""
    fresh = ApprovalStore(ch.approvals.path)
    item = fresh.get(approval_id) or {}
    return {k: item.get(k) for k in ("status", "executed", "claimed", "failed")}


def listed_status(name: str, approval_id: str) -> str:
    for item in mgr.approvals(name).get("items", []):
        if item["id"] == approval_id:
            return item["status"]
    return "<missing>"


def main() -> int:
    writes: list[str] = []

    async def go() -> None:
        # ---------------- A) runner 抛错 → 释放 claim / failed / 重试 ----------------
        def boom(session_key: str, text: str):
            raise RuntimeError("runner 临时故障")

        ch_a = mk("r2-boom", boom)
        h = await ch_a.handle(inbound("m-a1"))
        aid = h.approval_id
        raised = None
        try:
            await approve("r2-boom", aid)
        except Exception as exc:  # runner 异常按协议冒泡（Runtime NACK）
            raised = f"{type(exc).__name__}: {exc}"
        check("A1 runner 异常如实冒泡（保留 NACK→502 语义）",
              raised is not None and "RuntimeError" in raised, {"raised": raised})
        view = store_view(ch_a, aid)
        check("A2 失败后 claim 已释放（claimed=False）", view["claimed"] is False, view)
        check("A3 失败后标记 failed=True 且未执行", view["failed"] is True and view["executed"] is False, view)
        check("A4 派生状态如实 failed（不再报 approved/in_progress）",
              listed_status("r2-boom", aid) == "failed"
              and approval_payload(ch_a.approvals.get(aid))["status"] == "failed",
              {"listed": listed_status("r2-boom", aid)})
        check("A5 落盘持久化（重载后 claimed=False/failed=True）",
              reloaded(ch_a, aid) == {"status": "approved", "executed": False,
                                      "claimed": False, "failed": True},
              reloaded(ch_a, aid))
        check("A6 对外 payload 不泄漏 failed_error",
              "failed_error" not in approval_payload(ch_a.approvals.get(aid)), {})

        # runner 恢复后重试
        def ok_runner(session_key: str, text: str):
            writes.append(text)
            return "已创建任务"

        ch_a.runner = ok_runner
        r = await approve("r2-boom", aid)
        check("A7 重试不再 in_progress，直接 executed",
              r.get("ok") is True and (r.get("result") or {}).get("status") == "executed", r)
        check("A8 业务写仅执行一次", len(writes) == 1, {"writes": len(writes)})
        view2 = store_view(ch_a, aid)
        check("A9 成功后 failed 清除、executed 落盘",
              view2 == {"status": "approved", "executed": True, "claimed": True, "failed": False}
              and reloaded(ch_a, aid)["executed"] is True, view2)
        check("A10 成功后派生状态 executed，列表可见",
              listed_status("r2-boom", aid) == "executed", {"listed": listed_status("r2-boom", aid)})
        r2 = await approve("r2-boom", aid)
        check("A11 重放仍 already_executed 且不重复执行",
              (r2.get("result") or {}).get("status") == "already_executed" and len(writes) == 1,
              {"status": (r2.get("result") or {}).get("status"), "writes": len(writes)})

        # ---------------- B) no_runner → 可重试 ----------------
        ch_b = mk("r2-norunner", None)
        hb = await ch_b.handle(inbound("m-b1"))
        bid = hb.approval_id
        rb = await approve("r2-norunner", bid)
        item_b = (rb.get("result") or {}).get("item") or {}
        check("B1 no_runner 返回可重试错误码（APPROVAL_RUNNER_UNAVAILABLE）",
              rb.get("ok") is False and rb.get("error_code") == "APPROVAL_RUNNER_UNAVAILABLE", rb)
        check("B2 no_runner 后 claim 已释放且状态 failed",
              store_view(ch_b, bid)["claimed"] is False and store_view(ch_b, bid)["failed"] is True
              and item_b.get("status") == "failed", {"store": store_view(ch_b, bid), "item_status": item_b.get("status")})
        check("B3 no_runner 落盘可恢复（重载 claimed=False）", reloaded(ch_b, bid)["claimed"] is False,
              reloaded(ch_b, bid))
        ch_b.runner = ok_runner
        rb2 = await approve("r2-norunner", bid)
        check("B4 接入 runner 后重试成功 executed（不再永久 409）",
              (rb2.get("result") or {}).get("status") == "executed" and len(writes) == 2, rb2)

        # ---------------- C) 连续失败仍可重试（不永久卡死） ----------------
        ch_c = mk("r2-repeat", boom)
        hc = await ch_c.handle(inbound("m-c1"))
        cid = hc.approval_id
        outcomes = []
        for _ in range(3):
            try:
                await approve("r2-repeat", cid)
            except Exception:
                pass
            outcomes.append(store_view(ch_c, cid)["claimed"])
        check("C1 连续三次 runner 失败，claim 每次都释放", outcomes == [False, False, False],
              {"claimed_after_each": outcomes})
        ch_c.runner = ok_runner
        rc = await approve("r2-repeat", cid)
        check("C2 连续失败后仍能成功执行一次",
              (rc.get("result") or {}).get("status") == "executed" and len(writes) == 3, rc)

        # ---------------- D) 并发批准（正常路径）只执行一次 ----------------
        conc_writes: list[str] = []

        async def slow_runner(session_key: str, text: str):
            await asyncio.sleep(0.3)
            conc_writes.append(text)
            return "并发写完成"

        ch_d = mk("r2-conc", slow_runner)
        hd = await ch_d.handle(inbound("m-d1"))
        did = hd.approval_id
        results = await asyncio.gather(*(approve("r2-conc", did) for _ in range(3)))
        statuses = sorted((r.get("result") or {}).get("status") for r in results)
        check("D1 3 个并发批准只执行一次（原子 claim 未弱化）",
              conc_writes == ["新建一个测试任务：X"] and statuses.count("executed") == 1
              and statuses.count("in_progress") == 2, {"statuses": statuses, "writes": len(conc_writes)})
        check("D2 并发后存储 executed=True/claimed=True",
              store_view(ch_d, did)["executed"] is True, store_view(ch_d, did))

        # ---------------- E) 失败后并发重试只执行一次 ----------------
        flaky_state = {"fail": True}
        e_writes: list[str] = []

        async def flaky_runner(session_key: str, text: str):
            await asyncio.sleep(0.2)
            if flaky_state["fail"]:
                raise RuntimeError("瞬时故障")
            e_writes.append(text)
            return "写入完成"

        ch_e = mk("r2-retry-conc", flaky_runner)
        he = await ch_e.handle(inbound("m-e1"))
        eid = he.approval_id
        try:
            await approve("r2-retry-conc", eid)
        except Exception:
            pass
        check("E1 首次失败后 claim 释放", store_view(ch_e, eid)["claimed"] is False,
              store_view(ch_e, eid))
        flaky_state["fail"] = False
        retry_results = await asyncio.gather(*(approve("r2-retry-conc", eid) for _ in range(2)))
        retry_statuses = sorted((r.get("result") or {}).get("status") for r in retry_results)
        check("E2 失败后 2 个并发重试只执行一次（不引入双重执行）",
              e_writes == ["新建一个测试任务：X"]
              and retry_statuses.count("executed") == 1
              and retry_statuses.count("in_progress") == 1,
              {"statuses": retry_statuses, "writes": len(e_writes)})

        # ---------------- F) failed 项「拒绝」行为如实 ----------------
        ch_f = mk("r2-failed-reject", boom)
        hf = await ch_f.handle(inbound("m-f1"))
        fid = hf.approval_id
        try:
            await approve("r2-failed-reject", fid)
        except Exception:
            pass
        rf = await approve("r2-failed-reject", fid, approved=False)
        check("F1 failed 项再拒绝如实返回 already_decided（不谎报 rejected）",
              (rf.get("result") or {}).get("status") == "already_decided"
              and (rf.get("result") or {}).get("item", {}).get("status") == "failed", rf)
        try:
            await approve("r2-failed-reject", fid)
        except Exception:
            pass
        check("F2 failed 项仍可再批准（未被拒绝动作破坏）",
              store_view(ch_f, fid)["claimed"] is False, store_view(ch_f, fid))

        # ---------------- G) fail-closed 未弱化 ----------------
        g_writes: list[str] = []

        def g_runner(session_key: str, text: str):
            g_writes.append(text)
            return "ok"

        ch_g = mk("r2-closed", g_runner)
        hg = await ch_g.handle(inbound("m-g1", "删除任务 R2-WRITE"))
        check("G1 写任务必须先审批、不预执行（fail-closed）",
              hg.status == "approval_required" and g_writes == [], {"status": hg.status, "writes": len(g_writes)})
        hg2 = await ch_g.handle(inbound("m-g2", "今天天气如何"))
        check("G2 非写任务仍直接执行（不误拦）", hg2.status == "replied" and len(g_writes) == 1,
              {"status": hg2.status, "writes": len(g_writes)})

    asyncio.run(go())

    failed = [c for c in CHECKS if not c["ok"]]
    print(f"\nTOTAL {len(CHECKS)} checks, PASS {len(CHECKS) - len(failed)}, FAIL {len(failed)}")
    print("RESULT:", "PASS" if not failed else "FAIL")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
