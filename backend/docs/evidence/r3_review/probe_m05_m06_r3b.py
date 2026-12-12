"""第 3 轮独立复审探针 B：M-05/M-06 对抗场景（补充开发方探针未覆盖的边界）。

A. M-05
  A5  版本已 applied 后新增第 4 台目标并上报 applying ⇒ 状态回落 applying
  A6  4/4 applied ⇒ 回 applied
  B3  全部目标 failed ⇒ failed
  C   rolled_back 终态：回滚后迟到 mark_applied 不得把版本改回 applied
B. M-06
  E1  迟到确认（applied=v3 时 promote(v2)，非设备路径）⇒ None 且 last_good 不变
  E2  设备上报路径对「未发布版本」必须拒绝
  E3  回滚后 last_good 不被 set_desired/回滚本身改写
"""
from __future__ import annotations

import json
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path("/opt/data/projects/flash-agent/backend/flash-agent-backend")
sys.path.insert(0, str(ROOT))
SCRATCH = Path("/opt/data/profiles/backend_reviewer/cache/scratch/r3")

from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402

from console.config import Settings  # noqa: E402
from console.db.bootstrap import bootstrap  # noqa: E402
from console.db.models import ConfigVersion, Runtime, RuntimeGroup, RuntimeGroupMember  # noqa: E402
from console.main import create_app  # noqa: E402
from console.services import config_service  # noqa: E402
from shared.protocols.config_schema import default_runtime_config  # noqa: E402

OUT: dict = {"checks": [], "result": {}}


def now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def check(name: str, expected, actual) -> None:
    OUT["checks"].append({"check": name, "expected": expected, "actual": actual,
                          "ok": expected == actual})


def make_factory(tmp: Path):
    db_path = tmp / "console.db"
    url = f"sqlite:///{db_path}"
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "console" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")
    (tmp / "backups").mkdir(exist_ok=True)
    settings = Settings(
        env="test", database_url=url, backup_dir=str(tmp / "backups"),
        session_secret="probe-secret-key-with-at-least-32-chars", cookie_secure=False,
        allowed_origins="http://localhost:5173",
        bootstrap_admin_username="admin", bootstrap_admin_password="AdminPassw0rd!2026",
    )
    app = create_app(settings)
    factory = app.state.session_factory
    with factory() as db:
        bootstrap(db, admin_username="admin", admin_password="AdminPassw0rd!2026")
        db.commit()
    return factory


def add_runtimes(factory, n: int) -> tuple[str, list[str]]:
    group_id = str(uuid.uuid4())
    rids = []
    with factory() as db:
        db.add(RuntimeGroup(id=group_id, name=f"g-{uuid.uuid4().hex[:6]}", description="",
                            created_at=now()))
        for idx in range(n):
            rid = str(uuid.uuid4())
            rids.append(rid)
            db.add(Runtime(id=rid, node_id=None, name=f"rt-{idx}-{uuid.uuid4().hex[:4]}",
                           status="online", runtime_version="0.1.0", protocol_version="1.0",
                           capabilities_json="[]", created_at=now(), updated_at=now()))
            db.add(RuntimeGroupMember(group_id=group_id, runtime_id=rid))
        db.commit()
    return group_id, rids


def publish(factory, group_id: str, tag: str, calls: int = 3) -> str:
    body = default_runtime_config()
    body["runner"]["max_model_calls"] = calls
    with factory() as db:
        tpl = config_service.create_template(
            db, name=f"tpl-{tag}-{uuid.uuid4().hex[:6]}", scope_type="runtime_group",
            scope_id=group_id, body=body, created_by=None)
        ver = config_service.create_version(
            db, template_id=tpl.id, body=body, change_summary=tag, created_by=None)
        config_service.validate_version(db, ver.id)
        config_service.publish_version(db, version_id=ver.id, publisher_id="system")
        db.commit()
        return ver.id


def apply(factory, rid: str, vid: str) -> None:
    with factory() as db:
        config_service.mark_applying(db, rid, vid)
        config_service.mark_applied(db, rid, vid)
        db.commit()


