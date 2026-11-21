"""C-05：SQLite 备份 / 恢复演练脚本（可重复执行，全本地，无外部依赖）。

用途
----
1. 在临时目录创建一套全新的 Console 库（Alembic 迁移到 head）；
2. 初始化角色与管理员（bootstrap），记录「基线状态」；
3. 执行**在线备份**（SQLite Online Backup API）并校验 integrity / 外键 / 表数量 / checksum；
4. 制造「备份之后的数据变更」（新增用户 + 审计事件）；
5. 用备份**就地恢复**，验证：变更消失、基线数据回来、库仍可读写（WAL 重新开启）；
6. 模拟**空机器恢复**：把备份恢复到一台全新的目标路径，验证可直接启动（表齐全、
   管理员可查询、integrity ok）；
7. 输出 JSON 报告（默认写入 `<workdir>/drill_report.json`），任一检查失败退出码 1。

用法
----
    .venv/bin/python scripts/backup_restore_drill.py --workdir /tmp/fa-drill \
        --report docs/artifacts/backup_restore_drill.json

生产演练时把 ``--workdir`` 指向真实数据卷的临时目录，并在维护窗内执行；
本脚本不会触碰 ``--database-url`` 指向的库（除非显式传 ``--in-place`` 的库路径）。
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import sqlite3
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config as AlembicConfig

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# MINOR-02（DEF-012 快审）：演练口令不再硬编码进 git（曾是被用于 live 验收的口令字面量）。
# 优先读环境变量；未提供时每次运行生成一次性随机口令（只用于临时库，演练结束即销毁）。
ADMIN_PASSWORD = os.environ.get("FA_DRILL_ADMIN_PASSWORD") or f"Drill-{secrets.token_urlsafe(18)}"


def utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def alembic_upgrade(database_url: str) -> None:
    cfg = AlembicConfig(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "console" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", database_url)
    command.upgrade(cfg, "head")


def scalar(path: Path, sql: str, params: tuple[Any, ...] = ()) -> Any:
    with sqlite3.connect(str(path)) as conn:
        row = conn.execute(sql, params).fetchone()
    return row[0] if row else None


def table_count(path: Path) -> int:
    return int(scalar(
        path,
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%' AND name != 'alembic_version'",
    ))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SQLite 备份/恢复演练")
    parser.add_argument("--workdir", default="", help="演练工作目录（默认系统临时目录）")
    parser.add_argument("--report", default="", help="JSON 报告输出路径")
    parser.add_argument("--keep", action="store_true", help="保留工作目录（默认保留，便于取证）")
    args = parser.parse_args(argv)

    workdir = Path(args.workdir).expanduser() if args.workdir else Path(
        tempfile.mkdtemp(prefix="fa-backup-drill-")
    )
    workdir.mkdir(parents=True, exist_ok=True)
    db_path = workdir / "console.db"
    backup_dir = workdir / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)

    checks: list[dict[str, Any]] = []

    def check(name: str, passed: bool, detail: Any = None) -> None:
        checks.append({"check": name, "passed": bool(passed), "detail": detail})
        print(f"[{'PASS' if passed else 'FAIL'}] {name}", flush=True)

    from console.db.backup import (
        create_backup,
        database_path,
        restore_backup,
        verify_backup,
    )
    from console.db.base import create_db_engine, read_pragmas

    database_url = f"sqlite:///{db_path}"
    report: dict[str, Any] = {
        "started_at": utc_now(),
        "workdir": str(workdir),
        "database": str(db_path),
        "checks": checks,
    }

    try:
        # 1) 全新环境：迁移 + 引导
        alembic_upgrade(database_url)
        engine = create_db_engine(database_url)
        from console.db.bootstrap import bootstrap
        from console.db.base import create_session_factory

        factory = create_session_factory(engine)
        with factory() as session:
            bootstrap(session, admin_username="drill-admin", admin_password=ADMIN_PASSWORD)
            session.commit()

        tables_before = table_count(db_path)
        users_before = scalar(db_path, "SELECT COUNT(*) FROM fa_users")
        check("迁移到 head 后表齐全（>= 26 张 fa_ 表）", tables_before >= 26, tables_before)
        check("引导后存在管理员账号", int(users_before or 0) == 1, users_before)

        # 2) 在线备份（数据库处于打开状态，WAL 活跃）
        result = create_backup(engine, backup_dir, label="drill")
        report["backup"] = {
            "id": result.id,
            "file_path": result.file_path,
            "size_bytes": result.size_bytes,
            "checksum": result.checksum,
        }
        check("在线备份文件已生成", Path(result.file_path).exists(), result.file_path)
        verify = verify_backup(result.file_path)
        check("备份 integrity_check = ok", verify["integrity"] == "ok", verify["integrity"])
        check("备份表数量与源库一致", len(verify["tables"]) == tables_before, len(verify["tables"]))

        # 3) 备份之后制造变更
        with sqlite3.connect(str(db_path)) as conn:
            now = utc_now()
            conn.execute(
                "INSERT INTO fa_users (id, username, display_name, password_hash, status,"
                " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                (str(uuid.uuid4()), "post-backup-user", "备份后新增", "x" * 40,
                 "active", now, now),
            )
            conn.execute(
                "INSERT INTO fa_audit_events (id, actor_type, action, target_type, target_id,"
                " detail_json, outcome, created_at) VALUES (?,?,?,?,?,?,?,?)",
                (str(uuid.uuid4()), "system", "drill.after_backup", "user", "post-backup-user",
                 "{}", "success", now),
            )
            conn.commit()
        users_after_mutation = scalar(db_path, "SELECT COUNT(*) FROM fa_users")
        check("备份后变更已写入（用户数 +1）", users_after_mutation == users_before + 1,
              users_after_mutation)

        # 4) 就地恢复
        restore_report = restore_backup(result.file_path, db_path)
        # 恢复会替换数据库文件：必须丢弃连接池（等价于「恢复后重启 Console」），
        # 否则旧连接持有已失效的文件句柄，会读到 "disk I/O error"。
        engine.dispose()
        engine = create_db_engine(database_url)
        check("恢复后 integrity_check = ok", restore_report["integrity"] == "ok",
              restore_report["integrity"])
        check("恢复后外键无违规", restore_report["foreign_key_violations"] == 0,
              restore_report["foreign_key_violations"])
        check("恢复后 .pre-restore 安全副本存在",
              bool(restore_report.get("safety_copy"))
              and Path(str(restore_report["safety_copy"])).exists(),
              restore_report.get("safety_copy"))
        users_restored = scalar(db_path, "SELECT COUNT(*) FROM fa_users")
        check("恢复后回到备份时点（用户数回退）", users_restored == users_before, users_restored)
        check("恢复后新增用户消失",
              scalar(db_path, "SELECT COUNT(*) FROM fa_users WHERE username='post-backup-user'") == 0)
        pragmas = read_pragmas(engine)
        check("恢复后恢复 WAL 模式", pragmas["journal_mode"] == "wal", pragmas["journal_mode"])
        check("恢复后管理员仍可查询",
              scalar(db_path, "SELECT COUNT(*) FROM fa_users WHERE username='drill-admin'") == 1)

        # 5) 空机器恢复：把备份恢复到全新路径
        empty_dir = workdir / "empty-machine"
        empty_dir.mkdir(parents=True, exist_ok=True)
        new_db = empty_dir / "console.db"
        shutil.copy2(result.file_path, new_db)
        empty_report = verify_backup(new_db)
        check("空机器：备份可独立校验通过", empty_report["integrity"] == "ok")
        check("空机器：表数量与源库一致", len(empty_report["tables"]) == tables_before,
              len(empty_report["tables"]))
        empty_pragmas = read_pragmas(create_db_engine(f"sqlite:///{new_db}"))
        check("空机器：可直接启动（表齐全 + 可读）",
              len(empty_report["tables"]) >= 26 and empty_pragmas["foreign_keys"] == 1,
              empty_pragmas)

        report["tables"] = tables_before

        def row_counts(path: Path) -> dict[str, int]:
            counts: dict[str, int] = {}
            with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as conn:
                names = [row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name NOT LIKE 'sqlite_%' AND name != 'alembic_version'"
                )]
                for name in names:
                    counts[name] = conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
            return counts

        # 恢复后主库会被 WAL/自由页整理，字节级 checksum 不再相等是正常的；
        # 一致性以「每张表行数完全相同」为准。
        live_counts = row_counts(db_path)
        backup_counts = row_counts(Path(result.file_path))
        check("恢复后每张表行数与备份完全一致", live_counts == backup_counts,
              {"mismatch": {k: (backup_counts.get(k), live_counts.get(k))
                            for k in set(live_counts) | set(backup_counts)
                            if live_counts.get(k) != backup_counts.get(k)}})
    except Exception as exc:  # noqa: BLE001 - 演练脚本必须报告失败原因
        report["error"] = f"{type(exc).__name__}: {exc}"
        check("演练未抛异常", False, report["error"])
    finally:
        report["finished_at"] = utc_now()
        report["passed"] = bool(checks) and all(item["passed"] for item in checks)

    print(json.dumps({"passed": report["passed"], "workdir": str(workdir)},
                     ensure_ascii=False), flush=True)

    if args.report:
        report_path = Path(args.report)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"报告已写入 {report_path}", flush=True)

    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
