"""W3-fix-R1 证据探针公共件（PG 环境装载 / 隔离 schema / 日志捕获 / 脱敏输出）。

纪律：本文件与全部探针输出**不得**包含口令字面量。所有落盘文本先经 :func:`mask`。
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import uuid
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config

SECRET_ENV = Path("/opt/data/projects/flash-agent/secret/pg.env")
EVIDENCE_DIR = Path("/opt/data/projects/flash-agent/docs/evidence/v11_w3_fix")
TREE = Path(os.environ.get("PROBE_TREE") or Path.cwd()).resolve()


# ------------------------------------------------------------------ 凭据/脱敏


def load_pg_env(path: Path = SECRET_ENV) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, raw = line.partition("=")
        values[key.strip()] = raw.strip().strip('"').strip("'")
    return values


def secrets() -> list[str]:
    env = load_pg_env()
    return [
        env[key]
        for key in ("PG_OWNER_PASSWORD", "PG_APP_PASSWORD", "PG_BACKUP_PASSWORD")
        if env.get(key)
    ]


def mask(text: Any) -> str:
    """把口令/用户名替换成占位符（落盘前必须调用）。"""
    out = str(text)
    env = load_pg_env()
    for key in ("PG_OWNER_PASSWORD", "PG_APP_PASSWORD", "PG_BACKUP_PASSWORD"):
        value = env.get(key)
        if value:
            out = out.replace(value, f"***REDACTED-{key}***")
    for key in ("PG_OWNER_USER", "PG_APP_USER", "PG_BACKUP_USER"):
        value = env.get(key)
        if value:
            out = re.sub(rf"(?<![\w.-]){re.escape(value)}(?=[:@/])", f"***{key}***", out)
    return out


def contains_secret(text: Any) -> bool:
    return any(value and value in str(text) for value in secrets())


# ------------------------------------------------------------------ PG 连接串


def admin_url() -> str:
    env = load_pg_env()
    return (
        f"postgresql+psycopg://{env['PG_OWNER_USER']}:{env['PG_OWNER_PASSWORD']}"
        f"@{env['PG_HOST']}:{env['PG_PORT']}/{env['PG_DATABASE']}?sslmode=disable"
    )


def schema_url(schema: str) -> str:
    """应用/迁移都用它：连接即 ``search_path=<schema>``（不碰 public）。"""
    return admin_url() + f"&options=-csearch_path%3D{schema}"


@contextlib.contextmanager
def isolated_schema(prefix: str = "w3fix"):
    """建一个隔离 schema（结束 DROP CASCADE）。"""
    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool

    name = f"{prefix}_{uuid.uuid4().hex[:10]}"
    admin = create_engine(admin_url(), poolclass=NullPool)
    try:
        with admin.begin() as conn:
            conn.exec_driver_sql(f'CREATE SCHEMA "{name}"')
        yield name
    finally:
        with admin.begin() as conn:
            conn.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{name}" CASCADE')
        admin.dispose()


def alembic_config(url: str) -> Config:
    cfg = Config(str(TREE / "alembic.ini"))
    cfg.set_main_option("script_location", str(TREE / "console" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    return cfg


def migrate(url: str, revision: str = "head") -> None:
    command.upgrade(alembic_config(url), revision)


# ------------------------------------------------------------------ 日志捕获


class _Collector(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:  # pragma: no cover - 直通
        self.messages.append(record.getMessage())


@contextlib.contextmanager
def capture_logger(name: str = "flashagent.console"):
    """挂 handler 到目标 logger 并临时修正 disabled/level/全局闸门。

    为什么不用 caplog：``console.migrations.env`` 的 ``fileConfig`` 会
    ``disable_existing_loggers``（迁移一跑 logger 就被 disable），全量套件下
    ``caplog.text`` 会是空串 —— 断言会空转。
    """
    logger = logging.getLogger(name)
    collector = _Collector()
    previous = (logger.disabled, logger.level, logging.root.manager.disable)
    logger.addHandler(collector)
    try:
        logger.disabled = False
        logger.setLevel(logging.DEBUG)
        logging.disable(logging.NOTSET)
        yield collector
    finally:
        logger.removeHandler(collector)
        logger.disabled = previous[0]
        logger.setLevel(previous[1])
        logging.disable(previous[2])


# ------------------------------------------------------------------ 输出


def write_json(name: str, payload: dict[str, Any]) -> Path:
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    target = EVIDENCE_DIR / name
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False)
    assert not contains_secret(text), f"{name} 命中口令字面量，拒绝落盘"
    target.write_text(text + "\n", encoding="utf-8")
    return target


def sqlite_temp_db(tmp: Path) -> str:
    return f"sqlite:///{tmp / 'probe.db'}"
