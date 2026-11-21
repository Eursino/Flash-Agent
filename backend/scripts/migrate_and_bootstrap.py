"""迁移 + 引导脚本（生产用一次性命令，不在应用启动时自动执行）。

用法：
    python scripts/migrate_and_bootstrap.py --database-url sqlite:////data/flash_agent_console.db \
        --admin-username admin --admin-password '从环境变量/密管注入'
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from alembic import command
from alembic.config import Config

ROOT = Path(__file__).resolve().parents[1]


def alembic_config(database_url: str) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "console" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", database_url)
    return cfg


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="执行 Alembic 迁移并初始化角色/管理员")
    parser.add_argument(
        "--database-url",
        default=os.environ.get("FA_DATABASE_URL", "sqlite:///./var/flash_agent_console.db"),
    )
    parser.add_argument("--admin-username", default=os.environ.get("FA_BOOTSTRAP_ADMIN_USERNAME"))
    parser.add_argument("--admin-password", default=os.environ.get("FA_BOOTSTRAP_ADMIN_PASSWORD"))
    parser.add_argument("--revision", default="head")
    args = parser.parse_args(argv)

    # 迁移前存储检测（复审 MINOR-05）：镜像默认 CMD 是 uvicorn，只有 compose 的
    # command 才走 entrypoint；`docker run <image>`、k8s manifest 或人工执行本脚本时
    # 此前没有任何"迁移前"保护 —— 迁移会先把库/WAL 写到网络盘，lifespan 才拦。
    # 这里复用同一守卫（FA_DB_FS_GUARD_ENABLED=0 仍是逃生阀）。
    from console.db.fsguard import StorageFilesystemError, assert_database_storage_local

    try:
        assert_database_storage_local(args.database_url)
    except StorageFilesystemError as exc:
        print(f"[fsguard] ERROR {exc}", file=sys.stderr)
        return 2

    if not args.admin_password:
        print("警告：未提供管理员口令，仅执行迁移与角色初始化", file=sys.stderr)

    cfg = alembic_config(args.database_url)
    command.upgrade(cfg, args.revision)

    from console.db.base import create_db_engine, create_session_factory
    from console.db.bootstrap import bootstrap

    engine = create_db_engine(args.database_url)
    factory = create_session_factory(engine)
    with factory() as session:
        report = bootstrap(
            session,
            admin_username=args.admin_username,
            admin_password=args.admin_password,
        )
        session.commit()
    print(
        f"迁移完成：roles_created={report.roles_created} "
        f"admin_created={report.admin_created} admin={report.admin_username}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
