"""v1.2 F1 W2-1 证据探针：真实 v1.0 库 → ``--upgrade-source`` 冻结链到 0016 → 约束行为。

步骤（全部真实执行，唯一写的是临时副本）：
1. 用归档的 v1.0 DDL（docs/sqlite_legacy/v1_0_baseline.sql）造存量源库；
2. 调 scripts/migrate_sqlite_to_pg.py --upgrade-source，冻结链 0001..0016 逐条升级副本；
3. 校验副本 head=0016、statements=7、user_version=16、integrity=ok；
4. 副本上验证 operation_type CHECK：provision/deprovision 可写、未知类型被拒；
5. 用迁移模块的 _SQLITE_DOWNGRADE 语句降级 → provision 被拒、config_apply 仍可写、
   既有行不丢；再用 _SQLITE_UPGRADE 升级回来 → provision 恢复可写。
"""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path("/opt/data/projects/flash-agent/backend/flash-agent-backend")
sys.path.insert(0, str(ROOT))

BASELINE = ROOT / "docs" / "sqlite_legacy" / "v1_0_baseline.sql"
TOOL_DIR = ROOT / "scripts"
sys.path.insert(0, str(TOOL_DIR))
import migrate_sqlite_to_pg as TOOL  # noqa: E402

import importlib  # noqa: E402

MODULE = importlib.import_module(
    "console.migrations.versions.0016_operation_type_provision"
)

NOW = "2026-01-01T00:00:00Z"
FAILURES: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    print(f"[{'PASS' if condition else 'FAIL'}] {name}{(' — ' + detail) if detail else ''}")
    if not condition:
        FAILURES.append(name)


def seed_v1_0(path: Path) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.executescript(BASELINE.read_text(encoding="utf-8"))
        connection.execute(
            "INSERT INTO fa_users (id, username, display_name, password_hash, status,"
            " created_at, updated_at) VALUES ('u-1','admin','管理员','x','active',?,?)",
            (NOW, NOW),
        )
        connection.execute(
            "INSERT INTO fa_runtimes (id, node_id, name, status, created_at, updated_at)"
            " VALUES ('rt-1', NULL, 'rt-1', 'online', ?, ?)",
            (NOW, NOW),
        )
        connection.execute(
            "INSERT INTO fa_operations (id, runtime_id, node_id, operation_type,"
            " idempotency_key, status, phase, requested_by, request_json, result_json,"
            " created_at) VALUES ('legacy-op','rt-1',NULL,'config_apply','legacy-k',"
            " 'queued','',NULL,'{}',NULL,?)",
            (NOW,),
        )
        connection.commit()
    finally:
        connection.close()


def try_insert(path: Path, operation_id: str, operation_type: str) -> str | None:
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "INSERT INTO fa_operations (id, runtime_id, node_id, operation_type,"
            " idempotency_key, status, phase, requested_by, request_json, result_json,"
            " created_at) VALUES (?, 'rt-1', NULL, ?, ?, 'queued', '', NULL, '{}', NULL, ?)",
            (operation_id, operation_type, f"k-{operation_id}", NOW),
        )
        connection.commit()
        return None
    except sqlite3.IntegrityError as exc:
        return str(exc)
    finally:
        connection.close()


def apply(path: Path, statements: tuple[str, ...]) -> None:
    connection = sqlite3.connect(path)
    try:
        for statement in statements:
            connection.execute(statement)
        connection.commit()
    finally:
        connection.close()


def rows(path: Path) -> list[tuple]:
    connection = sqlite3.connect(path)
    try:
        return connection.execute(
            "SELECT id, operation_type FROM fa_operations ORDER BY id"
        ).fetchall()
    finally:
        connection.close()


def indexes(path: Path) -> set[str]:
    connection = sqlite3.connect(path)
    try:
        return {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='fa_operations'"
            ).fetchall()
        }
    finally:
        connection.close()


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="w21_sqlite_"))
    source = workdir / "console.db"
    destination = workdir / "console.upgraded.db"
    report_path = workdir / "report.json"
    seed_v1_0(source)

    exit_code = TOOL.main(
        [
            "--source",
            f"sqlite:///{source}",
            "--upgrade-source",
            "--upgrade-destination",
            str(destination),
            "--report",
            str(report_path),
        ]
    )
    report = json.loads(report_path.read_text(encoding="utf-8")) if report_path.exists() else {}
    upgrade = report.get("upgrade_source", {})
    applied = upgrade.get("revisions_applied", [])
    print(json.dumps({"exit_code": exit_code, "applied": applied[-2:]}, ensure_ascii=False, indent=1))

    check("upgrade-source exit 0", exit_code == 0, str(exit_code))
    check(
        "destination head = 0016",
        upgrade.get("destination_head") == "0016_operation_type_provision",
        str(upgrade.get("destination_head")),
    )
    entry = next((item for item in applied if item["revision"] == "0016_operation_type_provision"), None)
    check("0016 applied with 7 statements", entry == {"revision": "0016_operation_type_provision", "statements": 7}, str(entry))
    check("integrity ok", upgrade.get("integrity") == "ok", str(upgrade.get("integrity")))
    check("foreign_key_violations = 0", upgrade.get("foreign_key_violations") == 0, str(upgrade.get("foreign_key_violations")))

    connection = sqlite3.connect(destination)
    try:
        user_version = connection.execute("PRAGMA user_version").fetchone()[0]
    finally:
        connection.close()
    check("user_version = 16", user_version == 16, str(user_version))
    check("legacy row preserved", rows(destination) == [("legacy-op", "config_apply")], str(rows(destination)))
    check(
        "indexes rebuilt",
        {"idx_operation_status", "idx_operation_runtime"} <= indexes(destination),
        str(sorted(indexes(destination))),
    )

    check("upgraded: provision accepted", try_insert(destination, "p-1", "provision") is None)
    check("upgraded: deprovision accepted", try_insert(destination, "p-2", "deprovision") is None)
    check("upgraded: unknown type rejected", try_insert(destination, "p-3", "bogus_type") is not None)

    # 降级往返（先清掉新类型行：旧 CHECK 无法容纳它们，属预期）
    connection = sqlite3.connect(destination)
    try:
        connection.execute("DELETE FROM fa_operations WHERE id IN ('p-1','p-2')")
        connection.commit()
    finally:
        connection.close()
    apply(destination, tuple(item.strip() for item in MODULE._SQLITE_DOWNGRADE))
    check("downgraded: legacy row preserved", rows(destination) == [("legacy-op", "config_apply")], str(rows(destination)))
    check("downgraded: provision rejected", try_insert(destination, "p-4", "provision") is not None)
    check("downgraded: config_apply accepted", try_insert(destination, "p-5", "config_apply") is None)
    check(
        "downgraded: indexes present",
        {"idx_operation_status", "idx_operation_runtime"} <= indexes(destination),
        str(sorted(indexes(destination))),
    )

    apply(destination, tuple(item.strip() for item in MODULE._SQLITE_UPGRADE))
    check("re-upgraded: provision accepted", try_insert(destination, "p-6", "provision") is None)
    check(
        "re-upgraded: all rows present",
        [row[1] for row in rows(destination)] == ["config_apply", "config_apply", "provision"],
        str(rows(destination)),
    )

    print(f"RESULT: {len(FAILURES)} failures")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    raise SystemExit(main())
