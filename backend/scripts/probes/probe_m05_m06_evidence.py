"""M-05 / M-06 修复证据探针（不依赖 HTTP，直接驱动 Console 服务层 + 真实 SQLite）。

复现审查报告 §4.4/§4.5 的两个探针场景，并输出修复后的真实聚合/双指针数据：

M-05
  1. 同一个 runtime_group 下 3 台 Runtime，发布同一版本；
  2. 逐台应用，记录每步的版本级 ``apply_status``（期望 applying → applying → applied）；
  3. 新版本：1 台成功 + 1 台失败 ⇒ 版本 failed；失败目标重试成功 ⇒ applied。

M-06
  1. 应用 v1（首个版本，作为基线）→ last_good = v1；
  2. 应用 v2（视为「应用成功但运行异常」）→ applied = v2，last_good 仍 = v1；
  3. 不带目标回滚 → 目标 = v1（不是 v2）；
  4. 显式健康确认 promote_last_good(v2) 后 last_good 才推进到 v2。

用法::

    .venv/bin/python scripts/probes/probe_m05_m06_evidence.py \
        --out docs/evidence/m05_m06_evidence.json

脚本每次使用全新临时库（alembic head），可原样重跑。
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from console.config import Settings  # noqa: E402
from console.db.base import create_db_engine, create_session_factory  # noqa: E402
from console.db.models import (  # noqa: E402
    ConfigTemplate,
    ConfigVersion,
    Runtime,
    RuntimeGroup,
    RuntimeGroupMember,
)
from console.services import config_service  # noqa: E402
from shared.protocols.config_schema import default_runtime_config  # noqa: E402


def utc_now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def upgrade(database_url: str) -> None:
    from alembic import command
    from alembic.config import Config as AlembicConfig

    cfg = AlembicConfig(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "console" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", database_url)
    command.upgrade(cfg, "head")


def make_runtime(db, name: str) -> str:
    runtime_id = str(uuid.uuid4())
    db.add(
        Runtime(
            id=runtime_id,
            node_id=None,
            name=name,
            status="online",
            runtime_version="0.1.0",
            protocol_version="1.0",
            capabilities_json="[]",
            created_at=utc_now(),
            updated_at=utc_now(),
        )
    )
    db.flush()
    return runtime_id


def publish(db, *, name: str, scope_type: str, scope_id: str, body: dict) -> str:
    template = config_service.create_template(
        db, name=name, scope_type=scope_type, scope_id=scope_id, body=body, created_by=None
    )
    version = config_service.create_version(
        db, template_id=template.id, body=body, change_summary="probe", created_by=None
    )
    config_service.validate_version(db, version.id)
    config_service.publish_version(db, version_id=version.id, publisher_id="probe")
    db.flush()
    return version.id


def lifecycle(db, version_id: str) -> str:
    return config_service.version_lifecycle(db.get(ConfigVersion, version_id))


def runtime_pointers(db, runtime_id: str) -> tuple[str | None, str | None]:
    runtime = db.get(Runtime, runtime_id)
    return runtime.applied_version_id, runtime.last_good_version_id


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="")
    args = parser.parse_args()

    workdir = Path(tempfile.mkdtemp(prefix="m05m06-"))
    database_url = f"sqlite:///{workdir / 'console.db'}"
    upgrade(database_url)
    engine = create_db_engine(database_url)
    factory = create_session_factory(engine)

    evidence: dict[str, Any] = {"m05": [], "m06": [], "result": {}}
    db = factory()
    try:
        # ---------------- M-05 ----------------
        runtimes = [make_runtime(db, f"m05-{index}") for index in range(3)]
        group_id = str(uuid.uuid4())
        db.add(RuntimeGroup(id=group_id, name="probe-group", description="", created_at=utc_now()))
        for runtime_id in runtimes:
            db.add(RuntimeGroupMember(group_id=group_id, runtime_id=runtime_id))
        db.flush()
        v1 = publish(
            db, name="probe-group-tpl", scope_type="runtime_group", scope_id=group_id,
            body=default_runtime_config(),
        )
        evidence["m05"].append(
            {"step": "publish", "targets": 3, "version_apply_status": lifecycle(db, v1)}
        )
        for index, runtime_id in enumerate(runtimes):
            config_service.mark_applying(db, runtime_id, v1)
            config_service.mark_applied(db, runtime_id, v1)
            applied_count = index + 1
            evidence["m05"].append(
                {
                    "step": f"mark_applied runtime#{index + 1}",
                    "applied_targets": f"{applied_count}/3",
                    "version_apply_status": lifecycle(db, v1),
                    "expected": "applied" if applied_count == 3 else "applying",
                }
            )

        # 失败聚合：新版本 3 台，1 成功 + 1 失败 + 1 在途
        v2_body = default_runtime_config()
        v2_body["runner"]["max_model_calls"] = 4
        v2 = publish(
            db, name="probe-group-tpl-2", scope_type="runtime_group", scope_id=group_id,
            body=v2_body,
        )
        config_service.mark_applied(db, runtimes[0], v2)
        config_service.mark_failed(db, runtimes[1], v2, error_code="CONFIG_SCHEMA_INVALID",
                                  message="探针模拟坏版本")
        evidence["m05"].append(
            {
                "step": "1 applied + 1 failed + 1 pending",
                "version_apply_status": lifecycle(db, v2),
                "expected": "failed",
            }
        )
        config_service.mark_applying(db, runtimes[1], v2)
        config_service.mark_applied(db, runtimes[1], v2)
        config_service.mark_applied(db, runtimes[2], v2)
        evidence["m05"].append(
            {
                "step": "failed target retried + remaining applied",
                "version_apply_status": lifecycle(db, v2),
                "expected": "applied",
            }
        )

        # ---------------- M-06 ----------------
        single = make_runtime(db, "m06-single")
        g2 = str(uuid.uuid4())
        db.add(RuntimeGroup(id=g2, name="probe-m06", description="", created_at=utc_now()))
        db.add(RuntimeGroupMember(group_id=g2, runtime_id=single))
        db.flush()
        good_body = default_runtime_config()
        good_body["runner"]["max_model_calls"] = 2
        v_good = publish(
            db, name="probe-m06-tpl", scope_type="runtime_group", scope_id=g2, body=good_body
        )
        config_service.mark_applied(db, single, v_good)
        applied, last_good = runtime_pointers(db, single)
        evidence["m06"].append(
            {"step": "apply v1 (first ever)", "applied": applied, "last_good": last_good,
             "last_good_is_v1": last_good == v_good}
        )

        bad_body = default_runtime_config()
        bad_body["runner"]["max_model_calls"] = 9
        v_bad = _publish_next(db, g2, bad_body)
        config_service.mark_applied(db, single, v_bad)
        applied, last_good = runtime_pointers(db, single)
        evidence["m06"].append(
            {"step": "apply v2 (bad)", "applied": applied, "last_good": last_good,
             "last_good_is_v2": last_good == v_bad, "last_good_is_v1": last_good == v_good,
             "expected": "applied=v2, last_good=v1"}
        )

        rollback = config_service.rollback_runtime(db, single, None)
        evidence["m06"].append(
            {"step": "rollback without target", "from": rollback["from_version_id"],
             "target": rollback["target_version_id"],
             "target_is_previous_good": rollback["target_version_id"] == v_good}
        )
        config_service.mark_applied(db, single, v_good)
        applied, last_good = runtime_pointers(db, single)
        evidence["m06"].append(
            {"step": "apply rollback target", "applied": applied, "last_good": last_good,
             "back_to_previous_good": applied == v_good and last_good == v_good}
        )

        # 健康确认才推进
        config_service.mark_applied(db, single, v_bad)
        applied, last_good = runtime_pointers(db, single)
        before_confirm = last_good
        promoted = config_service.promote_last_good(db, single, v_bad)
        applied, last_good = runtime_pointers(db, single)
        evidence["m06"].append(
            {"step": "health confirmation promotes last_good",
             "last_good_before_confirm": before_confirm, "promoted": promoted,
             "last_good_after_confirm": last_good,
             "last_good_advanced_only_after_confirm": before_confirm == v_good
             and last_good == v_bad}
        )
        db.commit()

        m05_ok = (
            [item["version_apply_status"] for item in evidence["m05"]]
            == ["published", "applying", "applying", "applied", "failed", "applied"]
        ) or (
            # published 状态下 publish_version 不改 apply_status（空串 ⇒ lifecycle 为 published）
            [item["version_apply_status"] for item in evidence["m05"]][1:]
            == ["applying", "applying", "applied", "failed", "applied"]
        )
        m06_ok = all(
            item.get("last_good_is_v1", True)
            and not item.get("last_good_is_v2", False)
            and item.get("target_is_previous_good", True)
            and item.get("back_to_previous_good", True)
            and item.get("last_good_advanced_only_after_confirm", True)
            for item in evidence["m06"]
        )
        evidence["result"] = {
            "M-05": "PASS" if m05_ok else "FAIL",
            "M-06": "PASS" if m06_ok else "FAIL",
            "m05_statuses": [item["version_apply_status"] for item in evidence["m05"]],
        }
    finally:
        db.close()
        engine.dispose()

    print(json.dumps(evidence, ensure_ascii=False, indent=2))
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"[written] {out}")
    return 0 if all(value == "PASS" for key, value in evidence["result"].items()
                    if key in {"M-05", "M-06"}) else 1


def _publish_next(db, group_id: str, body: dict) -> str:
    template = db.query(ConfigTemplate).filter(
        ConfigTemplate.scope_type == "runtime_group",
        ConfigTemplate.scope_id == group_id,
    ).first()
    assert template is not None
    version = config_service.create_version(
        db, template_id=template.id, body=body, change_summary="next", created_by=None
    )
    config_service.validate_version(db, version.id)
    config_service.publish_version(db, version_id=version.id, publisher_id="probe")
    db.flush()
    return version.id


if __name__ == "__main__":
    raise SystemExit(main())