def status(factory, vid: str) -> str:
    with factory() as db:
        return db.get(ConfigVersion, vid).apply_status or ""


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="r3b_", dir=SCRATCH))
    factory = make_factory(tmp)

    # ---------- A: 新增目标导致 applied 回落 ----------
    group_id, rids = add_runtimes(factory, 3)
    v1 = publish(factory, group_id, "a1")
    for rid in rids:
        apply(factory, rid, v1)
    check("A1 3/3 applied => applied", "applied", status(factory, v1))

    with factory() as db:
        extra = str(uuid.uuid4())
        db.add(Runtime(id=extra, node_id=None, name="rt-extra", status="online",
                       runtime_version="0.1.0", protocol_version="1.0",
                       capabilities_json="[]", created_at=now(), updated_at=now()))
        db.add(RuntimeGroupMember(group_id=group_id, runtime_id=extra))
        db.commit()
    with factory() as db:
        config_service.set_desired(db, extra, v1)
        db.commit()
    apply(factory, extra, v1)
    check("A2 new 4th target applied => applied", "applied", status(factory, v1))

    # 再新增一台但只上报 applying（未 applied）
    with factory() as db:
        extra2 = str(uuid.uuid4())
        db.add(Runtime(id=extra2, node_id=None, name="rt-extra2", status="online",
                       runtime_version="0.1.0", protocol_version="1.0",
                       capabilities_json="[]", created_at=now(), updated_at=now()))
        db.add(RuntimeGroupMember(group_id=group_id, runtime_id=extra2))
        db.commit()
    with factory() as db:
        config_service.set_desired(db, extra2, v1)
        config_service.mark_applying(db, extra2, v1)
        db.commit()
    check("A3 5th target only applying => applying (not applied)", "applying", status(factory, v1))

    # ---------- B: 全部失败 ----------
    v2 = publish(factory, group_id, "b1", calls=4)
    with factory() as db:
        for rid in rids + [extra, extra2]:
            config_service.mark_failed(db, rid, v2, error_code="APPLY_TIMEOUT", message="t")
        db.commit()
    check("B1 all targets failed => failed", "failed", status(factory, v2))

    # ---------- C: rolled_back 终态（全部目标回滚后才置 rolled_back） ----------
    v3 = publish(factory, group_id, "c1", calls=5)
    targets = rids + [extra, extra2]
    for rid in targets:
        apply(factory, rid, v3)
    with factory() as db:
        # 手工把每台 last_good 指到 v2，便于整体回滚
        for rid in targets:
            db.get(Runtime, rid).last_good_version_id = v2
        db.commit()
    for rid in targets:
        with factory() as db:
            config_service.rollback_runtime(db, rid, None)
            db.commit()
    st_after_rollback = status(factory, v3)
    check("C0 all targets rolled back => rolled_back", "rolled_back", st_after_rollback)
    # 迟到回执：被回滚的版本不得复活
    apply(factory, targets[0], v3)
    check("C1 rolled_back version terminal after late apply",
          "rolled_back", status(factory, v3))
    OUT["rollback_status_seen"] = st_after_rollback

    # ---------- E: M-06 守卫 ----------
    g2, r2 = add_runtimes(factory, 1)
    rid = r2[0]
    vg = publish(factory, g2, "e1", calls=2)
    apply(factory, rid, vg)
    with factory() as db:
        check("E1 first apply sets last_good=vg", vg, db.get(Runtime, rid).last_good_version_id)
    vb = publish(factory, g2, "e2", calls=8)
    apply(factory, rid, vb)
    with factory() as db:
        check("E2 apply bad vb: last_good stays vg", vg, db.get(Runtime, rid).last_good_version_id)
    rb = None
    with factory() as db:
        rb = config_service.rollback_runtime(db, rid, None)
        db.commit()
    check("E3 rollback target = vg", vg, rb["target_version_id"])
    with factory() as db:
        check("E4 rollback keeps last_good=vg", vg, db.get(Runtime, rid).last_good_version_id)
    # 应用 vg 后再应用 vb，然后迟到的 promote(vb)（applied=vg）应被拒
    apply(factory, rid, vg)
    apply(factory, rid, vb)
    apply(factory, rid, vg)
    with factory() as db:
        late = config_service.promote_last_good(db, rid, vb)
        db.commit()
    check("E5 late promote(vb) while applied=vg rejected", None, late)
    with factory() as db:
        check("E6 last_good unchanged after late promote", vg, db.get(Runtime, rid).last_good_version_id)
    # 设备上报未发布版本必须拒绝
    with factory() as db:
        body = default_runtime_config()
        tpl = config_service.create_template(
            db, name=f"draft-{uuid.uuid4().hex[:6]}", scope_type="runtime_group",
            scope_id=g2, body=body, created_by=None)
        draft = config_service.create_version(
            db, template_id=tpl.id, body=body, change_summary="draft", created_by=None)
        config_service.validate_version(db, draft.id)
        db.commit()
        draft_id = draft.id
    with factory() as db:
        rejected = config_service.promote_last_good(db, rid, draft_id, reported_by_device=True)
        db.commit()
    check("E7 device-reported promote of unpublished version rejected", None, rejected)

    failed = [c for c in OUT["checks"] if not c["ok"]]
    OUT["result"] = {"total": len(OUT["checks"]), "failed": len(failed),
                     "verdict": "PASS" if not failed else "FAIL",
                     "rolled_back_status": st_after_rollback}
    print(json.dumps(OUT, ensure_ascii=False, indent=2))
    (SCRATCH / "probe_m05_m06_r3b.json").write_text(
        json.dumps(OUT, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
