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

# DEF-012：本脚本以「直接执行」方式运行（entrypoint：`python scripts/migrate_and_bootstrap.py`），
# 此时 sys.path[0] 是 <repo>/scripts（镜像内 /app/scripts），**不含仓库根 / /app**，
# 之后任何 `from console.*` 都会 ModuleNotFoundError（旧版首次 import 在 alembic 之后，
# env.py 已把 console 灌进 sys.modules，所以长期未暴露；fsguard 提前到迁移之前即崩）。
# 这里显式插入 ROOT：优先级高于 Dockerfile ENV / 外部 PYTHONPATH，任何启动方式都生效。
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))



def alembic_config(database_url: str) -> Config:
    # MINOR-05（DEF-012 快审）：用 alembic 官方构造参数传 ``cmd_opts``，不再事后覆盖
    # 私有属性 ``cfg.cmd_opts``（那会丢弃调用方已有的 ``-x``，并让大版本升级变成隐性回归）。
    # env.py 的 URL 优先级是 `-x db_url` > FA_DATABASE_URL 环境变量 > alembic.ini。
    # 镜像里 FA_DATABASE_URL 恒有值（Dockerfile ENV），只设 ini 会被环境变量**静默覆盖**：
    # 迁移落到 env 指向的库、bootstrap 写 --database-url 指向的库 → "no such table: fa_roles"
    # （docker 复现人类命令 sqlite:////tmp/t.db 时实测命中）。显式 -x 让 CLI 参数真正优先。
    cfg = Config(
        str(ROOT / "alembic.ini"),
        cmd_opts=argparse.Namespace(x=[f"db_url={database_url}"]),
    )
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
    # v1.1 方言分流（W3-ep M-2）：守卫只对 SQLite 热库有意义。旧实现无条件调用：
    # PG DSN 会被判成「非 SQLite 方言」→ exit 2 → 即使 entrypoint 跳过了 fsguard，
    # 容器仍会在迁移这一步退出。PG 的连通性/版本/扩展/TLS/head 预检由 profile
    # verify_startup（uvicorn lifespan）fail-closed 承担，迁移脚本不重复该判定。
    from console.db.fsguard import StorageFilesystemError, assert_database_storage_local, is_sqlite_url

    if is_sqlite_url(args.database_url):
        try:
            assert_database_storage_local(args.database_url)
        except StorageFilesystemError as exc:
            print(f"[fsguard] ERROR {exc}", file=sys.stderr)
            return 2
    else:
        print(
            "[fsguard] SKIP 方言非 SQLite（热库存储守卫仅对 SQLite 生效）；"
            "PG 预检由启动期 profile.verify_startup fail-closed 承担",
            file=sys.stderr,
        )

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
