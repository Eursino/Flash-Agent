"""声明式 ``Base`` + v1.0 兼容门面（**方言中立**）。

v1.1 D1=A（PostgreSQL 唯一发布目标）——W3-7 起本模块**不含任何 SQLite 专属符号**：

- 引擎、PRAGMA 基线、进程内写闸、``BEGIN IMMEDIATE``、busy_timeout、fsguard 调用、
  sqlite3 在线备份等 SQLite 专有逻辑，全部只存在于
  ``console/db/dialect/sqlite.py``（与其专属辅助模块）里，v1.1 收尾由 W4-6 整块删除；
- 本模块只保留：

1. :class:`Base`：所有 ``fa_`` 表的声明式基类（方言无关）；
2. :func:`create_db_engine`：委托 ``console.db.dialect`` registry（按 URL scheme 选择
   方言，未知方言 fail-closed）；
3. 方言中立的兼容门面：:func:`create_session_factory`、:func:`begin_immediate`、
   :func:`try_begin_immediate`、:func:`can_write_in_place`、
   :func:`lock_critical_section`、:func:`text_order`、:func:`session_scope`
   —— 每个都**只**委托 ``get_profile(...)``，业务调用点保持 0 方言判断。

业务代码（``console/api``、``console/services``、``console/control``、``runtime``）
禁止 import ``console.db.dialect.sqlite``；需要存储能力时只走本模块门面或
``console.db.dialect.get_profile(...)``（v1.1 W3-7 静态门禁：
``tests/test_pg_only_runtime.py``）。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from console.db.dialect import create_db_engine  # noqa: F401  (v1.0 兼容名)
from console.db.dialect import get_profile


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """v1.0 兼容门面：按**引擎方言**返回会话工厂（业务调用点无需判断方言）。

    - SQLite（仅过渡期回归方言）：``GatedSession``，进程内写闸 + ``BEGIN IMMEDIATE``，
      与 v1.0 ``console.db.dialect.sqlite.create_session_factory`` 逐字等价；
    - PostgreSQL（唯一发布目标）：普通 ``Session``，多写者由 MVCC/行锁保证，无写闸。

    W3-5 PG 全量矩阵暴露的真实缺口：应用装配与 ``console/api`` 全部经本模块拿会话
    工厂/写事务入口，若在这里硬绑 SQLite，PG 上第一次写就 ``BEGIN IMMEDIATE`` 语法
    错误。转发到 profile 后，业务层保持 0 方言判断（耦合审计 business_adapter 仍为 0）。
    """
    profile = get_profile(engine)
    return sessionmaker(
        bind=engine,
        expire_on_commit=False,
        autoflush=False,
        future=True,
        class_=profile.session_class(),
    )


def begin_immediate(session: Session) -> bool:
    """写事务入口（兼容门面）：委托会话所属方言 profile。

    SQLite → 取写闸 + ``BEGIN IMMEDIATE``（过渡期回归行为不变）；
    PG → no-op 返回 ``True``（「现在可以直接写」）。
    """
    return get_profile(session).begin_immediate(session)


def try_begin_immediate(session: Session, *, timeout: float = 0.25) -> bool:
    """尽力而为的写事务入口（兼容门面）：SQLite 抢闸，PG 恒 ``True``。"""
    return get_profile(session).try_begin_immediate(session, timeout=timeout)


def can_write_in_place(session: Session) -> bool:
    """**就地写**判定（兼容门面）：SQLite = 已持写闸；PG = 恒 ``True``。

    业务层用在「已在一个写事务里，是否还要另开第二个写连接」这种分叉上
    （W3-5b 类 1：PG 上另开连接会与调用方自己的行锁自锁）。
    """
    return get_profile(session).can_write_in_place(session)


def lock_critical_section(session: Session, *, key: str) -> bool:
    """跨进程临界区（兼容门面）：SQLite 写闸/``BEGIN IMMEDIATE``；PG advisory lock。"""
    return get_profile(session).lock_critical_section(session, key=key)


def text_order(target: object, column: object):
    """文本列跨方言一致排序键（兼容门面）：SQLite 原样；PG ``COLLATE "C"``。

    ``target`` 可以是 URL / Engine / Connection / Session（与 ``json_text`` 同口径）。
    """
    return get_profile(target).text_order(column)


@contextmanager
def session_scope(factory: sessionmaker[Session], *, write: bool = False) -> Iterator[Session]:
    """会话上下文（兼容门面）：``write=True`` 时按**会话方言**开写事务。

    SQLite → 写闸 + ``BEGIN IMMEDIATE``（与 ``dialect.sqlite.session_scope`` 逐字等价）；
    PG → 普通事务（``begin_immediate`` 为 no-op），绝不再发 ``BEGIN IMMEDIATE``。
    """
    session = factory()
    try:
        if write:
            begin_immediate(session)
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


class Base(DeclarativeBase):
    """所有 fa_ 表的声明式基类。"""
