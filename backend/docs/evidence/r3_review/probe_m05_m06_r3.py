"""第 3 轮独立复审探针：M-05（版本级 applied 聚合）+ M-06（last_good 双指针/健康观察窗口）。

不修改业务代码。临时库 + alembic head + bootstrap，与 tests/conftest.py 同构。
逐项独立验证，不采信开发方证据文件。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path("/opt/data/projects/flash-agent/backend/flash-agent-backend")
sys.path.insert(0, str(ROOT))
SCRATCH = Path("/opt/data/profiles/backend_reviewer/cache/scratch/r3")

from alembic import command
from alembic.config import Config

from console.db.models import ConfigVersion, Runtime, RuntimeGroup, RuntimeGroupMember
from console.services import config_service
from shared.protocols.config_schema import default_runtime_config

OUT: dict = {"m05": [], "m06": [], "m06_runtime_store": [], "result": {}}


def now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def make_app(tmp: Path):
    from console.config import Settings
    from console.main import create_app
    from console.db.bootstrap import bootstrap

    db_path = tmp / "console.db"
    url = f"sqlite:///{db_path}"
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "console" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")

    (tmp / "backups").mkdir(exist_ok=True)
    settings = Settings(
        env="test",
        database_url=url,
        backup_dir=str(tmp / "backups"),
        session_secret="probe-secret-key-with-at-least-32-chars",
        cookie_secure=False,
        allowed_origins="http://localhost:5173",
        bootstrap_admin_username="admin",
        bootstrap_admin_password="AdminPassw0rd!2026",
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
                           status="online", runtime_version="0.1.0",
                           protocol_version="1.0", capabilities_json="[]",
                           created_at=now(), updated_at=now()))
            db.add(RuntimeGroupMember(group_id=group_id, runtime_id=rid))
        db.commit()
    return group_id, rids


def publish(factory, group_id: str, tag: str, *, max_model_calls: int = 3) -> str:
    body = default_runtime_config()
    body["runner"]["max_model_calls"] = max_model_calls
    with factory() as db:
        tpl = config_service.create_template(
            db, name=f"tpl-{tag}-{uuid.uuid4().hex[:6]}", scope_type="runtime_group",
            scope_id=group_id, body=body, created_by=None,
        )
        ver = config_service.create_version(
            db, template_id=tpl.id, body=body, change_summary=tag, created_by=None
        )
        config_service.validate_version(db, ver.id)
        _, affected = config_service.publish_version(
            db, version_id=ver.id, publisher_id="system"
        )
        db.commit()
        vid = ver.id
    print(f"[publish:{tag}] affected={len(affected)} version={vid}")
    return vid


def status_of(factory, vid: str) -> str:
    with factory() as db:
        return db.get(ConfigVersion, vid).apply_status


def applied_count(factory, rids: list[str], vid: str) -> int:
    with factory() as db:
        return sum(1 for r in rids if db.get(Runtime, r).applied_version_id == vid)


def scenario_m05() -> None:
    print("\n===== M-05 版本级 applied 聚合（3 目标）=====")
    tmp = Path(tempfile.mkdtemp(prefix="r3_m05_", dir=SCRATCH))
    factory = make_app(tmp)
    group_id, rids = add_runtimes(factory, 3)
    vid = publish(factory, group_id, "m05")
    OUT["m05"].append({"step": "publish", "targets": 3,
                       "version_apply_status": status_of(factory, vid)})

    for idx, rid in enumerate(rids, start=1):
        with factory() as db:
            config_service.mark_applying(db, rid, vid)
            config_service.mark_applied(db, rid, vid)
            db.commit()
        st = status_of(factory, vid)
        cnt = applied_count(factory, rids, vid)
        print(f"[M-05] after mark_applied #{idx}: applied={cnt}/3 status={st!r}")
        OUT["m05"].append({"step": f"mark_applied runtime#{idx}",
                           "applied_targets": f"{cnt}/3", "version_apply_status": st})
    m05_partial_ok = (OUT["m05"][1]["version_apply_status"] == "applying"
                      and OUT["m05"][2]["version_apply_status"] == "applying"
                      and OUT["m05"][3]["version_apply_status"] == "applied")

    # 部分失败：1 applied + 1 failed + 1 pending -> failed
    tmp2 = Path(tempfile.mkdtemp(prefix="r3_m05b_", dir=SCRATCH))
    f2 = make_app(tmp2)
    g2, r2 = add_runtimes(f2, 3)
    v2 = publish(f2, g2, "m05b")
    with f2() as db:
        config_service.mark_applying(db, r2[0], v2)
        config_service.mark_applied(db, r2[0], v2)
        config_service.mark_failed(db, r2[1], v2, error_code="APPLY_FAILED", message="boom")
        db.commit()
    st_partial = status_of(f2, v2)
    print(f"[M-05] 1 applied + 1 failed + 1 pending -> status={st_partial!r}")
    OUT["m05"].append({"step": "1 applied + 1 failed + 1 pending",
                       "version_apply_status": st_partial})
    # 失败目标重试 + 剩余应用 -> applied
    with f2() as db:
        config_service.mark_applying(db, r2[1], v2)
        config_service.mark_applied(db, r2[1], v2)
        config_service.mark_applying(db, r2[2], v2)
        config_service.mark_applied(db, r2[2], v2)
        db.commit()
    st_retry = status_of(f2, v2)
    print(f"[M-05] failed retried + remaining applied -> status={st_retry!r}")
    OUT["m05"].append({"step": "failed target retried + remaining applied",
                       "version_apply_status": st_retry})
    m05_fail_ok = st_partial == "failed" and st_retry == "applied"

    # 单目标兼容：1 台应用即 applied
    tmp3 = Path(tempfile.mkdtemp(prefix="r3_m05c_", dir=SCRATCH))
    f3 = make_app(tmp3)
    g3, r3 = add_runtimes(f3, 1)
    v3 = publish(f3, g3, "m05c")
    with f3() as db:
        config_service.mark_applying(db, r3[0], v3)
        config_service.mark_applied(db, r3[0], v3)
        db.commit()
    st_single = status_of(f3, v3)
    print(f"[M-05] single target applied -> status={st_single!r}")
    OUT["m05"].append({"step": "single target applied", "version_apply_status": st_single})
    m05_single_ok = st_single == "applied"

    OUT["result"]["M-05"] = "PASS" if (m05_partial_ok and m05_fail_ok and m05_single_ok) else "FAIL"
    print(f"[M-05] verdict = {OUT['result']['M-05']}")


def scenario_m06_console() -> None:
    print("\n===== M-06 Console last_good 双指针 =====")
    tmp = Path(tempfile.mkdtemp(prefix="r3_m06_", dir=SCRATCH))
    factory = make_app(tmp)
    group_id, rids = add_runtimes(factory, 1)
    rid = rids[0]
    v1 = publish(factory, group_id, "v1", max_model_calls=3)
    with factory() as db:
        config_service.mark_applying(db, rid, v1)
        config_service.mark_applied(db, rid, v1)
        db.commit()
    with factory() as db:
        rt = db.get(Runtime, rid)
        OUT["m06"].append({"step": "apply v1 (first ever)",
                           "applied": rt.applied_version_id,
                           "last_good": rt.last_good_version_id,
                           "last_good_is_v1": rt.last_good_version_id == v1})
        print(f"[M-06] after v1: last_good_is_v1={rt.last_good_version_id == v1}")

    v2 = publish(factory, group_id, "v2-bad", max_model_calls=7)
    with factory() as db:
        config_service.mark_applying(db, rid, v2)
        config_service.mark_applied(db, rid, v2)
        db.commit()
    with factory() as db:
        rt = db.get(Runtime, rid)
        print(f"[M-06] after applying v2(bad): applied==v2={rt.applied_version_id == v2} "
              f"last_good_is_v2={rt.last_good_version_id == v2} "
              f"last_good_is_v1={rt.last_good_version_id == v1}")
        OUT["m06"].append({"step": "apply v2 (bad)",
                           "applied": rt.applied_version_id,
                           "last_good": rt.last_good_version_id,
                           "last_good_is_v2": rt.last_good_version_id == v2,
                           "last_good_is_v1": rt.last_good_version_id == v1})
        rolled = config_service.rollback_runtime(db, rid, None)
        db.commit()
        print(f"[M-06] rollback(no target) target==v1(previous good)? "
              f"{rolled['target_version_id'] == v1}   target={rolled['target_version_id']}")
        OUT["m06"].append({"step": "rollback without target",
                           "from": rolled["from_version_id"],
                           "target": rolled["target_version_id"],
                           "target_is_previous_good": rolled["target_version_id"] == v1})
        m06_ok1 = (rt.applied_version_id == v2 or rolled["from_version_id"] == v2) \
            and rolled["target_version_id"] == v1

    # promote_last_good 守卫：目标版本已不是当前 applied（被后续版本替换）-> 拒绝
    v3 = publish(factory, group_id, "v3", max_model_calls=9)
    with factory() as db:
        config_service.mark_applying(db, rid, v3)
        config_service.mark_applied(db, rid, v3)
        db.commit()
    with factory() as db:
        rejected = config_service.promote_last_good(db, rid, v2)  # 迟到的确认
        db.commit()
    with factory() as db:
        rt = db.get(Runtime, rid)
        guard_ok = rejected is None and rt.last_good_version_id == v1
        print(f"[M-06] promote_last_good(stale v2 after v3 applied) rejected={rejected is None} "
              f"last_good still v1={rt.last_good_version_id == v1}")
    # 设备上报路径：设备声明 v3 已通过健康观察
    with factory() as db:
        before = db.get(Runtime, rid).last_good_version_id
        promoted = config_service.promote_last_good(db, rid, v3, reported_by_device=True)
        db.commit()
    with factory() as db:
        after = db.get(Runtime, rid).last_good_version_id
    print(f"[M-06] device-reported promote: before={before} promoted={promoted} after={after}")
    OUT["m06"].append({"step": "device-reported healthy promotion",
                       "last_good_before": before, "promoted": promoted,
                       "last_good_after": after,
                       "last_good_advanced_only_after_confirm": after == v3 and before == v1})
    m06_ok2 = guard_ok and after == v3 and promoted == v3

    OUT["result"]["M-06_console"] = "PASS" if (m06_ok1 and m06_ok2) else "FAIL"
    print(f"[M-06] console verdict = {OUT['result']['M-06_console']}")


def scenario_m06_runtime_store() -> None:
    print("\n===== M-06 Runtime 本地双指针 + 健康观察窗口 =====")
    from runtime.config_store import RuntimeStateStore

    root = Path(tempfile.mkdtemp(prefix="r3_m06store_", dir=SCRATCH))
    os.environ["FA_CONFIG_HEALTH_WINDOW_SECONDS"] = "2"
    store = RuntimeStateStore(root)
    body = default_runtime_config()
    store.apply_config(version_id="v1", version_no=1, sha256="sha-v1",
                       body=body, change_class="cold")
    ok_v1 = store.last_good_version_id() == "v1"
    print(f"[store] after apply v1: applied={store.applied_version_id()} "
          f"last_good={store.last_good_version_id()} (bootstrap baseline)")

    store.apply_config(version_id="v2", version_no=2, sha256="sha-v2",
                       body=body, change_class="hot", previous_version_id="v1")
    ok_pending = (store.applied_version_id() == "v2"
                  and store.last_good_version_id() == "v1"
                  and store.pending_good_version_id == "v2")
    ready_now = store.pending_good_ready()
    print(f"[store] after apply v2: applied={store.applied_version_id()} "
          f"last_good={store.last_good_version_id()} pending={store.pending_good_version_id} "
          f"window_ready_now={ready_now}")
    import time as _t
    _t.sleep(2.1)
    ready_after = store.pending_good_ready()
    print(f"[store] window elapsed -> pending_good_ready={ready_after} (expect True)")
    promoted = store.confirm_healthy()
    ok_promote = promoted is not None and store.last_good_version_id() == "v2"
    print(f"[store] confirm_healthy -> last_good={store.last_good_version_id()} (expect v2)")

    # 坏版本：应用 v3 后标记运行异常 -> effective 回退到 v2，last_good 不变
    store.apply_config(version_id="v3", version_no=3, sha256="sha-v3",
                       body=body, change_class="hot", previous_version_id="v2")
    store.mark_unhealthy(error_code="CRASH_LOOP")
    eff = store.effective_config()
    eff_ok = store.last_good_version_id() == "v2" and store.unhealthy_version_id == "v3"
    print(f"[store] mark_unhealthy(v3): last_good={store.last_good_version_id()} "
          f"unhealthy={store.unhealthy_version_id} effective_sha={store.effective_sha256()}")
    # 本地回滚
    store.rollback_to_last_good()
    rolled_ok = store.applied_version_id() == "v2"
    print(f"[store] rollback_to_last_good -> applied={store.applied_version_id()} (expect v2)")

    OUT["m06_runtime_store"].append({
        "apply_v1_last_good_v1": ok_v1,
        "apply_v2_last_good_stays_v1": ok_pending,
        "window_not_ready_before_deadline": ready_now is False,
        "window_ready_after_deadline": ready_after,
        "promote_after_health_confirm": ok_promote,
        "unhealthy_keeps_last_good": eff_ok,
        "rollback_returns_previous_good": rolled_ok,
        "effective_config_nonnull": bool(eff),
    })
    verdict = all([ok_v1, ok_pending, ready_now is False, ready_after, ok_promote,
                   eff_ok, rolled_ok, bool(eff)])
    OUT["result"]["M-06_runtime_store"] = "PASS" if verdict else "FAIL"
    print(f"[store] verdict = {OUT['result']['M-06_runtime_store']}")


def main() -> int:
    SCRATCH.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("FA_CONFIG_HEALTH_WINDOW_SECONDS", "30")
    scenario_m05()
    scenario_m06_console()
    scenario_m06_runtime_store()
    print("\n===== RESULT =====")
    print(json.dumps(OUT["result"], ensure_ascii=False))
    (SCRATCH / "probe_m05_m06_r3.json").write_text(
        json.dumps(OUT, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
