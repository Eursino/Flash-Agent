"""存储方言契约（v1.1 D1=A：PostgreSQL 唯一目标，SQLite 过渡期回归方言）。

规则
----
- 业务代码（``console/api``、``console/services``、``console/control``、``runtime``）
  **禁止**判断方言（``sqlite`` / ``postgresql`` 字面量、``PRAGMA``、``json_valid``、
  ``user_version``、``sqlite3`` 驱动类型）。需要存储能力时只能调用
  ``console.db.dialect.get_profile(...)`` 返回的 :class:`StorageProfile`。
- 方言实现只在 ``console/db/dialect/sqlite.py``（过渡期）与
  ``console/db/dialect/postgres.py``（W3-2 起）落地；registry 按 URL scheme 选择，
  未知方言 **fail-closed**。
- 契约方法是两方言行为等价的唯一边界：引擎创建 / 连接初始化 / 事务开启 /
  JSON 列类型 / upsert 表达式 / 备份 / 错误映射 / 版本追踪 / 容量预检 / 健康快照。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from sqlalchemy import Engine
from sqlalchemy.orm import Session
from sqlalchemy.sql import Insert
from sqlalchemy.sql.type_api import TypeEngine

#: 受支持的 SQLAlchemy URL scheme（PG 只接受带 psycopg 驱动的 ``postgresql+psycopg://``）。
SQLITE_SCHEME = "sqlite"
POSTGRESQL_SCHEME = "postgresql"
SUPPORTED_SCHEMES: tuple[str, ...] = (SQLITE_SCHEME, POSTGRESQL_SCHEME)

#: 会话内「本次请求已发生过写」标记键（``Session.info[WRITE_SEEN_KEY]``）。
#:
#: - SQLite profile（过渡期回归方言）在 ``GatedSession`` 执行写语句时置位，供
#:   ``console/api/deps.py`` 的「只读请求不得写库」诊断告警使用（C-02）；
#: - PG profile 从不置位：多写者由 MVCC/行锁保证，不存在「只读事务中途升级写锁」
#:   这一类问题，告警自然不触发。
#:
#: v1.1 W3-7：常量落在契约层，业务层（``console/api``）不再为了一个字符串
#: import 任何 ``dialect.sqlite`` 符号。
WRITE_SEEN_KEY = "fa_write_seen"


class DbErrorKind(str, Enum):
    """驱动异常归类（API 层据此映射 503/507，不判驱动类型）。

    - ``BUSY``：SQLite ``database is locked`` / PG ``53300 too_many_connections``；
    - ``DISK_FULL``：SQLite ``disk is full`` / PG ``53100``；
    - ``UNAVAILABLE``：PG ``57P03 cannot_connect_now``、连接失败；
    - ``CONFLICT_RETRY``：PG ``40001 serialization_failure`` / ``40P01 deadlock_detected``；
    - ``UNKNOWN``：未归类（按 500 处理，绝不静默重试）。
    """

    BUSY = "busy"
    DISK_FULL = "disk_full"
    UNAVAILABLE = "unavailable"
    CONFLICT_RETRY = "conflict_retry"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class DialectCapabilities:
    """方言能力位（启动日志/健康检查/迁移工具据此分支，业务层不看）。"""

    supports_write_gate: bool
    supports_begin_immediate: bool
    supports_user_version: bool
    supports_file_backup: bool
    supports_fs_guard: bool
    supports_advisory_locks: bool = False


@runtime_checkable
class StorageProfile(Protocol):
    """存储方言契约：两方言必须提供语义等价实现。

    过渡期 SQLite 实现在 ``dialect/sqlite.py``（行为与 v1.0 完全一致），
    PG 实现由 W3-2 填充；未知方言不注册（registry fail-closed）。
    """

    name: str
    capabilities: DialectCapabilities

    # ---- 引擎与连接 -------------------------------------------------------
    def create_engine(self, database_url: str, **kwargs: object) -> Engine:
        """按方言创建 Engine（含连接池与连接初始化）。"""
        ...

    def initialize_connection(self, engine: Engine) -> None:
        """挂连接级初始化（SQLite: PRAGMA；PG: ``SET statement_timeout`` 等）。"""
        ...

    def verify_startup(
        self,
        engine: Engine,
        *,
        database_url: str | None = None,
        fs_guard_enabled: bool | None = None,
    ) -> dict[str, object]:
        """启动预检（SQLite: 本地盘守卫；PG: 连通性/版本/扩展/TLS）。"""
        ...

    # ---- 会话与事务 -------------------------------------------------------
    def session_class(self) -> type[Session]:
        """会话类（SQLite: ``GatedSession``（写闸）；PG: 无写闸）。"""
        ...

    def begin_immediate(self, session: Session) -> bool:
        """写事务开启（SQLite: 进程内写闸 + ``BEGIN IMMEDIATE``；PG: no-op）。"""
        ...

    def try_begin_immediate(self, session: Session, *, timeout: float = 0.25) -> bool:
        """尽力开启写事务（可丢弃的审计写；PG 无闸直接执行）。"""
        ...

    def holds_write_gate(self, session: Session) -> bool:
        """本会话是否已处于受写闸保护的写事务里。"""
        ...

    def can_write_in_place(self, session: Session) -> bool:
        """**就地写**判定：同一会话直接写，而不是另开第二个写连接/短事务。

        - SQLite：等价于 :meth:`holds_write_gate`（只有持写闸的会话才能就地写；
          只读会话就地补写会中途升级写锁 → ``database is locked``）；
        - PG：恒 ``True``（单事务就地写是唯一正确形态 —— 调用方已持有行锁时再开
          第二个连接的写会**自锁**到 ``lock_timeout``，见 W3-5b 类 1 证据）。
        """
        ...

    def lock_critical_section(self, session: Session, *, key: str) -> bool:
        """把「读 → 判定 → 写」变成**跨进程临界区**（返回是否取得互斥）。

        - SQLite：写闸 + ``BEGIN IMMEDIATE``（单写者，跨进程互斥由文件锁保证）；
        - PG：事务级 advisory lock（``pg_advisory_xact_lock``，提交/回滚自动释放），
          用于守住「COUNT 上限」「唯一性」这类 count-then-insert 竞态。
        """
        ...

    def text_order(self, column: Any) -> Any:
        """文本列的**跨方言一致**排序键（字节序，而不是数据库 locale 排序）。

        SQLite 的 ``BINARY`` 与 PG 的 ``C`` collation 都是字节序；PG 默认 collation
        会按 locale 把 ``scripts/`` 排在 ``SKILL.md`` 前面，导致同一份数据在两个
        方言下返回不同的清单顺序。
        """
        ...

    # ---- 类型与语句 -------------------------------------------------------
    @property
    def json_type(self) -> TypeEngine[Any]:
        """JSON 列类型（SQLite: ``JSON`` → TEXT；PG: ``JSONB``）。"""
        ...

    def json_text(self, column: Any, *path: str) -> Any:
        """JSON 路径取值表达式（SQLite: ``json_extract``；PG: ``->`` / ``->>``）。"""
        ...

    def json_valid(self, column: Any) -> Any:
        """「列内容是可安全做路径取值的 JSON」判定（布尔表达式）。

        SQLite 列是 TEXT，脏文本会让 ``json_extract`` 抛错 → ``json_valid(col) = 1``；
        PG 列是 ``jsonb``，类型系统已保证合法 → 恒真。业务层用
        ``case((json_valid(col), json_text(col, ...)), else_=None)`` 表达
        「非 JSON 文本视为未知」，两个方言同一条语句。
        """
        ...

    def json_type_check(self, column: str, *, allow_array: bool = False) -> str:
        """JSON 列 CHECK 的方言渲染（SQLite: ``json_valid``；PG: ``jsonb_typeof``）。"""
        ...

    def greatest(self, *expressions: Any) -> Any:
        """逐行最大值（SQLite: 标量 ``max()``；PG: ``greatest()``）。"""
        ...

    def insert_statement(self, model: type[object]) -> Insert:
        """方言 insert 构造（upsert 的上游：``insert(...).on_conflict_do_update(...)``）。"""
        ...

    # ---- 备份 / 容量 ------------------------------------------------------
    def export_backup(self, engine: Engine, backup_dir: str | Path, *, label: str = "") -> Any:
        """导出一致性备份（SQLite: 在线备份 API；PG: ``pg_dump``）。"""
        ...

    def verify_backup(
        self, path: str | Path, *, expected_tables: int | None = None
    ) -> dict[str, object]:
        """校验备份产物（SQLite: integrity/foreign_key/表数；PG: ``pg_restore --list``）。"""
        ...

    def restore_backup(
        self, source: str | Path, target: str | Path, *, safety_copy: bool = True
    ) -> Any:
        """恢复备份到目标库（PG: ``pg_restore`` 到临时库）。"""
        ...

    def capacity(
        self, engine: Engine, *, min_free: int | None = None
    ) -> dict[str, object] | None:
        """空间/容量快照；无文件语义的方言返回 ``None`` 或数据库大小。"""
        ...

    def local_file_path(self, engine: Engine) -> Path | None:
        """文件级方言的库文件路径（用于同盘目录/备份大小推导）；非文件方言返回 ``None``。"""
        ...

    def assert_capacity(
        self, engine: Engine, *, extra_bytes: int = 0, min_free: int | None = None
    ) -> dict[str, object]:
        """写前空间预检；不足时抛 ``StorageFullError``（fail-closed）。"""
        ...

    # ---- 错误映射 / 版本 / 健康 -------------------------------------------
    def is_retryable(self, exc: BaseException) -> bool:
        """是否可**有界重试**（仅幂等语句；PG 40001/40P01，SQLite busy）。"""
        ...

    def map_db_error(self, exc: BaseException) -> DbErrorKind:
        """驱动异常 → :class:`DbErrorKind`（API 层据此 503/507/500）。"""
        ...

    def schema_version(self, engine: Engine) -> dict[str, object]:
        """版本追踪（SQLite: ``user_version``；PG: ``alembic_version``）。"""
        ...

    def health(self, engine: Engine) -> dict[str, object]:
        """``/ready`` 的 ``database`` 块（字段形状两方言兼容）。"""
        ...
