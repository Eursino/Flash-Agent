"""Alembic ``Config`` 里 ``sqlalchemy.url`` 占位值的 ``%`` 转义（唯一实现）。

为什么需要转义
--------------
``alembic.config.Config.set_main_option()`` 写的是 configparser 的 ``[alembic]``
section，而 configparser 默认用 ``BasicInterpolation``：值里出现**裸 ``%``**（
口令的百分号编码 ``%25``、``options=-csearch_path%3D<schema>`` 之类）时，
``config.get_main_option("sqlalchemy.url")`` / ``command.upgrade()`` 解析 section
会抛

    ValueError: invalid interpolation syntax in '...' at position NNN

——这条异常文本**包含整条 URL（含真实口令）**，所以它既是功能缺陷（迁移跑不起来）
又是凭据泄漏面（口令进 stderr / CI 日志）。凡是要把 URL 写进 ``Config`` 的入口，
都必须先经过 :func:`escape_alembic_url`。

为什么转义是安全的
------------------
真正的连接 URL 由 ``-x db_url``（``scripts/migrate_and_bootstrap.py``）或
``FA_DATABASE_URL`` 环境变量原样交给 ``console/migrations/env.py``，**不经
configparser**；``console/db/dialect/postgres.py`` 自建引擎同理。因此这里的
``%%`` 只影响 ``alembic.ini`` 里的占位值，configparser 读回时会还原成原来的
``%``（见 ``tests/test_alembic_url_escape.py`` 的往返断言），不改动实际连接串。

使用约定
--------
不要再在各处手写 ``.replace("%", "%%")``：W4-3b 只修了主入口与 conftest 两处、
漏了 ``scripts/backup_restore_drill.py`` 与 ``tests/e2e/harness.py`` 两处旁路
（R1 A-3），本模块即为此抽取的公共实现。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - 仅类型检查期
    from alembic.config import Config


def escape_alembic_url(database_url: str) -> str:
    """把 URL 里的 ``%`` 转义成 ``%%``（configparser ``BasicInterpolation`` 口径）。

    >>> escape_alembic_url("postgresql+psycopg://u:Ab%2512@h/db?options=-csearch_path%3Ds")
    'postgresql+psycopg://u:Ab%%2512@h/db?options=-csearch_path%%3Ds'
    """
    return database_url.replace("%", "%%")


def set_alembic_url(cfg: "Config", database_url: str) -> None:
    """把连接 URL 作为 ``sqlalchemy.url`` 占位值写入 ``cfg``（已做 ``%`` 转义）。"""
    cfg.set_main_option("sqlalchemy.url", escape_alembic_url(database_url))
