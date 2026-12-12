"""C-05：备份 / 恢复演练脚本（可重复执行，全本地，无外部依赖）。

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

v1.1：``--dialect postgres`` 走 PG 演练（设计 §5.6「恢复演练脚本增加
``--dialect postgres``」）：

``pg_dump --format=custom`` → ``pg_restore --list`` 校验 → 恢复到一个**全新的临时库**
→ 逐表行数 / alembic head 与备份时点比对 → DROP 两个临时库。源库与目标库都是演练
期间新建的临时库，**绝不触碰** ``FA_DATABASE_URL`` 指向的生产库。

用法
----
    # SQLite（过渡期）
    .venv/bin/python scripts/backup_restore_drill.py --workdir /tmp/fa-drill \
        --report docs/artifacts/backup_restore_drill.json

    # PostgreSQL（需要 pg_dump/pg_restore 与 createdb 权限）
    .venv/bin/python scripts/backup_restore_drill.py --dialect postgres \
        --pg-url "$FA_TEST_PG_URL" --report docs/evidence/v11_w3_4/pg_drill.json

生产演练时把 ``--workdir`` 指向真实数据卷的临时目录，并在维护窗内执行；
本脚本不会触碰 ``--database-url`` 指向的库（除非显式传 ``--in-place`` 的库路径）。
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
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
    import argparse

    from console.db.alembic_url import set_alembic_url

    # P2-3（①，v1.1 旅程缺陷 J5-5）：容器里 ``FA_DATABASE_URL`` 恒有值（指向生产库），而
    # ``console/migrations/env.py`` 的 URL 优先级是 `-x db_url` > ``FA_DATABASE_URL`` >
    # alembic.ini。只设 ini 占位值会被环境变量**静默覆盖** → 演练把迁移打到生产库
    # （head 已最新 → 空转），临时源库 0 表 → `relation "fa_users" does not exist`。
    # 与 ``scripts/migrate_and_bootstrap.py::alembic_config`` 同一修法：用 alembic 官方
    # ``cmd_opts`` 传 ``-x db_url``，演练目标库因此**只**由本函数参数决定。
    cfg = AlembicConfig(
        str(ROOT / "alembic.ini"),
        cmd_opts=argparse.Namespace(x=[f"db_url={database_url}"]),
    )
    cfg.set_main_option("script_location", str(ROOT / "console" / "migrations"))
    # W4-3c（W4-3b R1 A-3）：``Config.set_main_option`` 走 configparser 插值，URL 里的
    # 裸 ``%``（口令百分号编码、``options=-csearch_path%3D…``）会让 ``command.upgrade``
    # 抛 ``ValueError: invalid interpolation syntax``，且异常文本**含真实口令** ——
    # 演练脚本既跑不起来又泄漏凭据（R1 实测复现）。统一走公共转义实现。
    set_alembic_url(cfg, database_url)
    command.upgrade(cfg, "head")


# ======================================================================
# PostgreSQL 演练（--dialect postgres）
# ======================================================================


def _pg_admin_connect(pg_url: str):
    """用 DSN 里的凭据连到 ``postgres`` 维库（建/删临时库用）。"""
    import psycopg
    from sqlalchemy.engine import make_url

    url = make_url(pg_url)
    kwargs: dict[str, Any] = {
        "host": url.host,
        "port": url.port,
        "user": url.username,
        "password": url.password,
        "dbname": "postgres",
        "connect_timeout": 10,
    }
    sslmode = url.query.get("sslmode")
    if sslmode:
        kwargs["sslmode"] = str(sslmode)
    conn = psycopg.connect(**kwargs)
    conn.autocommit = True
    return conn


def _drop_database(cur, name: str) -> None:
    cur.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def run_postgres_drill(pg_url: str, *, workdir: Path, backup_dir: Path,
                       report_path: str) -> int:
    """PG 备份 → 校验 → 恢复到全新空库 → 行数/head 对账 → 清理临时库。"""
    from sqlalchemy.engine import make_url

    from console.db.backup import (
        DEFAULT_PG_DUMP,
        DEFAULT_PG_RESTORE,
        PG_DUMP_ENV,
        PG_RESTORE_ENV,
        create_postgres_backup,
        postgres_row_counts,
        restore_postgres_backup,
        verify_postgres_backup,
    )
    from console.db.dialect import create_db_engine, get_profile

    # P2-3（②，v1.1 旅程缺陷 J5-5）：部署侧把 ``FA_PG_DUMP_BIN``/``FA_PG_RESTORE_BIN``
    # 指向运维包装脚本（在 55 机 compose.servers.yml 里恒设置），包装脚本自己从
    # ``FA_DATABASE_URL`` 提取口令覆盖 ``PGPASSWORD`` —— 演练用 ``--pg-url`` 建临时库时
    # 它拿不到同一份口令（现场：unset FA_DATABASE_URL 后 `pg_dump: password authentication
    # failed for user "flashagent_owner"`），即「备份子进程 DSN 与 --pg-url 不一致」。
    # 演练要证明的是**原生** pg_dump/pg_restore 可用，因此在本进程内剥离这两个 override，
    # 子进程的命令与 PGPASSWORD 就只来自本次 --pg-url（与 Engine.url 同源、真口令）。
    stripped_overrides: list[str] = []
    for env_name in (PG_DUMP_ENV, PG_RESTORE_ENV):
        if os.environ.pop(env_name, None) is not None:
            stripped_overrides.append(env_name)

    checks: list[dict[str, Any]] = []

    def check(name: str, passed: bool, detail: Any = None) -> None:
        checks.append({"check": name, "passed": bool(passed), "detail": detail})
        print(f"[{'PASS' if passed else 'FAIL'}] {name}", flush=True)

    base = make_url(pg_url)
    # P2-3（②）：现场第二种失败是「--pg-url 不带口令、靠环境变量 PGPASSWORD 连库」——
    # psycopg/alembic 都能用 ambient ``PGPASSWORD`` 连上（迁移因此成功），但备份子进程的
    # env 会**剥掉所有 PG\* 变量**（``console.db.backup._pg_subprocess_env``，防止部署机
    # 环境串味），只按 URL 里的口令注入 —— URL 没口令 ⇒ 子进程没有 PGPASSWORD ⇒
    # `pg_dump: password authentication failed`。这里把 ambient 口令**折进** URL，
    # 让「建库 / 迁移 / 备份 / 恢复」四步共用同一份真口令（与 --pg-url 同源）。
    credential_source = "pg_url"
    if not base.password:
        ambient = os.environ.get("PGPASSWORD", "")
        if ambient:
            base = base.set(password=ambient)
            credential_source = "pg_url+PGPASSWORD"
    tag = uuid.uuid4().hex[:10]
    source_db = f"fa_drill_src_{tag}"
    target_db = f"fa_drill_dst_{tag}"
    source_url = base.set(database=source_db).render_as_string(hide_password=False)
    target_url = base.set(database=target_db).render_as_string(hide_password=False)
    report: dict[str, Any] = {
        "started_at": utc_now(),
        "workdir": str(workdir),
        "dialect": "postgresql",
        "source_database": source_db,
        "target_database": target_db,
        "credential_source": credential_source,
        "checks": checks,
    }
    created: list[str] = []
    admin = None
    try:
        admin = _pg_admin_connect(base.render_as_string(hide_password=False))
        with admin.cursor() as cur:
            for name in (source_db, target_db):
                cur.execute(f'CREATE DATABASE "{name}"')
                created.append(name)
        check("临时库创建成功（源库 + 空目标库）", len(created) == 2, created)
        report["native_binaries"] = {
            "stripped_overrides": stripped_overrides,
            "pg_dump": DEFAULT_PG_DUMP,
            "pg_restore": DEFAULT_PG_RESTORE,
            "dsn": {"host": base.host, "port": base.port, "user": base.username,
                    "sslmode": base.query.get("sslmode")},
        }
        check(
            "备份/恢复子进程用原生二进制，DSN/口令只来自 --pg-url（无部署 wrapper 抢占）",
            not os.environ.get(PG_DUMP_ENV) and not os.environ.get(PG_RESTORE_ENV),
            report["native_binaries"],
        )
        check(
            "凭据同源：建库/迁移/备份/恢复共用 --pg-url 的真口令（不落盘、不回显）",
            bool(base.password),
            {"credential_source": credential_source},
        )

        alembic_upgrade(source_url)
        engine = create_db_engine(source_url)
        profile = get_profile(engine)

        from console.db.base import create_session_factory

        # 造数据：直接走驱动 SQL（JSON 列显式 CAST 成 JSONB）。
        # 注意：**不用 bootstrap()** —— ORM 的 JSON 列仍是 Text（F2「ORM 双方言卡」），
        # 在 PG 上把 Text 写进 jsonb 列会被服务器拒绝（DatatypeMismatch）。本卡不越界
        # 改 ORM 映射，演练数据的写入因此显式带类型。
        now = utc_now()
        with engine.begin() as conn:
            for index in range(3):
                conn.exec_driver_sql(
                    "INSERT INTO fa_users (id, username, password_hash, status,"
                    " created_at, updated_at) VALUES (%s, %s, %s, 'active', %s, %s)",
                    (f"drill-user-{index}", f"drill-user-{index}", "x" * 60, now, now),
                )
            conn.exec_driver_sql(
                "INSERT INTO fa_roles (id, code, name, permissions_json, created_at)"
                " VALUES (%s, 'drill_role', '演练角色', CAST(%s AS JSONB), %s)",
                ("drill-role", '["audit:read"]', now),
            )
            conn.exec_driver_sql(
                "INSERT INTO fa_audit_events (id, actor_type, action, target_type, target_id,"
                " detail_json, outcome, created_at)"
                " VALUES (%s, 'system', 'w3_4.drill', 'user', 'drill-user-0',"
                " CAST(%s AS JSONB), 'success', %s)",
                ("drill-audit-0", "{}", now),
            )
        create_session_factory(engine)  # 冒烟：会话工厂能在 PG 上建出来

        health = profile.health(engine)
        report["health"] = health
        check("源库迁移到 head（alembic_head 非空）", bool(health.get("alembic_head")),
              health.get("alembic_head"))
        check("源库表数量 >= 36", int(health["table_count"]) >= 36, health["table_count"])

        capacity = profile.capacity(engine)
        report["capacity"] = capacity
        check("容量快照含库大小与表膨胀估算",
              bool(capacity) and capacity["database_bytes"] > 0
              and "dead_tuple_ratio" in capacity, capacity)

        # 备份前的「事实基线」：逐表行数 + head
        baseline_counts = postgres_row_counts(engine)
        baseline_head = profile.schema_version(engine)["alembic_head"]
        report["baseline"] = {"tables": len(baseline_counts),
                              "rows_total": sum(baseline_counts.values()),
                              "alembic_head": baseline_head,
                              "row_counts": baseline_counts}

        result = create_postgres_backup(engine, backup_dir, label="pg-drill")
        report["backup"] = {
            "id": result.id,
            "file_path": result.file_path,
            "size_bytes": result.size_bytes,
            "checksum": result.checksum,
            "dialect": result.dialect,
            "backup_format": result.backup_format,
            "server_version": result.server_version,
        }
        check("pg_dump -Fc 产物已生成", Path(result.file_path).exists(), result.file_path)
        check("备份元数据完整（dialect/format/server_version）",
              result.dialect == "postgresql" and result.backup_format == "custom"
              and bool(result.server_version), report["backup"])

        listing = verify_postgres_backup(result.file_path, expected_tables=len(baseline_counts))
        report["verify"] = listing
        check("pg_restore --list 校验通过且表数与源库一致",
              listing["integrity"] == "ok" and len(listing["tables"]) == len(baseline_counts),
              {"tables": len(listing["tables"]), "toc_entries": listing["toc_entries"]})

        # 备份之后制造变更：恢复后应回到备份时点（变更消失）
        with engine.begin() as conn:
            conn.exec_driver_sql(
                "INSERT INTO fa_users (id, username, password_hash, created_at, updated_at)"
                " VALUES ('drill-post-backup', 'post-backup-user', %s, %s, %s)",
                ("x" * 60, "2026-11-25T00:00:00Z", "2026-11-25T00:00:00Z"),
            )
        mutated = postgres_row_counts(engine)
        check("备份后变更已写入（用户数 +1）",
              mutated["fa_users"] == baseline_counts["fa_users"] + 1, mutated["fa_users"])

        restore = restore_postgres_backup(
            result.file_path, target_url, source_database=source_db
        )
        report["restore"] = {k: v for k, v in restore.items() if k != "tables"}
        check("pg_restore 恢复到全新空库成功", restore["integrity"] == "ok",
              restore["target_database"])
        check("恢复后表数量与源库一致",
              restore["table_count"] == len(baseline_counts), restore["table_count"])
        check("恢复后 alembic head 与备份时点一致",
              restore["alembic_head"] == baseline_head, restore["alembic_head"])

        restored_counts = postgres_row_counts(target_url)
        mismatch = {
            name: (baseline_counts.get(name), restored_counts.get(name))
            for name in set(baseline_counts) | set(restored_counts)
            if baseline_counts.get(name) != restored_counts.get(name)
        }
        report["restored_counts"] = restored_counts
        check("恢复后逐表行数与备份时点完全一致", not mismatch, mismatch or "all equal")
        check("备份后新增的用户不在恢复库里",
              restored_counts.get("fa_users", 0) == baseline_counts["fa_users"],
              restored_counts.get("fa_users"))
        engine.dispose()
    except Exception as exc:  # noqa: BLE001 - 演练脚本必须报告失败原因
        report["error"] = f"{type(exc).__name__}: {exc}"
        check("演练未抛异常", False, report["error"])
    finally:
        # 清理：无论成败都删掉临时库（避免在共享 PG 上留垃圾）
        dropped: list[str] = []
        try:
            if admin is None:
                admin = _pg_admin_connect(base.render_as_string(hide_password=False))
            for name in created:
                with admin.cursor() as cur:
                    _drop_database(cur, name)
                dropped.append(name)
        except Exception as exc:  # noqa: BLE001
            report["cleanup_error"] = f"{type(exc).__name__}: {exc}"
        finally:
            if admin is not None:
                admin.close()
        report["dropped_databases"] = dropped
        report["finished_at"] = utc_now()
        report["passed"] = bool(checks) and all(item["passed"] for item in checks)

    print(json.dumps({"passed": report["passed"], "dialect": "postgresql",
                      "rows_total": report.get("baseline", {}).get("rows_total")},
                     ensure_ascii=False), flush=True)
    if report_path:
        path = Path(report_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"报告已写入 {path}", flush=True)
    return 0 if report["passed"] else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="备份/恢复演练（PostgreSQL）")
    parser.add_argument("--workdir", default="", help="演练工作目录（默认系统临时目录）")
    parser.add_argument("--report", default="", help="JSON 报告输出路径")
    parser.add_argument("--keep", action="store_true", help="保留工作目录（默认保留，便于取证）")
    parser.add_argument(
        "--dialect", choices=("postgres",), default="postgres",
        help="演练方言：v1.1 W4-6 起只有 postgres（pg_dump/pg_restore；SQLite 已退役）",
    )
    parser.add_argument(
        "--pg-url", default="",
        help="PG 演练用的 DSN（默认取 FA_TEST_PG_URL / FA_DATABASE_URL；需 createdb 权限）",
    )
    args = parser.parse_args(argv)

    workdir = Path(args.workdir).expanduser() if args.workdir else Path(
        tempfile.mkdtemp(prefix="fa-backup-drill-")
    )
    workdir.mkdir(parents=True, exist_ok=True)
    backup_dir = workdir / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)

    if args.dialect == "postgres":
        pg_url = (args.pg_url or os.environ.get("FA_TEST_PG_URL", "")
                  or os.environ.get("FA_DATABASE_URL", "")).strip()
        if not pg_url:
            print("--dialect postgres 需要 --pg-url 或 FA_TEST_PG_URL/FA_DATABASE_URL",
                  file=sys.stderr, flush=True)
            return 2
        return run_postgres_drill(
            pg_url, workdir=workdir, backup_dir=backup_dir, report_path=args.report
        )

    print("v1.1 W4-6：SQLite 已退役，备份演练只支持 --dialect postgres", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
