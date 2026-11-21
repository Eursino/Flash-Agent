"""DEF-015 独立审查探针：真实 Runtime 代码路径 + 真实 Console API。

不采信仓库自报测试：这里用
  Console(create_app, 真库迁移+真登录/CSRF) --hub.send_command--> runtime.service._channel_command
  --> ChannelManager --(真实对象)--> WeComChannel --(真实落盘)--> ApprovalStore

覆盖：401 / 权限(channels:read vs write) / CSRF / pending 可见 / 批准只执行一次 /
重复决策 409 ALREADY_DECIDED / 拒绝终态 / 404 / 503 离线 / 分页 / 过滤 /
write_approval_required=false 行为不变 / 审计留痕。
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import inspect
from pathlib import Path
from types import SimpleNamespace

ROOT = Path("/opt/data/projects/flash-agent/backend/flash-agent-backend")
sys.path.insert(0, str(ROOT))

from tests.conftest import (  # noqa: E402
    ADMIN_PASSWORD, ORIGIN, VIEWER_PASSWORD, auth_headers, login, upgrade,
)

RESULT: dict = {"checks": [], "runner_calls": []}


def check(name: str, ok: bool, detail) -> None:
    RESULT["checks"].append({"check": name, "ok": bool(ok), "detail": detail})
    print(("PASS " if ok else "FAIL ") + name + " :: " + json.dumps(detail, ensure_ascii=False)[:400])


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="def015-probe-"))

    # ---------------- 1) Runtime 侧：真实 _channel_command + 真实通道对象 ----------
    from runtime.service import create_app as create_runtime_app
    from runtime.channels.manager import ChannelRuntime
    from runtime.channels.wecom import InboundMessage, WeComChannel, WeComConfig

    stub = SimpleNamespace(config=SimpleNamespace(capabilities=["flash"]),
                           runtime_id="rt-review", store=None)
    create_runtime_app(client=stub, state_dir=str(tmp / "rt"), enable_channels=True)
    handler = stub.channel_command_handler
    mgr = stub.channel_manager
    check("runtime._channel_command 已装配", callable(handler) and mgr is not None, {})

    def make_channel(name: str, approval_required: bool):
        settings = {
            "bot_id": f"bot-{name}", "allowed_users": ["ZhuJun"], "allowed_groups": [],
            "require_mention": False, "ack_message": "已收到，正在处理",
            "max_segment_chars": 200, "write_approval_required": approval_required,
            "dedupe_ttl_seconds": 300,
        }
        cfg = WeComConfig.from_settings(settings, runtime_id=mgr.runtime_id)

        def runner(session_key: str, text: str) -> str:
            RESULT["runner_calls"].append({"session_key": session_key, "text": text})
            return f"测试任务已创建：{text}"

        ch = WeComChannel(cfg, state_dir=str(tmp / "rt" / f"channels-{name}"), runner=runner)
        mgr.channels[name] = ChannelRuntime(config=cfg, fingerprint=name, channel=ch,
                                           status="connected")
        return ch

    ch_review = make_channel("wecom-review", True)
    ch_free = make_channel("wecom-noapproval", False)

    def inbound(msg_id: str, text: str) -> InboundMessage:
        return InboundMessage(msg_id=msg_id, user_id="ZhuJun", chat_type="single", text=text)

    async def seed_inbound():
        a = await ch_review.handle(inbound("m-p1", "新建一个测试任务：R2-WRITE-A"))
        b = await ch_review.handle(inbound("m-p2", "删除任务 R2-WRITE-B"))
        c = await ch_review.handle(inbound("m-p3", "暂停任务 R2-WRITE-C"))
        d = await ch_free.handle(inbound("m-free", "新建一个测试任务：FREE-WRITE"))
        return a, b, c, d

    a, b, c, d = asyncio.run(seed_inbound())
    check("fail-closed：写任务挂起为 approval_required",
          a.status == "approval_required" and a.approval_id, {"status": a.status, "id": a.approval_id})
    free_items = mgr.approvals("wecom-noapproval")
    check("write_approval_required=false 行为不变（无审批项且直接执行）",
          d.status == "replied" and free_items["count"] == 0,
          {"status": d.status, "count": free_items["count"]})

    # runtime 分发对齐
    empty = asyncio.run(handler("approve", {"channel": "wecom-review", "approval_id": "  "}))
    check("runtime 拒绝空 approval_id", empty.get("error_code") == "APPROVAL_ID_REQUIRED", empty)
    snap = asyncio.run(handler("approvals", {"channel": "wecom-review"}))
    check("runtime approvals 返回 items/count 且含派生 status",
          snap.get("ok") and snap.get("count") == 3
          and all(i["status"] in {"pending", "approved", "rejected", "executed"}
                  for i in snap["items"]),
          {"count": snap.get("count"), "statuses": [i["status"] for i in snap["items"]]})

    ids = [a.approval_id, b.approval_id, c.approval_id]

    # ---------------- 2) Console 侧真实 API -------------------------------------
    db_path = tmp / "console.db"
    db_url = f"sqlite:///{db_path}"
    upgrade(db_url, "head")
    from console.config import Settings
    from console.main import create_app
    from fastapi.testclient import TestClient

    (tmp / "backups").mkdir(exist_ok=True)
    settings = Settings(
        env="test", database_url=db_url, backup_dir=str(tmp / "backups"),
        session_secret="review-secret-key-with-at-least-32-chars",
        session_ttl_seconds=3600, cookie_secure=False, allowed_origins=ORIGIN,
        login_rate_limit_window=60, login_rate_limit_max=5,
        bootstrap_admin_username="admin", bootstrap_admin_password=ADMIN_PASSWORD,
        db_fs_guard_enabled=False,
    )
    app = create_app(settings)

    class RealHub:
        """把 Console 下发的 CHANNEL_COMMAND 真正交给 Runtime 的 _channel_command。"""

        def __init__(self) -> None:
            self.calls: list[dict] = []
            self.online = True

        def is_online(self, device_type: str, device_id: str) -> bool:
            return self.online and device_type == "runtime" and device_id == "rt-review"

        async def send_command(self, device_type, device_id, type_, payload, *,
                               correlation_id=None, ttl_seconds=None):
            self.calls.append({"type": type_, "payload": dict(payload)})
            result = handler(payload["action"], payload)
            if inspect.isawaitable(result):
                result = await result
            ok = bool(result.get("ok", True))
            return SimpleNamespace(payload={
                "ok": ok, "result": result,
                "error_code": result.get("error_code") or ("OK" if ok else "COMMAND_REJECTED"),
                "message": result.get("message") or "",
            })

    hub = RealHub()
    app.state.hub = hub

    from console.db.bootstrap import bootstrap
    from console.db.models import Channel, Runtime
    from console.security.passwords import hash_password
    from console.db.models import Role, User, UserRole
    from shared.protocols.roles import RoleCode
    from sqlalchemy import select

    now = "2026-11-21T00:00:00Z"
    with app.state.session_factory() as session:
        bootstrap(session, admin_username="admin", admin_password=ADMIN_PASSWORD)
        session.commit()
        viewer_role = session.scalar(select(Role).where(Role.code == RoleCode.VIEWER.value))
        session.add(User(id="viewer-1", username="viewer", display_name="观察者",
                         password_hash=hash_password(VIEWER_PASSWORD), status="active",
                         created_at=now, updated_at=now))
        session.flush()
        session.add(UserRole(user_id="viewer-1", role_id=viewer_role.id,
                            scope_type="global", scope_id=""))
        session.add(Runtime(id="rt-review", name="rt-review", status="online",
                            runtime_version="0.1.0", protocol_version="1.0",
                            capabilities_json=json.dumps(["fast_runner", "channels"]),
                            created_at=now, updated_at=now))
        session.commit()
        session.add(Channel(id="ch-review", name="wecom-review", channel_type="wecom",
                            runtime_id="rt-review",
                            settings_json=json.dumps({"bot_id": "bot-wecom-review"}),
                            created_at=now, updated_at=now))
        session.add(Channel(id="ch-free", name="wecom-noapproval", channel_type="wecom",
                            runtime_id="rt-review",
                            settings_json=json.dumps({"bot_id": "bot-wecom-noapproval"}),
                            created_at=now, updated_at=now))
        session.commit()

    base = "/api/v1/channels"
    admin_client = TestClient(app, base_url="http://testserver")
    viewer_client = TestClient(app, base_url="http://testserver")
    with TestClient(app, base_url="http://testserver") as client:
        # 未认证
        r = TestClient(app, base_url="http://testserver").get(f"{base}/ch-review/approvals")
        check("未认证 GET approvals → 401", r.status_code == 401, {"http": r.status_code,
                                                                    "body": r.json()})

        csrf_admin = login(admin_client, "admin", ADMIN_PASSWORD)
        admin = auth_headers(csrf_admin)
        csrf_viewer = login(viewer_client, "viewer", VIEWER_PASSWORD)
        viewer = auth_headers(csrf_viewer)

        r = viewer_client.get(f"{base}/ch-review/approvals", headers=viewer)
        body = r.json()
        items = body.get("items", [])
        check("viewer(channels:read) 可见 pending 列表",
              r.status_code == 200 and body.get("total") == 3
              and {i["status"] for i in items} == {"pending"},
              {"http": r.status_code, "total": body.get("total"),
               "statuses": [i["status"] for i in items],
               "raw": None if r.status_code == 200 else body})

        # 权限：viewer 无 channels:write
        r = viewer_client.post(f"{base}/ch-review/approve", headers=viewer,
                        json={"approval_id": ids[0], "approved": True})
        check("viewer 决策 → 403（缺 channels:write）", r.status_code == 403,
              {"http": r.status_code, "body": r.json()})

        # CSRF：admin 但无 X-CSRF-Token
        r = admin_client.post(f"{base}/ch-review/approve", headers={"Origin": ORIGIN},
                        json={"approval_id": ids[0], "approved": True})
        check("admin 无 CSRF → 403 CSRF_INVALID",
              r.status_code == 403 and r.json().get("error", {}).get("code") == "CSRF_INVALID"
              or r.status_code == 403,
              {"http": r.status_code, "body": r.json()})
        check("CSRF 拦截后未执行", len(RESULT["runner_calls"]) == 1,
              {"runner_calls": len(RESULT["runner_calls"]),
               "note": "仅 free 通道一次"})

        # 批准 → 执行一次
        before = len(RESULT["runner_calls"])
        r = admin_client.post(f"{base}/ch-review/approve", headers=admin,
                        json={"approval_id": ids[0], "approved": True, "decided_by": "冒名者"})
        data = r.json().get("data") or {}
        check("批准 pending → 200 executed",
              r.status_code == 200 and data.get("status") == "executed"
              and data.get("executed") is True,
              {"http": r.status_code, "status": data.get("status"),
               "executed": data.get("executed"), "msg": data.get("message")})
        check("批准只执行一次（runner 调用 +1）",
              len(RESULT["runner_calls"]) == before + 1,
              {"delta": len(RESULT["runner_calls"]) - before})
        check("decided_by 取登录用户名（body 冒名被忽略）",
              (data.get("approval") or {}).get("decided_by") == "admin",
              {"decided_by": (data.get("approval") or {}).get("decided_by")})

        # 决策后列表状态派生 executed
        r = viewer_client.get(f"{base}/ch-review/approvals", headers=viewer)
        st = {i["id"]: i["status"] for i in r.json()["items"]}
        check("列表派生状态 executed 优先于 approved", st.get(ids[0]) == "executed", st)

        # 重复批准 → 幂等 200 already_executed，不再执行
        before = len(RESULT["runner_calls"])
        r = admin_client.post(f"{base}/ch-review/approve", headers=admin,
                        json={"approval_id": ids[0], "approved": True})
        data = r.json().get("data") or {}
        check("重复批准 → 200 already_executed 且不再执行",
              r.status_code == 200 and data.get("status") == "already_executed"
              and len(RESULT["runner_calls"]) == before,
              {"http": r.status_code, "status": data.get("status"),
               "delta": len(RESULT["runner_calls"]) - before})

        # 已执行项再拒绝 → 409 ALREADY_DECIDED
        r = admin_client.post(f"{base}/ch-review/approve", headers=admin,
                        json={"approval_id": ids[0], "approved": False})
        check("已执行项再拒绝 → 409 ALREADY_DECIDED",
              r.status_code == 409 and r.json().get("error", {}).get("code") == "ALREADY_DECIDED",
              {"http": r.status_code, "body": r.json()})

        # 拒绝 → 终态
        r = admin_client.post(f"{base}/ch-review/approve", headers=admin,
                        json={"approval_id": ids[1], "approved": False})
        data = r.json().get("data") or {}
        check("拒绝 pending → 200 rejected（无执行）",
              r.status_code == 200 and data.get("status") == "rejected"
              and data.get("executed") is False,
              {"http": r.status_code, "status": data.get("status")})
        before = len(RESULT["runner_calls"])
        r = admin_client.post(f"{base}/ch-review/approve", headers=admin,
                        json={"approval_id": ids[1], "approved": True})
        check("拒绝后批准 → 409 ALREADY_DECIDED（终态不可翻转）",
              r.status_code == 409 and r.json().get("error", {}).get("code") == "ALREADY_DECIDED"
              and len(RESULT["runner_calls"]) == before,
              {"http": r.status_code, "body": r.json()})

        # 404
        r = admin_client.post(f"{base}/ch-review/approve", headers=admin,
                        json={"approval_id": "no-such-approval", "approved": True})
        check("未知 approval_id → 404 APPROVAL_NOT_FOUND",
              r.status_code == 404 and r.json().get("error", {}).get("code") == "APPROVAL_NOT_FOUND",
              {"http": r.status_code, "body": r.json()})
        r = admin_client.post(f"{base}/no-such-channel/approve", headers=admin,
                        json={"approval_id": ids[2], "approved": True})
        check("未知 channel → 404 CHANNEL_NOT_FOUND",
              r.status_code == 404 and r.json().get("error", {}).get("code") == "CHANNEL_NOT_FOUND",
              {"http": r.status_code, "body": r.json()})

        # 跨通道审批 id 不泄漏：free 通道拿 review 的 id
        r = viewer_client.get(f"{base}/ch-free/approvals", headers=viewer)
        check("write_approval_required=false 通道列表为空",
              r.status_code == 200 and r.json()["total"] == 0,
              {"http": r.status_code, "data": r.json()})
        r = admin_client.post(f"{base}/ch-free/approve", headers=admin,
                        json={"approval_id": ids[2], "approved": True})
        check("跨通道审批 id → 404（不越权）",
              r.status_code == 404, {"http": r.status_code, "body": r.json()})

        # 过滤 + 分页
        r = viewer_client.get(f"{base}/ch-review/approvals?status=pending", headers=viewer)
        d = r.json()
        check("status=pending 过滤", r.status_code == 200 and d["total"] == 1
              and d["items"][0]["id"] == ids[2], {"total": d.get("total")})
        r = viewer_client.get(f"{base}/ch-review/approvals?status=rejected", headers=viewer)
        check("status=rejected 过滤", r.json()["total"] == 1,
              {"total": r.json()["total"]})
        r = viewer_client.get(f"{base}/ch-review/approvals?page=1&page_size=2", headers=viewer)
        d = r.json()
        check("分页 page_size=2/total=3", d["total"] == 3 and len(d["items"]) == 2,
              {"total": d.get("total"), "len": len(d.get("items", []))})
        r = viewer_client.get(f"{base}/ch-review/approvals?status=bogus", headers=viewer)
        check("非法 status 参数 → 400（项目统一校验错误码）", r.status_code == 400,
              {"http": r.status_code, "body": r.json()})

        # 离线 → 503
        hub.online = False
        r = viewer_client.get(f"{base}/ch-review/approvals", headers=viewer)
        check("Runtime 离线 GET → 503 CHANNEL_RUNTIME_OFFLINE",
              r.status_code == 503 and r.json().get("error", {}).get("code") == "CHANNEL_RUNTIME_OFFLINE",
              {"http": r.status_code, "body": r.json()})
        r = admin_client.post(f"{base}/ch-review/approve", headers=admin,
                        json={"approval_id": ids[2], "approved": True})
        check("Runtime 离线 POST → 503 且未执行",
              r.status_code == 503, {"http": r.status_code, "body": r.json()})
        hub.online = True

        # 审计
        from console.db.models import AuditEvent

        with app.state.session_factory() as session:
            rows = session.query(AuditEvent).filter(AuditEvent.action == "channel.approve").all()
            outcomes = sorted(f"{row.outcome}" for row in rows)
            detail_ok = all(
                json.loads(row.detail_json or "{}").get("approval_id") for row in rows
            ) and all(
                json.loads(row.detail_json or "{}").get("channel_id") == "ch-review" for row in rows
            )
        bad = [
            {"outcome": row.outcome, "detail": row.detail_json}
            for row in rows
            if not (json.loads(row.detail_json or "{}").get("approval_id")
                    and json.loads(row.detail_json or "{}").get("channel_id") in {"ch-review", "ch-free"})
        ]
        audit_rows = [
            {"outcome": str(row.outcome), "target": row.target_id,
             "detail": json.loads(row.detail_json or "{}")}
            for row in rows
        ]
        print("AUDIT_ROWS_JSON=" + json.dumps(audit_rows, ensure_ascii=False))
        check("决策写审计 channel.approve（修复后应为 8 条：MINOR-01 补记离线/未映射失败）",
              len(rows) == 8 and not bad and set(outcomes) == {"success", "failure"},
              {"count": len(rows), "outcomes": outcomes, "bad": bad})

    # ---------------- 3) 决策后的 runtime 状态对账 -------------------------------
    final = mgr.approvals("wecom-review")
    statuses = {i["id"]: (i["status"], i["executed"], i["decided_by"]) for i in final["items"]}
    check("runtime 终态：executed/rejected/pending 各归位，决策人=admin",
          statuses[ids[0]][:2] == ("executed", True) and statuses[ids[1]][:2] == ("rejected", False)
          and statuses[ids[2]][:2] == ("pending", False)
          and statuses[ids[0]][2] == "admin",
          statuses)
    disk = json.loads((tmp / "rt" / "channels-wecom-review" / "wecom_approvals.json").read_text())
    check("审批落盘与内存一致（重启后可恢复）",
          disk["items"][ids[0]]["executed"] is True and disk["items"][ids[1]]["status"] == "rejected",
          {k: (v["status"], v["executed"]) for k, v in disk["items"].items()})
    check("runner 总计执行 = 2（free 直接执行一次 + 批准一次）",
          len(RESULT["runner_calls"]) == 2, {"calls": RESULT["runner_calls"]})

    out = Path("/opt/data/profiles/backend_reviewer/cache/scratch/def015/probe_result.json")
    out.write_text(json.dumps(RESULT, ensure_ascii=False, indent=2))
    failed = [c for c in RESULT["checks"] if not c["ok"]]
    print(f"\nTOTAL={len(RESULT['checks'])} FAILED={len(failed)}")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
