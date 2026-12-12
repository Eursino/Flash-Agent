"""DEF-001 / DEF-003 取证探针（修复前 / 修复后跑同一脚本对照）。

DEF-001（P1）：发布 v2 → 坏 v4 → rollback 到 v1 后，``config:effective`` /
``desired_manifest`` 是否以 **目标版本 v1 的真实 body** 为准（而不是「最新已发布 v4」）。

DEF-003（P1）：发布不可达 Provider 的 v4，设备上报 ``last_good=v4`` 时，Console 是否
**主动探测**并拒绝把坏版本固化成 last_good。

用法（修复前用独立 worktree + PYTHONPATH 跑同一脚本）：
    python scripts/probes/probe_def003_def001.py --out /tmp/xx.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def migrate(db_url: str) -> None:
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "console" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "head")


def build_app(db_url: str, backup_dir: str):
    from console.config import Settings
    from console.main import create_app

    settings = Settings(
        env="test",
        database_url=db_url,
        backup_dir=backup_dir,
        session_secret="def001-def003-probe-secret-32-chars!!",
        session_ttl_seconds=3600,
        cookie_secure=False,
        allowed_origins="http://localhost:5173",
        db_fs_guard_enabled=False,
    )
    return create_app(settings)


def body_with(**runner) -> dict:
    from shared.protocols.config_schema import default_runtime_config

    body = default_runtime_config()
    body["runner"].update(runner)
    return body


def bad_body() -> dict:
    body = body_with(max_model_calls=9)
    body["provider"] = {
        **body["provider"],
        "base_url": "http://127.0.0.1:9/v1",
        "model": "no-such-model",
    }
    return body


def make_runtime(app, name: str) -> str:
    from console.db.models import Runtime

    runtime_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        db.add(
            Runtime(
                id=runtime_id,
                node_id=None,
                name=name,
                status="online",
                runtime_version="0.1.0",
                protocol_version="1.0",
                capabilities_json="[]",
                created_at="2026-11-21T00:00:00Z",
                updated_at="2026-11-21T00:00:00Z",
            )
        )
        db.commit()
    return runtime_id


def publish(app, runtime_id: str, body: dict, name: str) -> tuple[str, str]:
    from console.services import config_service

    with app.state.session_factory() as db:
        template = config_service.create_template(
            db, name=name, scope_type="runtime", scope_id=runtime_id, body=body, created_by=None
        )
        version = config_service.create_version(
            db, template_id=template.id, body=body, change_summary=name, created_by=None
        )
        config_service.validate_version(db, version.id)
        config_service.publish_version(db, version_id=version.id, publisher_id="system")
        db.commit()
        return template.id, version.id


def publish_next(app, template_id: str, body: dict, summary: str) -> str:
    from console.services import config_service

    with app.state.session_factory() as db:
        version = config_service.create_version(
            db, template_id=template_id, body=body, change_summary=summary, created_by=None
        )
        config_service.validate_version(db, version.id)
        config_service.publish_version(db, version_id=version.id, publisher_id="system")
        db.commit()
        return version.id


def apply_version(app, runtime_id: str, version_id: str) -> None:
    from console.services import config_service

    with app.state.session_factory() as db:
        config_service.mark_applied(db, runtime_id, version_id)
        db.commit()


def scenario_def001(app) -> dict:
    from console.db.models import ConfigVersion, Runtime
    from console.services import config_service

    runtime_id = make_runtime(app, "probe-def001")
    body_v1 = body_with(max_model_calls=2)
    template_id, v1 = publish(app, runtime_id, body_v1, "def001-tpl")
    apply_version(app, runtime_id, v1)
    v2 = publish_next(app, template_id, body_with(max_model_calls=3), "v2")
    apply_version(app, runtime_id, v2)
    v4 = publish_next(app, template_id, bad_body(), "v4-bad")
    apply_version(app, runtime_id, v4)

    with app.state.session_factory() as db:
        result = config_service.rollback_runtime(db, runtime_id, v1)
        db.commit()
        runtime = db.get(Runtime, runtime_id)
        v1_row = db.get(ConfigVersion, v1)
        detail = config_service.effective_config_detail(db, runtime_id)
        manifest = result["desired_manifest"]
        reconcile = config_service.reconcile_view(db, runtime_id)
        return {
            "desired_version_id": runtime.desired_version_id,
            "target_v1": v1,
            "v1_body_sha256": v1_row.body_sha256,
            "effective_sha256": detail.get("sha256"),
            "effective_max_model_calls": (detail.get("body") or {})
            .get("runner", {})
            .get("max_model_calls"),
            "effective_provider_model": (detail.get("body") or {})
            .get("provider", {})
            .get("model"),
            "detail_keys": sorted(detail.keys()),
            "manifest_version_id": manifest["version_id"],
            "manifest_sha256": manifest["sha256"],
            "in_sync": detail.get("in_sync"),
            "has_drift": reconcile.get("has_drift"),
            "content_matches_target": detail.get("body") == body_v1,
            "defect_reproduced": detail.get("body") != body_v1,
        }


def scenario_def003(app) -> dict:
    from console.db.models import ConfigAssignment, Runtime
    from console.services import config_service

    runtime_id = make_runtime(app, "probe-def003")
    template_id, v1 = publish(app, runtime_id, body_with(max_model_calls=2), "def003-tpl")
    apply_version(app, runtime_id, v1)
    with app.state.session_factory() as db:
        runtime = db.get(Runtime, runtime_id)
        runtime.last_good_version_id = v1
        db.add(runtime)
        assignment = config_service.ensure_assignment(db, runtime_id)
        assignment.last_good_version_id = v1
        db.add(assignment)
        db.commit()
    v4 = publish_next(app, template_id, bad_body(), "v4-unreachable")
    apply_version(app, runtime_id, v4)

    with app.state.session_factory() as db:
        promoted = config_service.promote_last_good(db, runtime_id, v4, reported_by_device=True)
        db.commit()
        runtime = db.get(Runtime, runtime_id)
        assignment = (
            db.query(ConfigAssignment)
            .filter(ConfigAssignment.runtime_id == runtime_id)
            .one_or_none()
        )
        return {
            "v1": v1,
            "v4_bad": v4,
            "promote_returned": promoted,
            "last_good_version_id": runtime.last_good_version_id,
            "last_error_code": assignment.last_error_code if assignment else None,
            "defect_reproduced": runtime.last_good_version_id == v4,
        }


def scenario_probe_enabled_state() -> dict:
    try:
        from console.services import provider_health

        enabled = provider_health.probe_enabled()
    except Exception:  # noqa: BLE001 - 修复前没有该模块/开关
        return {"probe_switch_present": False, "probe_enabled": None}
    return {"probe_switch_present": True, "probe_enabled": enabled}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--label", default="")
    args = parser.parse_args()

    os.environ.pop("FA_LAST_GOOD_PROBE", None)
    os.environ.setdefault("FA_MASTER_KEY", "def001-def003-probe-master-key-32ch!")
    workdir = Path(tempfile.mkdtemp(prefix="fa-def001-", dir="/dev/shm"))
    db_url = f"sqlite:///{workdir / 'console.db'}"
    migrate(db_url)
    app = build_app(db_url, str(workdir / "backups"))
    payload = {
        "label": args.label,
        "root": str(ROOT),
        "probe_switch": scenario_probe_enabled_state(),
    }
    try:
        payload["def001"] = scenario_def001(app)
        payload["def003"] = scenario_def003(app)
    finally:
        engine = getattr(app.state, "engine", None)
        if engine is not None:
            engine.dispose()
    Path(args.out).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
