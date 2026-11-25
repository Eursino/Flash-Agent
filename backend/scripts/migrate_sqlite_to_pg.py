"""SQLite → PostgreSQL 存量数据迁移工具（v1.1 W4-1；设计 §7）。

用途
----
把 v1.0 的 SQLite 生产库（``FA_DATABASE_URL=sqlite:////data/flash_agent_console.db``）
**一次性**导入 v1.1 的 PostgreSQL 库（唯一发布目标）。工具只搬运数据，不改变产品
schema：PG 侧的表结构由 Alembic（``console/migrations``）建立。

阶段（与设计 §7.1 一一对应）
----------------------------
0) ``preflight``：先确认源库 ``-wal`` 已 checkpoint（``immutable=1`` 只读视图不会读
   ``-wal``，未合并的帧里有**已提交**行 → 静默丢行；非空即 fail-closed），再以
   ``mode=ro&immutable=1`` **只读**打开源库 → ``integrity_check`` /
   ``foreign_key_check`` / 逐表行数 / JSON 空串与非法值计数 / **JSON 形状 vs v1.1
   ``jsonb_typeof`` CHECK**（数组/对象，形状不符即 fail-closed 并给出清洗指引）/
   BLOB 字节数 / alembic head；
   同时判定目标库状态（空库 → 跑 Alembic 建表；已有表 → 判定 schema 是否匹配）。
1) ``schema``   ：目标库为 0 张 ``fa_`` 表时执行 ``alembic upgrade head``（``--no-schema`` 关闭）。
2) ``copy``     ：按**外键拓扑顺序**逐表搬运；**单表一个事务**（表内批量 INSERT，失败整表回滚），
   行数与内容指纹（``_migrate_run`` 元数据表）与数据在**同一事务**提交 →
   ``--resume`` 按「行数 + 源侧内容指纹 sha256」精确跳过已完成表（源库改过则该表重迁）。
3) ``sequences``：``setval(pg_get_serial_sequence(...))`` 对齐 IDENTITY（``fa_metric_samples.id``）。
4) ``verify``   ：7 项校验（见 :data:`VERIFY_CHECKS`），任一不过 → 退出码 1。

安全与保真
----------
- **Secret 密文原样搬家**：``fa_secrets.encrypted_value`` / ``nonce`` 以 ``bytea`` 直传
  （不经 base64、不解密）；本工具**不读取主密钥**，也不 import 任何加解密模块 ——
  迁移机上不需要主密钥。校验只比密文 sha256。
- 审计/配置版本 ``body_json``/``detail_json`` 走 ``jsonb``：JSON **语义逐字保留**
  （``jsonb`` 会规范化空白/键序，指纹因此按「按主键排序的规范化 JSON」计算，两侧等价）。
- 目标 URL 中的口令**永不打印**：所有回显走 ``shared.protocols.urls.redact_url(s)``。

用法
----
    # 演练：只看源库指纹与目标库状态，不写任何东西
    python scripts/migrate_sqlite_to_pg.py \
        --source sqlite:////data/flash_agent_console.db \
        --target "postgresql+psycopg://user:pass@host:5432/flashagent?sslmode=require" \
        --dry-run --report /tmp/migrate_dryrun.json

    # 正式迁移（可在任意时刻 Ctrl-C：已完成表带元数据提交，重跑自动续传）
    python scripts/migrate_sqlite_to_pg.py --source ... --target ... --resume

    # 迁移后独立复核 / 回退（清空目标库数据，保留 schema）
    python scripts/migrate_sqlite_to_pg.py --source ... --target ... --verify-only
    # --rollback 是破坏性操作：必须 --yes 二次确认；且目标库必须能证明是「本工具迁移过的库」
    # （_migrate_run 存在 + head == 代码 head）。只清数据不动 DDL，与「drop schema 重建」不同名不同义。
    python scripts/migrate_sqlite_to_pg.py --source ... --target ... --rollback --yes

    # 存量 v1.0/v1.0.0-GA 源库先升级到 head（只写副本，原库只读；v1.1 runtime 仍 PG-only）
    python scripts/migrate_sqlite_to_pg.py --source sqlite:////data/flash_agent_console.db \
        --upgrade-source
    # → 生成 /data/flash_agent_console.upgraded.db（= 冻结链 0001→0014 升级后的副本），
    #   再用 --source 指向副本迁移到 PG。

退出码：``0`` 全部通过；``1`` 校验失败或迁移出错；``2`` 参数/环境错误；
``3`` 故障注入（``--fail-after``）模拟的中断，用于 ``--resume`` 幂等演练。
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as _dt
import functools
import hashlib
import json
import re
import shutil
import sqlite3
import stat as stat_module
import sys
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import create_engine as sa_create_engine  # noqa: E402
from sqlalchemy import inspect as sa_inspect  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402
from sqlalchemy.exc import SQLAlchemyError  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

from shared.protocols.urls import redact_url, redact_urls  # noqa: E402

#: 迁移元数据表（只属于本工具，不进产品 schema；设计 §7.3）。
MIGRATION_META_TABLE = "_migrate_run"

#: 元数据表里的「源库 alembic head」列（早期版本没有它，见 ``PgTarget.ensure_metadata_source_head_column``）。
METADATA_SOURCE_HEAD_COLUMN = "source_head"

#: 冻结的 v1.0→0014 SQLite 迁移链（W4-6 退役前 @ ab559ab 逐 revision 抓取，见 README）。
#: 只被 ``--upgrade-source`` 使用；运行期（``deploy/entrypoint-console.sh``）仍是 PG-only。
FROZEN_UPGRADE_DIR = ROOT / "scripts" / "sqlite_upgrade"
FROZEN_UPGRADE_MANIFEST = FROZEN_UPGRADE_DIR / "manifest.json"
FROZEN_STMT_DELIMITER = "-- @@stmt"

#: 不搬运的表：SQLite 内部表 + Alembic 版本表（由目标库自己的 Alembic 维护）+ 本工具元数据。
SKIP_TABLES = frozenset({"alembic_version", "sqlite_sequence", MIGRATION_META_TABLE})

#: v1.1 里由**行级触发器**强制追加式（append-only）的表：``0004_m3_resources.py`` 的
#: ``trg_audit_no_delete`` / ``trg_audit_no_update`` 让 ``DELETE``（以及关键列 ``UPDATE``）
#: 直接 ``RAISE EXCEPTION``。这类表不能走「整表替换」（W4-1 R1 MINOR-4）：
#: 运维会看到裸的 ``audit events are append-only`` 而不知道下一步该做什么。
#: 运行期还会从目标库 ``pg_trigger`` 动态补全（见 :meth:`PgTarget.append_only_tables`）。
APPEND_ONLY_TABLES = frozenset({"fa_audit_events"})

#: PG 侧可排序（collatable）的文本类型：``ORDER BY`` 上钉死 ``COLLATE "C"``（逐字节），
#: 与 SQLite 的 ``COLLATE BINARY`` 等价。其余类型（int/uuid/bool/时间）两库原生序一致
#: —— ``uuid`` 在 PG 里按字节比较，v1.0 存的是小写十六进制文本，BINARY 序与之一致。
#: W4-1 R1 MINOR-1 / W4-6 R3 MINOR-3：两侧排序口径不一致会让 verify 的 zip 对齐假红。
PG_TEXT_UDTS = frozenset({"text", "varchar", "bpchar", "citext", "name"})

#: 把 WAL 合并回主库的语句（只对 ``--upgrade-source`` 自建的副本执行；源库永不走这里）。
#: 供 :func:`checkpoint_owned_copy` 执行、并出现在 fail-closed 文案里，保持单一来源。
WAL_CHECKPOINT_SQL = "PRAGMA wal_checkpoint(TRUNCATE)"

#: 7 项校验（顺序即报告顺序，缺一不可；设计 §7.2）。
VERIFY_CHECKS: tuple[str, ...] = (
    "row_counts",            # 1) 逐表行数逐一相等
    "content_fingerprint",   # 2) 每表内容指纹 sha256 + 抽样逐字段比对
    "pk_set_hash",           # 3) 主键集合哈希一致
    "secret_ciphertext",     # 4) Secret 密文/随机数逐行无损（只比 sha256）
    "alembic_head",          # 5) 源/目标 Alembic head 一致且等于代码 head
    "foreign_keys",          # 6) 两端外键无孤儿
    "business_invariants",   # 7) 业务不变量 + metric_samples 序列
)

#: 设计 §5.4：允许空串兜底成数组的 JSON 列（静态兜底；运行期以 ORM ``server_default='[]'``
#: 为准，见 :func:`array_json_columns`）；其余空串按对象 ``{}`` 兜底。
ARRAY_JSON_COLUMNS = frozenset(
    {
        ("fa_roles", "permissions_json"),
        ("fa_nodes", "capabilities_json"),
        ("fa_runtimes", "capabilities_json"),
        ("fa_runtime_groups", "members_json"),
        ("fa_canary_releases", "batches_json"),
        ("fa_skills", "labels_json"),
    }
)


@functools.lru_cache(maxsize=1)
def array_json_columns() -> frozenset[tuple[str, str]]:
    """数组型 JSON 列（``server_default='[]'``）：空串兜底成 ``[]`` 而不是 ``{}``。

    静态集合是兜底；能用 ORM 元数据时以元数据为准（新增数组列不必改这里）。
    """
    found = set(ARRAY_JSON_COLUMNS)
    try:
        from console.db.json import JSONText
        from console.db.models import Base
    except Exception:  # noqa: BLE001 - 纯脚本场景（无 ORM）时退回静态集合
        return frozenset(found)
    for table in Base.metadata.tables.values():
        for column in table.columns:
            if not isinstance(column.type, JSONText):
                continue
            default = column.server_default
            text = str(getattr(default, "arg", default)) if default is not None else ""
            if "[]" in text:
                found.add((table.name, column.name))
    return frozenset(found)


#: 指纹里需要「只比 sha256、绝不出明文」的表。
SECRET_TABLES = frozenset({"fa_secrets"})

_ISO = "%Y-%m-%dT%H:%M:%SZ"


class MigrationError(RuntimeError):
    """可预期的迁移失败（带中文可读文案；调用方转成退出码 1）。"""


class UsageError(RuntimeError):
    """参数 / 环境错误（退出码 2）。"""


class SimulatedCrash(RuntimeError):
    """故障注入（``--fail-after``）：模拟迁移中途进程被杀。"""


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime(_ISO)


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_json(value: Any) -> str:
    """规范化 JSON 文本（键排序、紧凑分隔符、不转义中文）——两侧指纹的唯一口径。"""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _cell_bytes(value: Any, *, is_json: bool) -> bytes:
    """行内单列值的规范化字节（长度前缀由 :func:`hash_row` 加，保证拼接无歧义）。"""
    if value is None:
        return b"N"
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        return b"B" + len(raw).to_bytes(8, "big") + raw
    if is_json:
        obj: Any = value
        if isinstance(obj, str):
            try:
                obj = json.loads(obj)
            except json.JSONDecodeError:
                return b"J!" + obj.encode("utf-8")
        return b"J" + canonical_json(obj).encode("utf-8")
    if isinstance(value, bool):
        return b"b1" if value else b"b0"
    if isinstance(value, float):
        # SQLite REAL / PG double precision 都是 IEEE-754 双精度；repr 是最短无损表示。
        return b"F" + repr(value).encode("ascii")
    if isinstance(value, int):
        return b"I" + str(value).encode("ascii")
    return b"S" + str(value).encode("utf-8")


def hash_row(cells: Sequence[tuple[Any, bool]]) -> bytes:
    """一行（列序固定）的规范化哈希输入。"""
    hasher = hashlib.sha256()
    for value, is_json in cells:
        payload = _cell_bytes(value, is_json=is_json)
        hasher.update(len(payload).to_bytes(8, "big"))
        hasher.update(payload)
    return hasher.digest()


class RowHasher:
    """逐行规范化指纹（copy 与 verify 共用同一口径）。

    ``allow_empty_json`` 打开时，源侧空串 JSON 按设计 §5.4 的兜底值参与指纹
    （``fa_roles.permissions_json`` 的 ``''`` 与目标侧的 ``'[]'`` 因此**等价**），
    这样「迁移时兜底映射」不会被 verify 误判成内容漂移；映射行数记在 preflight 报告里。
    """

    def __init__(
        self,
        table: str,
        columns: Sequence[str],
        json_columns: frozenset[str],
        *,
        allow_empty_json: bool,
    ) -> None:
        self.table = table
        self.columns = tuple(columns)
        self.json_columns = json_columns
        self.allow_empty_json = allow_empty_json

    def cell(self, column: str, value: Any) -> bytes:
        is_json = column in self.json_columns
        if is_json and self.allow_empty_json and isinstance(value, str) and value == "":
            value = "[]" if (self.table, column) in array_json_columns() else "{}"
        return _cell_bytes(value, is_json=is_json)

    def digest(self, row: Sequence[Any]) -> bytes:
        hasher = hashlib.sha256()
        for column, value in zip(self.columns, row):
            payload = self.cell(column, value)
            hasher.update(len(payload).to_bytes(8, "big"))
            hasher.update(payload)
        return hasher.digest()

    def differ(self, left: Sequence[Any], right: Sequence[Any]) -> list[str]:
        """返回内容不同的列名（只报列名，不回显值）。"""
        return [
            column
            for column, left_value, right_value in zip(self.columns, left, right)
            if self.cell(column, left_value) != self.cell(column, right_value)
        ]



_SQLITE_URL_RE = re.compile(r"^sqlite(?:\+(?:pysqlite|apsw))?://", re.IGNORECASE)


def sqlite_path_from_url(url: str) -> Path:
    """``sqlite:///rel.db`` / ``sqlite:////abs.db`` → 文件路径（不做任何写入）。"""
    if not _SQLITE_URL_RE.match(url.strip()):
        raise UsageError("--source 必须是 sqlite:/// 形式的 URL（源库为 v1.0 SQLite 历史库）")
    parsed = make_url(url)
    database = parsed.database or ""
    if not database or database == ":memory:":
        raise UsageError("--source 指向内存库或空路径：迁移工具只接受落盘的 SQLite 文件")
    path = Path(database).expanduser()
    if not path.is_absolute():
        path = (Path.cwd() / path).resolve()
    if not path.is_file():
        raise UsageError(f"--source 文件不存在：{path}")
    return path


def verify_sqlite_source(path: Path) -> dict[str, Any]:
    """只读校验源 SQLite 库：``integrity_check`` / ``foreign_key_check`` / 表清单。

    v1.1 W4-6：SQLite 运行时方言退役后，本工具是**唯一**保留 SQLite 能力的入口
    （存量数据迁移必需）。连接串是 ``file:...?mode=ro&immutable=1``：不加锁、不建
    ``-wal``/``-shm``、不改 mtime —— 生产库在迁移窗口里仍然只读（W4-1 R1 MINOR-2：
    旧实现只带 ``mode=ro``，打开 WAL 库会创建 ``-shm``，只读挂载/0500 目录下直接失败）。
    前提是 ``-wal`` 已 checkpoint：调用方（:class:`SqliteSource` / ``_run`` /
    ``_run_upgrade_source``）先过 :func:`assert_wal_checkpointed` 才允许走到这里。
    失败抛 :class:`MigrationError`。
    """
    if not path.exists():
        raise MigrationError(f"源库文件不存在：{path}")
    quoted = urllib.parse.quote(str(path))
    try:
        with sqlite3.connect(f"file:{quoted}?mode=ro&immutable=1", uri=True) as conn:
            integrity = conn.execute("PRAGMA integrity_check").fetchone()
            if not integrity or integrity[0] != "ok":
                # 文案不重复规则 token（审计里 ``integrity_check`` 是 API 命中项）
                raise MigrationError(f"源库完整性校验失败: {integrity}")
            violations = conn.execute("PRAGMA foreign_key_check").fetchall()
            tables = [
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name NOT LIKE 'sqlite_%' AND name != 'alembic_version' ORDER BY name"
                )
            ]
    except sqlite3.Error as exc:
        raise MigrationError(f"源库只读校验失败: {exc}") from exc
    return {
        "integrity": "ok",
        "foreign_key_violations": len(violations),
        "tables": tables,
        "read_mode": "mode=ro&immutable=1",
    }


# ---------------------------------------------------------------------------
# WAL 完整性闸门（W4-6 R2 M-1：静默丢已提交行）
# ---------------------------------------------------------------------------


def _sidecar_bytes(path: Path, *, label: str) -> int:
    """``-wal``/``-shm`` 的字节数；**无法确认**时 fail-closed（W4-6 R3 MINOR-2）。

    ``Path.is_file()`` 在 ``EACCES`` / 悬空符号链接 / 同名目录时都返回 ``False``
    且**不抛错**，旧实现于是把「读不到」当成「0 字节 = 安全」—— 与闸门声明方向相反。
    闸门的语义是「确认没有未合并的已提交帧」，确认不了就必须停下。
    """
    try:
        info = path.stat()
    except FileNotFoundError:
        if path.is_symlink():  # 悬空符号链接：存在但 stat 不到 → 无法确认
            raise MigrationError(
                f"无法确认源库 {label} 状态（{path} 是悬空符号链接）：拒绝在未知状态下继续"
            ) from None
        return 0
    except OSError as exc:
        raise MigrationError(
            f"无法确认源库 {label} 状态（{path}：{exc}）："
            "拒绝在未知状态下继续（把「读不到」当成 0 字节会漏掉未 checkpoint 的已提交帧）"
        ) from exc
    if not stat_module.S_ISREG(info.st_mode):
        raise MigrationError(
            f"源库 {label} 不是普通文件（{path}）：拒绝在未知状态下继续"
        )
    return int(info.st_size)


def wal_files(path: Path) -> dict[str, Any]:
    """SQLite 库的 WAL 侧文件状态（``-wal`` 帧文件 / ``-shm`` 共享索引）。

    背景：本工具的只读通道是 ``mode=ro&immutable=1``（不加锁、不建 WAL、不改 mtime），
    而 ``immutable=1`` 的语义是「文件不会变化」—— SQLite 因此**不读** ``-wal``；
    ``shutil.copy2`` 也只复制主库文件。两者叠加 → 源库 WAL 未 checkpoint 时，迁移读到
    一份**陈旧快照**，``verify`` 却全绿（R2 M-1：已提交行被静默丢掉）。所以任何复制/
    读取之前，先把 WAL 状态摆到台面上。

    侧文件状态**读不到就是异常**（不是 0 字节）：见 :func:`_sidecar_bytes`。
    """
    wal = path.with_name(path.name + "-wal")
    shm = path.with_name(path.name + "-shm")
    return {
        "wal_path": str(wal),
        "wal_bytes": _sidecar_bytes(wal, label="-wal"),
        "shm_path": str(shm),
        "shm_bytes": _sidecar_bytes(shm, label="-shm"),
    }


def assert_wal_checkpointed(path: Path, *, purpose: str) -> dict[str, Any]:
    """fail-closed：``-wal`` 非空（还有未 checkpoint 的帧）时拒绝复制/读取。

    判定口径：只把 ``-wal`` **有字节**视为危险（里面有已提交但没回主库的事务）。
    ``-shm`` 单独存在是良性的（WAL 模式库只要还有连接打开就有约 32 KiB 索引，
    帧全部 checkpoint 后 ``-wal`` 为 0 字节），但它会写进报告供运维判断。

    为什么不是「复制时连同 -wal 一起拷」：``-wal`` 与主库的一致性由 SQLite 在打开时
    恢复，裸文件复制（哪怕带 ``-wal``/``-shm``）在并发写入下没有一致性保证；用
    ``sqlite3.Connection.backup()`` 生成快照虽然可选，但会把「只读源库」这条硬约束
    放宽成「源库目录必须可写 shm」。这里选 fail-closed，运维动作明确、结果可复现。
    """
    state = wal_files(path)
    state["purpose"] = purpose
    if state["wal_bytes"]:
        raise MigrationError(
            f"源库存在未 checkpoint 的 WAL（{state['wal_path']} = {state['wal_bytes']} 字节）："
            "以 immutable 只读 / 文件复制方式得到的快照读不到这些**已提交**行，"
            "迁移会在此前提下静默丢行（verify 仍全绿）。"
            "请先停掉 console（或断开所有 SQLite 连接），再对源库执行 "
            f"sqlite3 {path} \"{WAL_CHECKPOINT_SQL};\", "
            f"确认 {state['wal_path']} 为空（或不存在）后重跑（{purpose}）。"
        )
    return state


def checkpoint_owned_copy(path: Path) -> dict[str, Any]:
    """把**副本**（``--upgrade-source`` 自建、允许写）的 WAL 合并回主文件。

    源库永远不经过这里：副本沿冻结链写入后可能留下 ``-wal``（源库若是 WAL 模式，
    副本会继承同一 ``journal_mode``），而后续读取走 immutable 视图 —— 不 checkpoint
    就会读到陈旧 head/缺行。写完即合并，并确认没有残留帧。
    """
    try:
        with readwrite_sqlite_engine(path) as engine:
            with engine.connect().execution_options(
                isolation_level="AUTOCOMMIT"
            ) as connection:
                connection.exec_driver_sql(WAL_CHECKPOINT_SQL)
    except SQLAlchemyError as exc:
        raise MigrationError(f"副本 WAL checkpoint 失败：{exc}") from exc
    state = wal_files(path)
    if state["wal_bytes"]:
        raise MigrationError(
            f"副本仍有未 checkpoint 的 WAL（{state['wal_path']} = {state['wal_bytes']} 字节）："
            "拒绝以只读快照继续读副本"
        )
    return state


def validate_target_url(url: str) -> Any:
    raw = (url or "").strip()
    if not raw:
        raise UsageError("--target 不能为空（需 postgresql+psycopg://... URL）")
    try:
        parsed = make_url(raw)
    except Exception as exc:  # noqa: BLE001 - 畸形 URL 一律 fail-closed，且不回显内容
        raise UsageError("--target 无法解析为合法数据库 URL（内容不回显）") from exc
    if parsed.get_backend_name().lower() != "postgresql":
        raise UsageError(
            f"--target 的方言 {parsed.get_backend_name()!r} 不受支持："
            "v1.1 唯一目标库是 PostgreSQL（postgresql+psycopg://...）"
        )
    if parsed.drivername != "postgresql+psycopg":
        raise UsageError(
            f"--target 驱动 {parsed.drivername!r} 不受支持：请使用 postgresql+psycopg://"
            "（psycopg 3，与 console/db/dialect/postgres.py 一致）"
        )
    return parsed


def pg_connect_kwargs(parsed: Any) -> dict[str, Any]:
    """SQLAlchemy URL → ``psycopg.connect`` 关键字（只透传已知 libpq 参数，不回显口令）。"""
    query = {str(key): str(value) for key, value in parsed.query.items()}
    kwargs: dict[str, Any] = {
        "host": parsed.host or "localhost",
        "port": int(parsed.port or 5432),
        "user": parsed.username,
        "password": parsed.password,
        "dbname": parsed.database or "flashagent",
        "connect_timeout": int(query.pop("connect_timeout", 10)),
        "application_name": "fa-migrate-sqlite-to-pg",
    }
    for key in ("sslmode", "options", "target_session_attrs", "channel_binding"):
        if key in query:
            kwargs[key] = query.pop(key)
    return kwargs


def code_alembic_head() -> str:
    """代码侧（``console/migrations``）的 head —— 目标库必须停在这里。"""
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "console" / "migrations"))
    head = ScriptDirectory.from_config(config).get_current_head()
    if not head:
        raise MigrationError("无法解析 Alembic head（console/migrations 不可读）")
    return head


def model_json_columns() -> frozenset[tuple[str, str]]:
    """ORM 里声明为 ``JSONText`` 的列（= v1.0 的 TEXT+json_valid → v1.1 的 jsonb）。

    用模型元数据而不是目标库内省，``--dry-run``（目标库还没建表）也能给出 JSON 列清单。
    """
    from console.db.json import JSONText
    from console.db.models import Base

    columns: set[tuple[str, str]] = set()
    for table in Base.metadata.tables.values():
        for column in table.columns:
            if isinstance(column.type, JSONText):
                columns.add((table.name, column.name))
    return frozenset(columns)


# ---------------------------------------------------------------------------
# 源库（SQLite，只读）
# ---------------------------------------------------------------------------


class SqliteSource:
    """只读 SQLite 源。

    1. 连接串是 ``file:<path>?mode=ro&immutable=1&uri=true``：不加锁、不写 WAL、
       不改 mtime（设计 §7.1 第 0 步）—— 生产库在迁移窗口里仍是**只读**的；
       ``immutable=1`` 的前提是「文件不会变化」，因此构造时先过
       :func:`assert_wal_checkpointed`：``-wal`` 里若有未 checkpoint 的帧，只读视图会
       读到陈旧快照（R2 M-1 静默丢行），此时 fail-closed 而不是静默继续；
    2. 结构内省走 SQLAlchemy ``inspect()``，``integrity_check`` / ``foreign_key_check``
       由本工具自带的 :meth:`verify_sqlite_source`（``mode=ro`` 只读连接）执行
       —— W4-6 退役了 ``console.db.dialect.sqlite_backup``，本工具**不再**依赖任何
       运行时方言模块。这样本工具**不需要**自己拼 SQLite 专有语句以外的耦合逻辑
       （v1.1 耦合审计里 scripts 也计 product 影响面，见
       ``scripts/audit/audit_sqlite_coupling.py``）。
    """

    def __init__(self, url: str) -> None:
        self.url = url
        self.path = sqlite_path_from_url(url)
        self.wal_state = assert_wal_checkpointed(self.path, purpose="只读打开源库")
        quoted = urllib.parse.quote(str(self.path))
        self._engine = sa_create_engine(
            f"sqlite:///file:{quoted}?mode=ro&immutable=1&uri=true", poolclass=NullPool
        )
        self._inspector = sa_inspect(self._engine)
        self._integrity: dict[str, Any] | None = None

    def close(self) -> None:
        self._engine.dispose()

    def __enter__(self) -> SqliteSource:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- 结构 -----------------------------------------------------------
    def query(self, sql: str, params: Sequence[Any] = ()) -> list[tuple]:
        """只读查询（参数化；调用方只传本工具内部常量 SQL）。"""
        with self._engine.connect() as conn:
            return [tuple(row) for row in conn.exec_driver_sql(sql, tuple(params)).fetchall()]

    def table_names(self) -> list[str]:
        return [name for name in self._inspector.get_table_names() if name not in SKIP_TABLES]

    def columns_of(self, table: str) -> tuple[str, ...]:
        return tuple(column["name"] for column in self._inspector.get_columns(table))

    def primary_key_of(self, table: str) -> tuple[str, ...]:
        constraint = self._inspector.get_pk_constraint(table) or {}
        return tuple(constraint.get("constrained_columns") or ())

    def foreign_keys(self) -> list[tuple[str, str, str, str]]:
        """``(child, parent, child_column, parent_column)``，仅表间外键。"""
        edges: list[tuple[str, str, str, str]] = []
        for table in self.table_names():
            for foreign_key in self._inspector.get_foreign_keys(table):
                parent = foreign_key.get("referred_table")
                child_columns = foreign_key.get("constrained_columns") or []
                parent_columns = foreign_key.get("referred_columns") or []
                if not parent or parent == table or not child_columns or not parent_columns:
                    continue
                edges.append((table, str(parent), str(child_columns[0]), str(parent_columns[0])))
        return edges

    # -- 体检（设计 §7.1 第 0 步） ---------------------------------------
    def integrity_report(self) -> dict[str, Any]:
        """``integrity_check`` + ``foreign_key_check`` + 表清单（本工具自带只读实现）。"""
        if self._integrity is None:
            try:
                self._integrity = dict(verify_sqlite_source(self.path))
            except MigrationError as exc:
                self._integrity = {
                    "integrity": f"failed: {exc}",
                    "foreign_key_violations": -1,
                    "tables": [],
                }
        return self._integrity

    def alembic_head(self) -> str | None:
        try:
            rows = self.query("SELECT version_num FROM alembic_version")
        except SQLAlchemyError:
            return None
        return str(rows[0][0]) if rows else None

    def count_rows(self, table: str) -> int:
        return int(self.query(f'SELECT COUNT(*) FROM "{table}"')[0][0])

    # -- 数据 -----------------------------------------------------------
    @staticmethod
    def order_by_sql(pk: Sequence[str]) -> str:
        """PK 排序表达式：**显式逐字节序**（``COLLATE BINARY``）。

        SQLite 默认就是 BINARY，但列可能声明 ``COLLATE NOCASE``（v1.0 手工建表/早期
        迁移可能如此），默认序会变成大小写无关 —— 与 PG 侧 ``COLLATE "C"`` 错位，
        verify 的逐行 zip 对齐就会假红（W4-1 R1 MINOR-1 / W4-6 R3 MINOR-3）。
        """
        return ", ".join(f'"{column}" COLLATE BINARY' for column in pk)

    def iter_rows(self, table: str, columns: Sequence[str], pk: Sequence[str]) -> Iterator[tuple]:
        column_sql = ", ".join(f'"{column}"' for column in columns)
        with self._engine.connect() as conn:
            result = conn.exec_driver_sql(
                f'SELECT {column_sql} FROM "{table}" ORDER BY {self.order_by_sql(pk)}'
            ).yield_per(1000)
            for row in result:
                yield tuple(row)

    def fetch_by_pk(
        self, table: str, columns: Sequence[str], pk: Sequence[str], key: Sequence[Any]
    ) -> list[tuple]:
        column_sql = ", ".join(f'"{column}"' for column in columns)
        where_sql = " AND ".join(f'"{column}" = ?' for column in pk)
        with self._engine.connect() as conn:
            rows = conn.exec_driver_sql(
                f'SELECT {column_sql} FROM "{table}" WHERE {where_sql}', tuple(key)
            ).fetchall()
        return [tuple(row) for row in rows]

    def pk_hashes(self, table: str, pk: Sequence[str]) -> str:
        """主键集合哈希（按主键**逐字节**升序遍历，逐行规范化后串联再 sha256）。

        两侧排序口径由 :meth:`iter_rows` 统一（SQLite ``COLLATE BINARY`` ↔ PG
        ``COLLATE "C"``），因此同一个多重集在两库得到同一哈希。
        """
        hasher = hashlib.sha256()
        for row in self.iter_rows(table, pk, pk):
            hasher.update(hash_row([(value, False) for value in row]))
        return hasher.hexdigest()


# ---------------------------------------------------------------------------
# 目标库（PostgreSQL）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TargetColumn:
    name: str
    data_type: str
    udt_name: str
    nullable: bool
    is_identity: bool
    identity_generation: str | None
    column_default: str | None


class PgTarget:
    """PostgreSQL 目标库。所有写入都显式事务化（单表一事务）。"""

    def __init__(self, url: str) -> None:
        self.url = url
        self.parsed = validate_target_url(url)
        import psycopg

        self.connection = psycopg.connect(**pg_connect_kwargs(self.parsed))
        with self.connection.cursor() as cur:
            cur.execute("SELECT current_schema(), version()")
            schema, version = cur.fetchone()
            self.schema = schema
            self.server_version = str(version).strip()
        self.connection.commit()
        self._columns_cache: dict[str, list[TargetColumn]] = {}
        # W4-1h R1 MINOR：旧版工具建的 ``_migrate_run`` 没有 ``source_head`` 列。
        # 首次需要读/写元数据时自举补列（幂等）；成功后置位避免反复内省。
        self._metadata_source_head_ready = False

    def close(self) -> None:
        try:
            self.connection.close()
        except Exception:  # noqa: BLE001 - 关闭失败不影响结论
            pass

    def __enter__(self) -> PgTarget:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- 内省 -----------------------------------------------------------
    def tables(self) -> list[str]:
        with self.connection.cursor() as cur:
            cur.execute(
                "SELECT table_name FROM information_schema.tables"
                " WHERE table_schema = %s AND table_type = 'BASE TABLE' ORDER BY table_name",
                (self.schema,),
            )
            return [row[0] for row in cur.fetchall()]

    def columns_of(self, table: str) -> list[TargetColumn]:
        cached = self._columns_cache.get(table)
        if cached is not None:
            return cached
        with self.connection.cursor() as cur:
            cur.execute(
                "SELECT column_name, data_type, udt_name, is_nullable, is_identity,"
                " identity_generation, column_default FROM information_schema.columns"
                " WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position",
                (self.schema, table),
            )
            columns = [
                TargetColumn(
                    name=row[0],
                    data_type=row[1],
                    udt_name=row[2],
                    nullable=row[3] == "YES",
                    is_identity=row[4] == "YES",
                    identity_generation=row[5],
                    column_default=row[6],
                )
                for row in cur.fetchall()
            ]
        self._columns_cache[table] = columns
        return columns

    def primary_key(self, table: str) -> tuple[str, ...]:
        with self.connection.cursor() as cur:
            cur.execute(
                "SELECT a.attname FROM pg_index i"
                " JOIN pg_class c ON c.oid = i.indrelid"
                " JOIN pg_namespace n ON n.oid = c.relnamespace"
                " JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = ANY(i.indkey)"
                " WHERE i.indisprimary AND c.relname = %s AND n.nspname = %s"
                " ORDER BY array_position(i.indkey, a.attnum)",
                (table, self.schema),
            )
            return tuple(row[0] for row in cur.fetchall())

    def foreign_keys(self) -> list[dict[str, Any]]:
        """目标库单/复合外键（列按约束内顺序）。"""
        sql = (
            "SELECT con.conname, child.relname, parent.relname,"
            " array_agg(a.attname ORDER BY ord.ord), array_agg(pa.attname ORDER BY ord.ord)"
            " FROM pg_constraint con"
            " JOIN pg_class child ON child.oid = con.conrelid"
            " JOIN pg_class parent ON parent.oid = con.confrelid"
            " JOIN pg_namespace n ON n.oid = child.relnamespace"
            " CROSS JOIN LATERAL generate_subscripts(con.conkey, 1) AS ord(ord)"
            " JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = con.conkey[ord.ord]"
            " JOIN pg_attribute pa ON pa.attrelid = con.confrelid"
            "   AND pa.attnum = con.confkey[ord.ord]"
            " WHERE con.contype = 'f' AND n.nspname = %s"
            " GROUP BY con.conname, child.relname, parent.relname"
            " ORDER BY child.relname, con.conname"
        )
        with self.connection.cursor() as cur:
            cur.execute(sql, (self.schema,))
            return [
                {
                    "name": row[0],
                    "child": row[1],
                    "parent": row[2],
                    "child_columns": list(row[3]),
                    "parent_columns": list(row[4]),
                }
                for row in cur.fetchall()
            ]

    def count_rows(self, table: str) -> int:
        return int(self.scalar(f'SELECT COUNT(*) FROM "{table}"') or 0)

    def alembic_head(self) -> str | None:
        with self.connection.cursor() as cur:
            cur.execute("SELECT to_regclass('alembic_version')")
            if cur.fetchone()[0] is None:
                return None
            cur.execute("SELECT version_num FROM alembic_version")
            row = cur.fetchone()
            return str(row[0]) if row else None

    def metadata_columns(self) -> set[str]:
        """``_migrate_run`` 现有列名（表不存在 → 空集合）。"""
        with self.connection.cursor() as cur:
            cur.execute(
                "SELECT attname FROM pg_attribute"
                " WHERE attrelid = to_regclass(%s) AND attnum > 0 AND NOT attisdropped",
                (MIGRATION_META_TABLE,),
            )
            return {str(row[0]) for row in cur.fetchall()}

    def ensure_metadata_source_head_column(self) -> bool:
        """旧版 ``_migrate_run``（无 ``source_head`` 列）自举补列；返回是否补了。

        W4-1h R1 MINOR：``_migrate_run`` 早期版本只有 ``table_name/rows/sha256/done_at``，
        对这样的目标库执行 ``--resume`` / ``--verify-only`` / ``--rollback`` 时旧代码会抛裸
        ``UndefinedColumn``（驱动异常直接冒到运维面前，且无法判断是数据问题还是工具版本问题）。
        这里用 ``ADD COLUMN IF NOT EXISTS`` 幂等补齐（可空列，不改已有行），补不上（无 DDL
        权限等）则收敛成可操作的 ``MigrationError`` —— 仍然 fail-closed，但不再泄漏驱动栈。
        """
        with self.connection.cursor() as cur:
            cur.execute("SELECT to_regclass(%s)", (MIGRATION_META_TABLE,))
            if cur.fetchone()[0] is None:
                return False
        if METADATA_SOURCE_HEAD_COLUMN in self.metadata_columns():
            return False
        try:
            with self.connection.cursor() as cur:
                cur.execute(
                    f'ALTER TABLE "{MIGRATION_META_TABLE}"'
                    f" ADD COLUMN IF NOT EXISTS {METADATA_SOURCE_HEAD_COLUMN} text"
                )
            self.connection.commit()
        except Exception as exc:  # noqa: BLE001 - 收敛成可操作文案（fail-closed 不放宽）
            with contextlib.suppress(Exception):
                self.connection.rollback()
            raise MigrationError(
                f"目标库迁移元数据表 {MIGRATION_META_TABLE} 是旧版结构（缺 "
                f"{METADATA_SOURCE_HEAD_COLUMN} 列），自动补列失败：{exc}。\n"
                "处置：用目标库 schema owner 执行 "
                f'ALTER TABLE "{MIGRATION_META_TABLE}" ADD COLUMN '
                f"{METADATA_SOURCE_HEAD_COLUMN} text; 后重跑；"
                "或先 --rollback --yes 重建元数据表。"
            ) from exc
        return True

    def _metadata_ready(self) -> None:
        """惰性保证元数据表有新结构（每条命令最多内省一次）。"""
        if self._metadata_source_head_ready:
            return
        if self.ensure_metadata_source_head_column():
            _print(
                f"[info] 迁移元数据表 {MIGRATION_META_TABLE} 为旧版结构（无 "
                f"{METADATA_SOURCE_HEAD_COLUMN} 列）→ 已幂等补列（仅建表结构，不改数据）"
            )
        self._metadata_source_head_ready = True

    def metadata_tables(self) -> dict[str, dict[str, Any]]:
        """``_migrate_run`` 内容（不存在时返回空字典）。"""
        # 旧版表先自举补列：--resume/--verify-only/--rollback 读元数据不再裸 UndefinedColumn。
        self._metadata_ready()
        with self.connection.cursor() as cur:
            cur.execute("SELECT to_regclass(%s)", (MIGRATION_META_TABLE,))
            if cur.fetchone()[0] is None:
                return {}
            cur.execute(
                f'SELECT table_name, rows, sha256, source_head, done_at FROM "{MIGRATION_META_TABLE}"'
                " ORDER BY table_name"
            )
            return {
                row[0]: {
                    "rows": int(row[1]),
                    "sha256": row[2],
                    "source_head": row[3],
                    "done_at": str(row[4]),
                }
                for row in cur.fetchall()
            }

    def append_only_tables(self) -> set[str]:
        """目标库里带「append-only」行级 ``DELETE`` 触发器的表（动态口径）。

        静态集合 :data:`APPEND_ONLY_TABLES` 兜底；这里再从 ``pg_trigger`` 读一遍，
        避免以后新增追加式表时工具又退化成裸驱动异常（W4-1 R1 MINOR-4）。
        """
        try:
            rows = self.rows(
                "SELECT DISTINCT c.relname"
                " FROM pg_trigger t"
                " JOIN pg_class c ON c.oid = t.tgrelid"
                " JOIN pg_proc p ON p.oid = t.tgfoid"
                " JOIN pg_namespace n ON n.oid = c.relnamespace"
                " WHERE NOT t.tgisinternal AND n.nspname = %s"
                " AND (t.tgtype & 8) = 8"
                " AND strpos(p.proname, %s) > 0"
                " ORDER BY 1",
                (self.schema, "append_only"),
            )
        except Exception:  # noqa: BLE001 - 驱动/权限异常时退回静态集合（只收紧、不放宽）
            return set()
        return {str(row[0]) for row in rows}

    def scalar(self, sql: str, params: Sequence[Any] = ()) -> Any:
        with self.connection.cursor() as cur:
            cur.execute(sql, tuple(params) or None)
            row = cur.fetchone()
            return row[0] if row else None

    def rows(self, sql: str, params: Sequence[Any] = ()) -> list[tuple]:
        with self.connection.cursor() as cur:
            cur.execute(sql, tuple(params) or None)
            return [tuple(row) for row in cur.fetchall()]

    # -- 写操作 ---------------------------------------------------------
    def ensure_schema(self, head: str) -> None:
        """在目标库执行 ``alembic upgrade head``（与 ``scripts/migrate_and_bootstrap.py`` 同口径）。

        与生产入口一致地走 ``-x db_url``（env.py 里优先级最高，``FA_DATABASE_URL`` 不会
        覆盖它）；URL 里的 ``%`` 必须写成 ``%%``，否则 configparser 插值会吃掉
        ``options=-csearch_path%3D...`` 这类 libpq 参数（隔离 schema 场景必踩）。
        """
        import argparse as _argparse

        from alembic import command
        from alembic.config import Config

        config = Config(
            str(ROOT / "alembic.ini"),
            cmd_opts=_argparse.Namespace(x=[f"db_url={self.url}"]),
        )
        config.set_main_option("script_location", str(ROOT / "console" / "migrations"))
        config.set_main_option("sqlalchemy.url", self.url.replace("%", "%%"))
        command.upgrade(config, head)
        # schema 变了：列缓存（iter_rows 的排序口径）必须失效重建。
        self._columns_cache.clear()

    def ensure_metadata_table(self) -> None:
        with self.connection.cursor() as cur:
            cur.execute(
                f'CREATE TABLE IF NOT EXISTS "{MIGRATION_META_TABLE}" ('
                " table_name text PRIMARY KEY,"
                " rows bigint NOT NULL,"
                " sha256 text NOT NULL,"
                f" {METADATA_SOURCE_HEAD_COLUMN} text,"
                " done_at timestamptz NOT NULL DEFAULT now())"
            )
        self.connection.commit()
        # 表已存在但是旧版结构（CREATE ... IF NOT EXISTS 不会补列）→ 自举补列。
        self._metadata_ready()

    def record_meta(self, table: str, rows: int, sha256: str, source_head: str | None) -> None:
        self._metadata_ready()  # 旧版表兜底：migrate/verify 之外直接调用也不会裸 UndefinedColumn
        with self.connection.cursor() as cur:
            cur.execute(
                f'INSERT INTO "{MIGRATION_META_TABLE}" (table_name, rows, sha256, source_head)'
                " VALUES (%s, %s, %s, %s)"
                " ON CONFLICT (table_name) DO UPDATE SET rows = EXCLUDED.rows,"
                " sha256 = EXCLUDED.sha256, source_head = EXCLUDED.source_head, done_at = now()",
                (table, rows, sha256, source_head),
            )

    def delete_all(self, table: str) -> None:
        with self.connection.cursor() as cur:
            cur.execute(f'DELETE FROM "{table}"')

    def truncate_all(self, tables: Sequence[str]) -> None:
        if not tables:
            return
        names = ", ".join(f'"{name}"' for name in tables)
        with self.connection.cursor() as cur:
            cur.execute(f"TRUNCATE TABLE {names} RESTART IDENTITY")

    def drop_metadata_table(self) -> None:
        with self.connection.cursor() as cur:
            cur.execute(f'DROP TABLE IF EXISTS "{MIGRATION_META_TABLE}"')

    def sequence_state(self, table: str, column: str) -> dict[str, Any] | None:
        """对齐 IDENTITY/序列：``setval(max(id))``，并回读序列状态（不消费 nextval）。"""
        with self.connection.cursor() as cur:
            cur.execute("SELECT pg_get_serial_sequence(%s, %s)", (self._qualified(table), column))
            sequence = cur.fetchone()[0]
            if not sequence:
                return None
            cur.execute(f'SELECT MAX("{column}") FROM "{table}"')
            max_id = cur.fetchone()[0]
            cur.execute(
                "SELECT setval(%s, COALESCE(%s, 1), %s)", (sequence, max_id, max_id is not None)
            )
            cur.execute(f"SELECT last_value, is_called FROM {sequence}")
            last_value, is_called = cur.fetchone()
        return {
            "table": table,
            "column": column,
            "sequence": sequence,
            "max_id": max_id,
            "last_value": int(last_value),
            "is_called": bool(is_called),
            "nextval": int(last_value) + 1 if is_called else int(last_value),
        }

    def _qualified(self, table: str) -> str:
        return f'"{self.schema}"."{table}"'

    @contextlib.contextmanager
    def unit_of_work(self) -> Iterator[None]:
        """顶层事务（**真提交**，而不是隐式的 SAVEPOINT）。

        psycopg3 的 ``connection.transaction()`` 在「已有事务进行中」时只开 SAVEPOINT：
        退出时释放保存点、**不落盘**。而本工具的读操作（``COUNT(*)``/内省）会隐式开启
        事务 —— 若直接套 ``with transaction()``，单表事务会变成保存点，进程被杀时
        ``--resume`` 依赖的元数据全部丢失（W4-1 演练实测暴露）。这里先显式提交，
        保证进入的是一段真正的顶层事务。
        """
        self.connection.commit()
        with self.connection.transaction():
            yield

    def iter_rows(self, table: str, columns: Sequence[str], pk: Sequence[str]) -> Iterator[tuple]:
        """逐行迭代（PK 排序）。``pg_verify_*`` 是服务端游标：大表不整表进内存。

        排序口径：文本列显式 ``COLLATE "C"``（逐字节），与 SQLite 侧 ``COLLATE BINARY``
        一致；非文本列（int/uuid/bool/时间）两库原生序一致，不加 collation
        （PG 对不可排序类型加 ``COLLATE`` 会直接报错）。见 W4-1 R1 MINOR-1。
        """
        column_sql = ", ".join(f'"{column}"' for column in columns)
        types = {column.name: column for column in self.columns_of(table)}
        order_sql = ", ".join(
            f'"{column}" COLLATE "C"'
            if types.get(column) is not None and types[column].udt_name in PG_TEXT_UDTS
            else f'"{column}"'
            for column in pk
        )
        # W4-1 R1 MINOR-3：SQL 只能引用本 schema 的表/列（schema 名来自当前连接，
        # 标识符经 information_schema 内省，不接受外部输入）。
        with self.connection.cursor(name=f"fa_verify_{table}") as cur:
            cur.itersize = 2000
            cur.execute(f'SELECT {column_sql} FROM "{table}" ORDER BY {order_sql}')
            for row in cur:
                yield tuple(row)
        self.connection.commit()

    def fetch_by_pk(
        self, table: str, columns: Sequence[str], pk: Sequence[str], key: Sequence[Any]
    ) -> list[tuple]:
        column_sql = ", ".join(f'"{column}"' for column in columns)
        where_sql = " AND ".join(f'"{column}" = %s' for column in pk)
        return self.rows(f'SELECT {column_sql} FROM "{table}" WHERE {where_sql}', list(key))

    def pk_hashes(self, table: str, pk: Sequence[str]) -> str:
        hasher = hashlib.sha256()
        for row in self.iter_rows(table, pk, pk):
            hasher.update(hash_row([(value, False) for value in row]))
        return hasher.hexdigest()


# ---------------------------------------------------------------------------
# 迁移计划
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class TablePlan:
    name: str
    columns: tuple[str, ...]
    pk: tuple[str, ...]
    source_rows: int
    json_columns: frozenset[str] = frozenset()
    overriding_system_value: bool = False


def topological_order(
    tables: Sequence[str], edges: Sequence[tuple[str, str, str, str]]
) -> list[str]:
    """按外键拓扑排序（父表先于子表）；出现环 → fail-closed。"""
    pending = set(tables)
    parents: dict[str, set[str]] = {table: set() for table in tables}
    for child, parent, _child_column, _parent_column in edges:
        if child in pending and parent in pending and child != parent:
            parents[child].add(parent)
    ordered: list[str] = []
    while pending:
        ready = sorted(table for table in pending if not (parents[table] & pending))
        if not ready:
            raise MigrationError(f"外键存在环，无法确定搬运顺序：{sorted(pending)}")
        for table in ready:
            ordered.append(table)
            pending.discard(table)
    return ordered


class PlannedSchema:
    """计划 schema（ORM ``Base.metadata`` = Alembic head 期望的表/列）。

    ``--dry-run`` 面对的是**空目标库**（还没建表，无法内省真实列），但 gap 判定必须与
    正式迁移同一口径：正式迁移先 ``alembic upgrade head`` 再内省目标库，得到的正是这份
    计划 schema（``tests/test_migration_dialects.py::test_pg_fresh_install_roundtrip``
    保证迁移产物与 ORM 一致）。W4-6 R1 m-1：dry-run 曾用 ``None`` 跳过 gap 判定，
    对缺列的存量源库给出假绿灯。
    """

    def __init__(self) -> None:
        import console.db.models  # noqa: F401 - 注册全部 fa_* 表
        from console.db.base import Base

        self._tables = Base.metadata.tables

    def tables(self) -> list[str]:
        return sorted(self._tables)

    def columns_of(self, table: str) -> list[TargetColumn]:
        model = self._tables.get(table)
        if model is None:
            raise MigrationError(
                f"源库表 {table} 不在 v1.1 代码 schema 中：无法判定目标列，拒绝迁移"
            )
        columns: list[TargetColumn] = []
        for column in model.columns:
            identity = column.identity
            default = column.server_default
            columns.append(
                TargetColumn(
                    name=column.name,
                    data_type=str(column.type),
                    udt_name="",
                    nullable=bool(column.nullable),
                    is_identity=bool(identity),
                    identity_generation=(
                        str(getattr(identity, "generation", "") or "") or None
                        if identity is not None
                        else None
                    ),
                    column_default=(
                        None
                        if default is None
                        else str(getattr(default, "arg", default))
                    ),
                )
            )
        return columns


def plan_tables(
    source: SqliteSource,
    target: PgTarget | PlannedSchema | None,
    *,
    json_columns: frozenset[tuple[str, str]],
) -> tuple[list[TablePlan], list[dict[str, Any]]]:
    """源库表 → 迁移计划；同时返回目标 schema 的列差异（空目标库时为空）。"""
    plans: list[TablePlan] = []
    gaps: list[dict[str, Any]] = []
    target_tables = set(target.tables()) if target is not None else set()
    for name in topological_order(source.table_names(), source.foreign_keys()):
        source_columns = source.columns_of(name)
        pk = source.primary_key_of(name)
        if not pk:
            raise MigrationError(f"源库表 {name} 没有主键：无法保证 --resume 与指纹可比，拒绝迁移")
        columns = source_columns
        overriding = False
        if target is not None and name not in target_tables:
            gaps.append(
                {
                    "table": name,
                    "missing_in_target": ["<table>"],
                    "required_in_target_but_absent_in_source": [],
                }
            )
            continue
        if target is not None and name in target_tables:
            target_columns = {column.name: column for column in target.columns_of(name)}
            missing = [column for column in source_columns if column not in target_columns]
            extra_required = [
                column.name
                for column in target_columns.values()
                if column.name not in source_columns and not column.nullable
            ]
            if missing or extra_required:
                gaps.append(
                    {
                        "table": name,
                        "missing_in_target": missing,
                        "required_in_target_but_absent_in_source": extra_required,
                    }
                )
                continue
            columns = tuple(column for column in source_columns if column in target_columns)
            overriding = any(
                target_columns[column].is_identity
                and (target_columns[column].identity_generation or "").upper() == "ALWAYS"
                for column in columns
            )
        plans.append(
            TablePlan(
                name=name,
                columns=columns,
                pk=pk,
                source_rows=source.count_rows(name),
                json_columns=frozenset(
                    column
                    for (table, column) in json_columns
                    if table == name and column in columns
                ),
                overriding_system_value=overriding,
            )
        )
    return plans, gaps


# ---------------------------------------------------------------------------
# preflight
# ---------------------------------------------------------------------------


def preflight_json_stats(
    source: SqliteSource, plans: Sequence[TablePlan]
) -> dict[str, dict[str, Any]]:
    """JSON 列的「空串 / NULL / 非法 JSON / 形状不符」计数（设计 §5.4）。

    形状按 v1.1 目标库的 ``jsonb_typeof`` CHECK 判定：数组列（:func:`array_json_columns`）
    必须是 ``[...]``、其余 JSON 列必须是 ``{...}``；``NULL`` 合法（可空列的 DDL 带
    ``IS NULL OR``）。v1.0 的 SQLite 列只是 ``TEXT + json_valid``，任意 JSON 形状都写得
    进去 —— 这类存量行在 copy 阶段会被目标库 CHECK 拒绝并抛裸 ``CheckViolation``
    （R2 m-2），所以 preflight 先把列级结论与修复指引给出。
    """
    array_columns = array_json_columns()
    stats: dict[str, dict[str, Any]] = {}
    for plan in plans:
        for column in sorted(plan.json_columns):
            expected_shape = "array" if (plan.name, column) in array_columns else "object"
            empty = nulls = invalid = shape_violations = 0
            for (value,) in source.query(f'SELECT "{column}" FROM "{plan.name}"'):
                if value is None:
                    nulls += 1
                    continue
                if isinstance(value, (bytes, bytearray, memoryview)):
                    value = bytes(value).decode("utf-8", "replace")
                if isinstance(value, str):
                    if value == "":
                        empty += 1
                        continue
                    try:
                        parsed = json.loads(value)
                    except json.JSONDecodeError:
                        invalid += 1
                        continue
                else:  # pragma: no cover - SQLite TEXT 列按 str 返回
                    parsed = value
                actual_shape = (
                    "array"
                    if isinstance(parsed, list)
                    else "object"
                    if isinstance(parsed, dict)
                    else "scalar"
                )
                if actual_shape != expected_shape:
                    shape_violations += 1
            stats[f"{plan.name}.{column}"] = {
                "empty_string": empty,
                "null": nulls,
                "invalid_json": invalid,
                "shape_violations": shape_violations,
                "expected_shape": expected_shape,
            }
    return stats


def blob_stats(source: SqliteSource, plans: Sequence[TablePlan]) -> dict[str, dict[str, Any]]:
    """BLOB 列（密文）字节统计 —— 只报列名/行数/字节数，绝不回显内容。"""
    stats: dict[str, dict[str, Any]] = {}
    for plan in plans:
        for column in ("encrypted_value", "nonce"):
            if column not in plan.columns:
                continue
            row = source.query(
                f'SELECT COUNT(*), COALESCE(SUM(LENGTH("{column}")), 0) FROM "{plan.name}"'
                f' WHERE "{column}" IS NOT NULL'
            )[0]
            stats[f"{plan.name}.{column}"] = {
                "non_null_rows": int(row[0]),
                "bytes": int(row[1]),
            }
    return stats


def _json_shape_fix_hint(table: str, column: str, expected: str) -> str:
    """形状不符的列级修复指引（附 SQLite 侧可执行语句模板，需人工确认后使用）。"""
    placeholder = "[]" if expected == "array" else "{}"
    return (
        f"{table}.{column} 在 v1.1 是 jsonb 且目标库 DDL 带 CHECK "
        f"(jsonb_typeof({column}) = '{expected}')：v1.0 存量行若形状不符，copy 阶段会被"
        f"目标库 CHECK 拒绝（裸 CheckViolation）。请先在源库清洗成 {expected} 形状"
        f"（NULL 合法），示例（先备份、人工确认行范围后执行）："
        f"sqlite3 <源库> \"UPDATE {table} SET {column} = '{placeholder}' "
        f"WHERE {column} IS NOT NULL AND {column} <> '' "
        f"AND json_type({column}) <> '{expected}'\"; 清洗后重跑迁移。"
    )


def json_shape_checks(json_stats: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """把：func:`preflight_json_stats` 的形状计数转成「列 → 修复指引」（无违例返回空）。"""
    hits: dict[str, dict[str, Any]] = {}
    for key, value in json_stats.items():
        violations = int(value.get("shape_violations") or 0)
        if not violations:
            continue
        table, column = key.split(".", 1)
        hits[key] = {
            "rows": violations,
            "expected_shape": value.get("expected_shape"),
            "hint": _json_shape_fix_hint(table, column, str(value.get("expected_shape"))),
        }
    return hits


def check_source_preflight(
    source: SqliteSource,
    plans: Sequence[TablePlan],
    json_stats: dict[str, dict[str, Any]],
    *,
    allow_empty_json: bool,
    enforce_json_shape: bool = True,
) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []

    health = source.integrity_report()
    checks.append(
        {
            "check": "source_file_integrity",
            "passed": health.get("integrity") == "ok",
            "detail": str(health.get("integrity")),
        }
    )
    violations = int(health.get("foreign_key_violations") or 0)
    checks.append(
        {
            "check": "source_fk_integrity",
            "passed": violations == 0,
            "detail": {"violations": violations},
        }
    )
    empty_hits = {key: value for key, value in json_stats.items() if value["empty_string"]}
    invalid_hits = {key: value for key, value in json_stats.items() if value["invalid_json"]}
    checks.append(
        {
            "check": "source_json_valid",
            "passed": not invalid_hits and (allow_empty_json or not empty_hits),
            "detail": {
                "empty_string_columns": empty_hits,
                "invalid_columns": invalid_hits,
                "policy": "allow-empty-json" if allow_empty_json else "strict",
            },
        }
    )
    missing_pk = [plan.name for plan in plans if not plan.pk]
    checks.append(
        {"check": "source_primary_keys", "passed": not missing_pk, "detail": missing_pk}
    )
    # R2 m-2：目标库 JSON 形状 CHECK 前置到 preflight —— 形状不符的存量行会在 copy 阶段
    # 以裸 ``CheckViolation`` 中断，运维拿不到「该列必须是数组/对象」的结论。
    # ``--rollback`` 只清空目标库、不搬任何 JSON，因此不参与该闸门（逃生通道必须可用）。
    shape_hits = json_shape_checks(json_stats) if enforce_json_shape else {}
    checks.append(
        {
            "check": "source_json_shape",
            "passed": not shape_hits,
            "detail": {
                "enforced": enforce_json_shape,
                "violating_columns": shape_hits,
                "policy": "v1.1 目标库 DDL 的 jsonb_typeof CHECK 在 preflight 预检（fail-closed）",
                "note": "形状不符的行需先清洗（见每列 hint）；NULL 与已按 --allow-empty-json 兜底的"
                "空串不在此判定内",
            },
        }
    )
    return checks


# ---------------------------------------------------------------------------
# copy
# ---------------------------------------------------------------------------


def _coerce_value(
    value: Any,
    column: TargetColumn | None,
    *,
    is_json: bool,
    table: str,
    column_name: str,
    allow_empty_json: bool,
) -> Any:
    """源值 → 目标列可绑定的 Python 值（JSON 文本 → Jsonb；BLOB → bytes 直传）。"""
    if is_json:
        if value is None:
            return None
        if isinstance(value, (bytes, bytearray, memoryview)):
            value = bytes(value).decode("utf-8")
        if isinstance(value, str):
            if value == "":
                if not allow_empty_json:
                    raise MigrationError(
                        f"{table}.{column_name} 存在空串 JSON（目标 jsonb 拒绝）："
                        "按 §5.4 应显式 --allow-empty-json 并计入报告"
                    )
                value = "[]" if (table, column_name) in array_json_columns() else "{}"
            try:
                value = json.loads(value)
            except json.JSONDecodeError as exc:
                raise MigrationError(
                    f"{table}.{column_name} 不是合法 JSON：{exc.msg}（第 {exc.colno} 字符）"
                ) from exc
        from psycopg.types.json import Jsonb

        return Jsonb(value)
    if value is None:
        return None
    if column is None:
        return value
    udt = column.udt_name
    if udt == "bytea":
        if isinstance(value, (bytes, bytearray, memoryview)):
            return bytes(value)
        # 源是 TEXT 但目标是 bytea（不该出现）：绝不 base64 猜测，直接 fail-closed。
        raise MigrationError(f"{table}.{column_name} 源值不是 BLOB，目标列却是 bytea：拒绝猜测编码")
    if udt == "bool":
        return bool(value)
    if udt in {"int2", "int4", "int8"}:
        return int(value)
    if udt in {"float4", "float8", "numeric"}:
        return float(value)
    if udt in {"text", "bpchar"} or udt.startswith("varchar"):
        if isinstance(value, (bytes, bytearray, memoryview)):
            return bytes(value).decode("utf-8", "replace")
        return value if isinstance(value, str) else str(value)
    return value


def source_fingerprint(
    source: SqliteSource,
    plan: TablePlan,
    columns: Sequence[str],
    *,
    allow_empty_json: bool,
) -> str:
    """源库单表内容指纹（与 copy 阶段写入 ``_migrate_run.sha256`` 的同口径）。

    用于 ``--resume`` 的「元数据是否真的对应当前源内容」判定（W4-1 R1 MINOR-5）：
    旧实现只比行数，源库改 1 行（行数不变）后 ``--resume`` 仍把该表当已完成，
    错误以「verify 内容指纹红」的形式出现，运维看不出是哪张表需要重迁。
    """
    hasher = hashlib.sha256()
    row_hasher = RowHasher(
        plan.name, columns, plan.json_columns, allow_empty_json=allow_empty_json
    )
    for row in source.iter_rows(plan.name, columns, plan.pk):
        hasher.update(row_hasher.digest(row))
    return hasher.hexdigest()


def copy_tables(
    source: SqliteSource,
    target: PgTarget,
    plans: Sequence[TablePlan],
    *,
    batch_size: int,
    allow_empty_json: bool,
    resume: bool,
    fresh: bool,
    source_head: str | None,
    fail_after: int | None,
    progress: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """逐表搬运（单表一个事务：数据 + 元数据一起提交，绝不留半截表）。

    ``progress`` 原地更新（调用方在中断时也能看到已提交的表）；返回值与它等价。
    """
    result: dict[str, Any] = progress if progress is not None else {}
    result.setdefault("tables", [])
    result.setdefault("skipped_resumed", [])
    result.setdefault("resume_rejected", [])
    append_only = set(APPEND_ONLY_TABLES) | target.append_only_tables()
    result["append_only_tables"] = sorted(append_only)
    target_tables = set(target.tables())
    existing_meta = target.metadata_tables()
    non_empty = {
        name: target.count_rows(name)
        for name in (plan.name for plan in plans)
        if name in target_tables and target.count_rows(name) > 0
    }
    if fresh and (non_empty or existing_meta):
        raise MigrationError(
            "--fresh 要求目标库为空，但下列表非空或存在迁移元数据："
            f"{sorted(non_empty) or sorted(existing_meta)}"
        )
    if not resume and not fresh and non_empty:
        raise MigrationError(
            "目标库已有数据且未指定 --resume/--fresh：拒绝覆盖。"
            f"非空表：{sorted(non_empty)[:5]}（续传用 --resume，重来用 --rollback）"
        )

    copied: list[dict[str, Any]] = result["tables"]
    skipped: list[dict[str, Any]] = result["skipped_resumed"]
    rejected: list[dict[str, Any]] = result["resume_rejected"]
    for plan in plans:
        target_columns = {column.name: column for column in target.columns_of(plan.name)}
        columns = [column for column in plan.columns if column in target_columns]
        json_columns = plan.json_columns
        expected_rows = plan.source_rows

        if resume and plan.name in existing_meta:
            marker = existing_meta[plan.name]
            reason: str | None = None
            if marker["rows"] != expected_rows:
                reason = f"行数不一致（元数据 {marker['rows']} != 源库 {expected_rows}）"
            elif marker.get("source_head") not in (None, source_head):
                reason = (
                    "源库 alembic head 变化"
                    f"（元数据 {marker.get('source_head')} != 当前 {source_head}）"
                )
            else:
                current_sha = source_fingerprint(
                    source, plan, columns, allow_empty_json=allow_empty_json
                )
                if current_sha == marker["sha256"]:
                    skipped.append(
                        {
                            "table": plan.name,
                            "rows": marker["rows"],
                            "sha256": marker["sha256"],
                            "reason": "resume: 元数据行数与源内容指纹均一致",
                        }
                    )
                    continue
                reason = "源内容指纹与元数据不一致（该表完成迁移后源库被改写）"
            rejected.append(
                {
                    "table": plan.name,
                    "reason": reason,
                    "recorded_rows": marker["rows"],
                    "source_rows": expected_rows,
                    "recorded_sha256": marker["sha256"],
                }
            )

        started = time.monotonic()
        hasher = hashlib.sha256()
        row_hasher = RowHasher(
            plan.name, columns, json_columns, allow_empty_json=allow_empty_json
        )
        row_count = 0
        column_sql = ", ".join(f'"{column}"' for column in columns)
        placeholders = ", ".join(["%s"] * len(columns))
        override = " OVERRIDING SYSTEM VALUE" if plan.overriding_system_value else ""
        statement = f'INSERT INTO "{plan.name}" ({column_sql}){override} VALUES ({placeholders})'

        # 单表一个**顶层事务**（unit_of_work 保证是真 COMMIT，不是 SAVEPOINT）：
        # 数据与 `_migrate_run` 记录一起落盘，进程被杀也不会留半截表。
        with target.unit_of_work():
            if target.count_rows(plan.name) > 0:
                # 元数据缺失/不一致但表里有数据：整表替换（保证「不留半截、不重复」）。
                # 追加式表（append-only 行级触发器）**不能**替换：旧实现直接 DELETE →
                # 裸 ``RaiseException: audit events are append-only``，运维无从下手
                # （W4-1 R1 MINOR-4）。这里 fail-closed 并给出可执行路径。
                if plan.name in append_only:
                    raise MigrationError(
                        f"{plan.name} 是追加式表（append-only：目标库触发器禁止 DELETE），"
                        "该表已有数据但不能整表替换。请用 "
                        f"`--rollback --yes`（清空目标库后重新迁移）或 `--rollback --yes` + `--fresh`；"
                        "追加式表不允许被静默删除。"
                    )
                target.delete_all(plan.name)
            batch: list[tuple[Any, ...]] = []
            with target.connection.cursor() as cur:
                for row in source.iter_rows(plan.name, columns, plan.pk):
                    hasher.update(row_hasher.digest(row))
                    batch.append(
                        tuple(
                            _coerce_value(
                                value,
                                target_columns[column],
                                is_json=column in json_columns,
                                table=plan.name,
                                column_name=column,
                                allow_empty_json=allow_empty_json,
                            )
                            for column, value in zip(columns, row)
                        )
                    )
                    row_count += 1
                    if len(batch) >= batch_size:
                        cur.executemany(statement, batch)
                        batch.clear()
                if batch:
                    cur.executemany(statement, batch)
            if row_count != expected_rows:
                raise MigrationError(
                    f"{plan.name} 读取 {row_count} 行与 preflight 计数 {expected_rows} 不一致："
                    "源库在迁移期间被写入（生产窗口应先冻结写入再迁移）"
                )
            fingerprint = hasher.hexdigest()
            target.record_meta(plan.name, row_count, fingerprint, source_head)
        copied.append(
            {
                "table": plan.name,
                "rows": row_count,
                "sha256": fingerprint,
                "seconds": round(time.monotonic() - started, 3),
                "identity_override": plan.overriding_system_value,
            }
        )
        if fail_after is not None and len(copied) + len(skipped) >= fail_after:
            raise SimulatedCrash(
                f"--fail-after {fail_after}：已在提交 {len(copied)} 张表后模拟进程中断"
                "（用于 --resume 幂等演练）"
            )
    return result


# ---------------------------------------------------------------------------
# verify（7 项）
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class VerifyContext:
    source: SqliteSource
    target: PgTarget
    plans: Sequence[TablePlan]
    code_head: str
    sample_rows: int = 200
    allow_empty_json: bool = False


def _pk_key(plan: TablePlan, row: Sequence[Any]) -> tuple[Any, ...]:
    index = {column: position for position, column in enumerate(plan.columns)}
    return tuple(row[index[column]] for column in plan.pk)


def _check_row_counts(ctx: VerifyContext) -> dict[str, Any]:
    mismatches = []
    per_table: dict[str, int] = {}
    for plan in ctx.plans:
        source_rows = ctx.source.count_rows(plan.name)
        target_rows = ctx.target.count_rows(plan.name)
        per_table[plan.name] = target_rows
        if source_rows != target_rows:
            mismatches.append({"table": plan.name, "source": source_rows, "target": target_rows})
    return {
        "name": "row_counts",
        "passed": not mismatches,
        "detail": {
            "tables": len(per_table),
            "target_rows": sum(per_table.values()),
            "mismatches": mismatches,
        },
    }


def _check_content_fingerprint(ctx: VerifyContext) -> dict[str, Any]:
    per_table: dict[str, dict[str, Any]] = {}
    mismatches: list[dict[str, Any]] = []
    sampled = 0
    for plan in ctx.plans:
        json_columns = plan.json_columns
        row_hasher = RowHasher(
            plan.name, plan.columns, json_columns,
            allow_empty_json=ctx.allow_empty_json,
        )
        source_hasher = hashlib.sha256()
        target_hasher = hashlib.sha256()
        source_rows = 0
        row_diffs: list[dict[str, Any]] = []
        source_iter = ctx.source.iter_rows(plan.name, plan.columns, plan.pk)
        target_iter = ctx.target.iter_rows(plan.name, plan.columns, plan.pk)
        while True:
            source_row = next(source_iter, None)
            target_row = next(target_iter, None)
            if source_row is None and target_row is None:
                break
            if source_row is None or target_row is None:
                row_diffs.append({"diff": "两侧行数不同"})
                break
            source_rows += 1
            source_bytes = row_hasher.digest(source_row)
            target_bytes = row_hasher.digest(target_row)
            source_hasher.update(source_bytes)
            target_hasher.update(target_bytes)
            if len(row_diffs) < 20 and source_bytes != target_bytes:
                # 脱敏：只报主键与列名，绝不回显值（fa_secrets 连长度都不报）。
                row_diffs.append(
                    {
                        "pk": list(_pk_key(plan, source_row)),
                        "columns": row_hasher.differ(source_row, target_row),
                        "note": "只比 sha256，不回显明文"
                        if plan.name in SECRET_TABLES
                        else "该行字段 sha256 不同",
                    }
                )
        per_table[plan.name] = {
            "source_sha256": source_hasher.hexdigest(),
            "target_sha256": target_hasher.hexdigest(),
            "rows": source_rows,
            "match": source_hasher.digest() == target_hasher.digest(),
        }
        if not per_table[plan.name]["match"]:
            mismatches.append({"table": plan.name, "diff": row_diffs})

        # 抽样逐字段比对（设计 §7.2 第 6 条：200 行；fa_secrets 只比密文 sha）
        if plan.source_rows and ctx.sample_rows:
            step = max(1, plan.source_rows // ctx.sample_rows)
            keys: list[tuple[Any, ...]] = []
            for index, row in enumerate(ctx.source.iter_rows(plan.name, plan.columns, plan.pk)):
                if index % step == 0:
                    keys.append(_pk_key(plan, row))
                if len(keys) >= ctx.sample_rows:
                    break
            for key in keys:
                source_match = ctx.source.fetch_by_pk(plan.name, plan.columns, plan.pk, key)
                target_match = ctx.target.fetch_by_pk(plan.name, plan.columns, plan.pk, key)
                sampled += 1
                if not source_match or len(source_match) != len(target_match):
                    mismatches.append(
                        {"table": plan.name, "sample_pk": list(key), "diff": "抽样行缺失"}
                    )
                    break
                bad_column = None
                for column, left, right in zip(plan.columns, source_match[0], target_match[0]):
                    if plan.name in SECRET_TABLES and column in {"encrypted_value", "nonce"}:
                        left = sha256_hex(bytes(left)) if left is not None else None
                        right = sha256_hex(bytes(right)) if right is not None else None
                        left_cell = _cell_bytes(left, is_json=False)
                        right_cell = _cell_bytes(right, is_json=False)
                    else:
                        left_cell = row_hasher.cell(column, left)
                        right_cell = row_hasher.cell(column, right)
                    if left_cell != right_cell:
                        bad_column = column
                        break
                if bad_column is not None:
                    mismatches.append(
                        {
                            "table": plan.name,
                            "sample_pk": list(key),
                            "column": bad_column,
                            "diff": "抽样逐字段比对不一致",
                        }
                    )
    return {
        "name": "content_fingerprint",
        "passed": not mismatches,
        "detail": {
            "tables": len(per_table),
            "sampled_rows": sampled,
            "fingerprints": per_table,
            "mismatches": mismatches[:20],
        },
    }


def _check_pk_set_hash(ctx: VerifyContext) -> dict[str, Any]:
    mismatches = []
    per_table: dict[str, str] = {}
    for plan in ctx.plans:
        source_hash = ctx.source.pk_hashes(plan.name, plan.pk)
        target_hash = ctx.target.pk_hashes(plan.name, plan.pk)
        per_table[plan.name] = source_hash
        if source_hash != target_hash:
            mismatches.append({"table": plan.name, "source": source_hash, "target": target_hash})
    return {
        "name": "pk_set_hash",
        "passed": not mismatches,
        "detail": {"tables": len(per_table), "mismatches": mismatches},
    }


def _check_secret_ciphertext(ctx: VerifyContext) -> dict[str, Any]:
    table = "fa_secrets"
    plan = next((plan for plan in ctx.plans if plan.name == table), None)
    if plan is None:
        return {
            "name": "secret_ciphertext",
            "passed": True,
            "detail": {"note": "源库无 fa_secrets 表（跳过）"},
        }
    columns = tuple(
        column
        for column in ("id", "encrypted_value", "nonce", "key_version", "algorithm")
        if column in plan.columns
    )

    def digest_index(fetch: Iterator[tuple]) -> tuple[dict[Any, str], list[Any]]:
        index: dict[Any, str] = {}
        order: list[Any] = []
        for row in fetch:
            record = dict(zip(columns, row))
            cipher = record.get("encrypted_value")
            nonce = record.get("nonce")
            if not isinstance(cipher, (bytes, bytearray, memoryview)) or not isinstance(
                nonce, (bytes, bytearray, memoryview)
            ):
                index[record["id"]] = "NOT_BLOB"
            else:
                index[record["id"]] = sha256_hex(
                    bytes(cipher)
                    + b"\x00"
                    + bytes(nonce)
                    + b"\x00"
                    + str(record.get("key_version")).encode()
                    + b"\x00"
                    + str(record.get("algorithm")).encode()
                )
            order.append(record["id"])
        return index, order

    source_index, source_order = digest_index(ctx.source.iter_rows(table, columns, plan.pk))
    target_index, _ = digest_index(ctx.target.iter_rows(table, columns, plan.pk))
    mismatches = [
        {"id": key, "source_sha256": source_index[key], "target_sha256": target_index.get(key)}
        for key in source_order
        if target_index.get(key) != source_index.get(key)
    ]
    extra = sorted(str(key) for key in set(target_index) - set(source_index))
    return {
        "name": "secret_ciphertext",
        "passed": not mismatches and not extra,
        "detail": {
            "rows": len(source_order),
            "mismatches": mismatches[:10],
            "extra_in_target": extra[:10],
            "note": "只比密文 sha256：主密钥未参与迁移，未解密任何值",
        },
    }


def _check_alembic_head(ctx: VerifyContext) -> dict[str, Any]:
    source_head = ctx.source.alembic_head()
    target_head = ctx.target.alembic_head()
    passed = bool(source_head) and source_head == target_head == ctx.code_head
    return {
        "name": "alembic_head",
        "passed": passed,
        "detail": {"source": source_head, "target": target_head, "code": ctx.code_head},
    }


def _check_foreign_keys(ctx: VerifyContext) -> dict[str, Any]:
    source_violations = int(ctx.source.integrity_report().get("foreign_key_violations") or 0)
    orphans: list[dict[str, Any]] = []
    checked = 0
    copied = {plan.name for plan in ctx.plans}
    for foreign_key in ctx.target.foreign_keys():
        child = foreign_key["child"]
        parent = foreign_key["parent"]
        if child not in copied:
            continue
        child_columns = foreign_key["child_columns"]
        parent_columns = foreign_key["parent_columns"]
        not_null = " AND ".join(f'c."{column}" IS NOT NULL' for column in child_columns)
        on = " AND ".join(
            f'p."{parent_column}" = c."{child_column}"'
            for child_column, parent_column in zip(child_columns, parent_columns)
        )
        count = int(
            ctx.target.scalar(
                f'SELECT COUNT(*) FROM "{child}" c WHERE {not_null}'
                f' AND NOT EXISTS (SELECT 1 FROM "{parent}" p WHERE {on})'
            )
            or 0
        )
        checked += 1
        if count:
            orphans.append(
                {"constraint": foreign_key["name"], "child": child, "parent": parent,
                 "orphans": count}
            )
    return {
        "name": "foreign_keys",
        "passed": not orphans and not source_violations,
        "detail": {
            "target_constraints_checked": checked,
            "orphans": orphans,
            "source_foreign_key_violations": source_violations,
        },
    }


def _check_business_invariants(ctx: VerifyContext) -> dict[str, Any]:
    target = ctx.target
    tables = {plan.name for plan in ctx.plans}
    items: list[dict[str, Any]] = []

    def item(name: str, passed: bool, detail: Any = None) -> None:
        items.append({"item": name, "passed": bool(passed), "detail": detail})

    if "fa_runtimes" in tables and "fa_config_versions" in tables:
        dangling = int(
            target.scalar(
                'SELECT COUNT(*) FROM "fa_runtimes" r WHERE r."applied_version_id" IS NOT NULL'
                ' AND NOT EXISTS (SELECT 1 FROM "fa_config_versions" v'
                ' WHERE v."id" = r."applied_version_id")'
            )
            or 0
        )
        item("runtimes.applied_version_id 均可解析", dangling == 0, {"dangling": dangling})

    if "fa_profile_artifacts" in tables:
        bad = int(
            target.scalar(
                'SELECT COUNT(*) FROM "fa_profile_artifacts"'
                " WHERE sha256 IS DISTINCT FROM encode(sha256(convert_to(body, 'UTF8')), 'hex')"
            )
            or 0
        )
        item("profile_artifacts.sha256 == sha256(body)", bad == 0, {"violations": bad})

    if "fa_config_versions" in tables:
        rows = target.rows(
            'SELECT "template_id", COUNT(*), MAX("version_no"), MIN("version_no")'
            ' FROM "fa_config_versions" GROUP BY "template_id"'
        )
        gaps = [
            {
                "template_id": row[0],
                "count": int(row[1]),
                "max": row[2],
                "min": row[3],
            }
            for row in rows
            if int(row[1]) != int(row[2] or 0) or int(row[3] or 1) != 1
        ]
        item("config_versions 每模板 version_no 连续", not gaps, {"gaps": gaps[:10]})

    if "fa_audit_events" in tables:
        source_bounds = ctx.source.query(
            'SELECT COUNT(*), MIN("created_at"), MAX("created_at") FROM "fa_audit_events"'
        )[0]
        target_bounds = target.rows(
            'SELECT COUNT(*), MIN("created_at"), MAX("created_at") FROM "fa_audit_events"'
        )[0]
        item(
            "audit_events 条数与最早/最晚时间一致",
            tuple(str(value) for value in source_bounds)
            == tuple(str(value) for value in target_bounds),
            {
                "source": [str(value) for value in source_bounds],
                "target": [str(value) for value in target_bounds],
            },
        )

    if "fa_metric_samples" in tables:
        max_id = target.scalar('SELECT MAX("id") FROM "fa_metric_samples"')
        state = target.sequence_state("fa_metric_samples", "id")
        passed = state is not None and (max_id is None or state["nextval"] > int(max_id))
        item(
            "metric_samples 序列 nextval > max(id)",
            passed,
            {"max_id": max_id, "sequence": state},
        )

    if "fa_config_assignments" in tables and "fa_runtimes" in tables:
        dangling = int(
            target.scalar(
                'SELECT COUNT(*) FROM "fa_config_assignments" a'
                ' WHERE NOT EXISTS (SELECT 1 FROM "fa_runtimes" r WHERE r."id" = a."runtime_id")'
            )
            or 0
        )
        item("config_assignments.runtime_id 全覆盖", dangling == 0, {"dangling": dangling})

    return {
        "name": "business_invariants",
        "passed": all(entry["passed"] for entry in items),
        "detail": {"items": items},
    }


def run_verify(ctx: VerifyContext) -> dict[str, Any]:
    checks = [
        _check_row_counts(ctx),
        _check_content_fingerprint(ctx),
        _check_pk_set_hash(ctx),
        _check_secret_ciphertext(ctx),
        _check_alembic_head(ctx),
        _check_foreign_keys(ctx),
        _check_business_invariants(ctx),
    ]
    names = tuple(check["name"] for check in checks)
    if names != VERIFY_CHECKS:  # pragma: no cover - 防御：清单被改坏时立刻失败
        raise MigrationError(f"校验清单不一致：{list(names)} != {list(VERIFY_CHECKS)}")
    passed = sum(1 for check in checks if check["passed"])
    return {
        "checks": checks,
        "passed": passed,
        "failed": len(checks) - passed,
        "ok": passed == len(checks),
        "required": list(VERIFY_CHECKS),
    }


# ---------------------------------------------------------------------------
# rollback
# ---------------------------------------------------------------------------


def rollback_guards(
    target: PgTarget, *, code_head: str, force: bool
) -> dict[str, Any]:
    """``--rollback`` 的破坏面护栏（W4-1 R1 MINOR-3）。

    清空目标库只需一条命令，误把 ``--target`` 指向切流后的生产库代价极高。先证明
    「这个库确实是本工具迁过的目标」再允许清空：

    1. ``_migrate_run`` 必须存在且非空（本工具迁移/续传过才会写这张表）；
    2. 目标库 ``alembic_version`` 必须等于代码 head。

    ``--force-rollback`` 显式跳过这两条（运维已确认要清一个非本工具迁过的库），并在
    报告的 ``rollback_guards`` 里登记 ``forced=true``，不属于静默放过。
    """
    metadata = target.metadata_tables()
    head = target.alembic_head()
    guards: dict[str, Any] = {
        "metadata_present": bool(metadata),
        "metadata_tables": len(metadata),
        "head_matches_code": head == code_head,
        "target_head": head,
        "code_head": code_head,
        "forced": bool(force),
    }
    if force:
        return guards
    if not metadata:
        raise MigrationError(
            f"目标库没有迁移元数据（{MIGRATION_META_TABLE} 不存在或为空）："
            "无法证明该库是本工具迁移过的目标，拒绝 --rollback 清空"
            "（确认要清空请显式加 --force-rollback）"
        )
    if head != code_head:
        raise MigrationError(
            f"目标库 alembic head（{head}）与代码 head（{code_head}）不一致："
            "拒绝 --rollback（先对目标库 alembic upgrade head；确认要清空请加 --force-rollback）"
        )
    return guards


def run_rollback(
    target: PgTarget, *, planned_tables: Sequence[str], report: dict[str, Any]
) -> dict[str, Any]:
    """回退：清空目标库**全部** ``fa_`` 表（含计划外残留）+ 删除迁移元数据表。

    保留 schema 与 ``alembic_version``。与「drop schema 重建」的边界：本条命令**只清
    数据、不动 DDL**（清完可在同一 schema 上重跑 ``--fresh`` 迁移）；要连 schema 一起
    重来，用 ``alembic downgrade base`` + ``upgrade head``（或重建 schema）。

    「计划内」= 代码计划 schema（:class:`PlannedSchema`）里的表。目标库里多出来的
    ``fa_`` 表（早期演练/其它来源的残留）**一并清空并登记**，其它非 ``fa_`` 表若仍有
    数据则把 ``ok`` 置 false —— 旧实现只看计划内表，残留仍报 ok（W4-1 R1 MINOR-6）。
    """
    present = set(target.tables())
    planned = set(planned_tables)
    clear = sorted(name for name in present if name.startswith("fa_"))
    unplanned = sorted(set(clear) - planned)
    others = sorted(present - set(clear) - {MIGRATION_META_TABLE, "alembic_version"})
    try:
        with target.unit_of_work():
            target.truncate_all(clear)
            target.drop_metadata_table()
    except Exception as exc:  # noqa: BLE001 - 驱动异常收敛成可操作文案
        raise MigrationError(
            f"回退失败（清空 {len(clear)} 张 fa_ 表）：{exc}。"
            "若有非 fa_ 表用外键引用这些表，TRUNCATE 会被拒绝 —— 请先处理这些引用，"
            "或改用 alembic downgrade base + upgrade head 重建 schema。"
        ) from exc
    remaining = {name: target.count_rows(name) for name in clear}
    leftovers = {name: rows for name, rows in remaining.items() if rows}
    other_rows = {name: target.count_rows(name) for name in others}
    other_leftovers = {name: rows for name, rows in other_rows.items() if rows}
    meta_present = target.metadata_tables()
    result = {
        "tables_truncated": len(clear),
        "planned_tables": sorted(set(clear) & planned),
        "unplanned_fa_tables": unplanned,
        "remaining_rows": leftovers,
        "other_tables_with_rows": other_leftovers,
        "metadata_table_present": bool(meta_present),
        "alembic_head": target.alembic_head(),
        "ok": not leftovers and not meta_present and not other_leftovers,
    }
    report["rollback"] = result
    return result


# ---------------------------------------------------------------------------
# 源库升级（--upgrade-source：冻结链，只写副本）
# ---------------------------------------------------------------------------


def sha256_file(path: Path) -> str:
    """文件内容 sha256（只读；用于证明原库未被改写）。"""
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def frozen_upgrade_manifest() -> dict[str, Any]:
    """读取冻结迁移链清单（``scripts/sqlite_upgrade/manifest.json``）。

    fail-closed：清单缺失/损坏/条目与 SQL 文件 sha256 不符都拒绝升级 —— 冻结链是
    数据保真的唯一依据，不能被静默替换。
    """
    if not FROZEN_UPGRADE_MANIFEST.is_file():
        raise MigrationError(
            f"冻结迁移链清单缺失：{FROZEN_UPGRADE_MANIFEST}"
            "（--upgrade-source 依赖仓内 scripts/sqlite_upgrade/）"
        )
    try:
        manifest = json.loads(FROZEN_UPGRADE_MANIFEST.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise MigrationError("冻结迁移链清单不可解析：拒绝升级源库") from exc
    revisions = manifest.get("revisions")
    if not isinstance(revisions, list) or not revisions:
        raise MigrationError("冻结迁移链清单没有 revision 条目：拒绝升级源库")
    for entry in revisions:
        path = FROZEN_UPGRADE_DIR / str(entry.get("file"))
        if not path.is_file():
            raise MigrationError(f"冻结迁移链缺少 SQL 文件：{path}")
        actual = sha256_file(path)
        if actual != entry.get("sha256"):
            raise MigrationError(
                f"冻结迁移链 SQL 文件被改动（{entry.get('revision')}）：期望 "
                f"{str(entry.get('sha256'))[:12]}… 实际 {actual[:12]}…，拒绝升级"
            )
    return manifest


def _frozen_statements(entry: dict[str, Any]) -> list[str]:
    """按 ``-- @@stmt`` 分隔符拆出一条 revision 的语句（触发器体里的 ``;`` 不受影响）。"""
    path = FROZEN_UPGRADE_DIR / str(entry["file"])
    raw = path.read_text(encoding="utf-8")
    # 文件头注释与第一条语句同在第一个 chunk：逐行剥掉注释行即可，不丢第一条语句。
    chunks = raw.split("\n" + FROZEN_STMT_DELIMITER)
    statements: list[str] = []
    for chunk in chunks:
        statement = "\n".join(
            line for line in chunk.splitlines() if not line.lstrip().startswith("-- ")
        ).strip()
        if statement:
            statements.append(statement)
    return statements


def frozen_revisions_after(current: str | None, manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """源库当前 head 之后的 revision（按升级顺序）；未知 head → fail-closed。"""
    revisions = list(manifest["revisions"])
    identifiers = [str(entry["revision"]) for entry in revisions]
    if current is None:
        return revisions
    if current not in identifiers:
        raise MigrationError(
            f"源库 alembic_version={current!r} 不在冻结迁移链中："
            f"该库不是 v1.0/v1.0.0-GA 形态（head 应为 {identifiers[-1]!r} 之前的版本）"
        )
    return revisions[identifiers.index(current) + 1 :]


@contextlib.contextmanager
def readwrite_sqlite_engine(path: Path) -> Iterator[Any]:
    """副本专用可写 SQLite 引擎（原库永不经过这里；打开的是 ``--upgrade-source`` 的副本）。"""
    engine = sa_create_engine(f"sqlite:///{path}", poolclass=NullPool)
    try:
        yield engine
    finally:
        engine.dispose()


def _stamp_alembic_head(connection: Any, revision: str) -> None:
    connection.exec_driver_sql(
        "CREATE TABLE IF NOT EXISTS alembic_version"
        " (version_num VARCHAR(32) NOT NULL PRIMARY KEY)"
    )
    connection.exec_driver_sql("DELETE FROM alembic_version")
    connection.exec_driver_sql(
        "INSERT INTO alembic_version (version_num) VALUES (?)", (revision,)
    )


def upgrade_source_copy(
    source_path: Path,
    destination: Path,
    *,
    manifest: dict[str, Any],
    progress: dict[str, Any],
) -> dict[str, Any]:
    """把源库复制成副本，并把副本沿冻结链升到 head（只写副本）。

    WAL 纪律（R2 M-1）：复制前源库 ``-wal`` 必须为空（否则 ``shutil.copy2`` 只拿到主库
    文件、immutable 读不到已提交帧 → 静默丢行）；副本写完立刻 checkpoint（副本继承源库
    的 ``journal_mode``，WAL 模式下不合并会让后续 immutable 读到陈旧 head）。
    """
    source_hash = sha256_file(source_path)
    stat_before = source_path.stat()
    progress["source_wal"] = assert_wal_checkpointed(
        source_path, purpose="--upgrade-source 复制副本"
    )
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source_path, destination)
    copied_hash = sha256_file(destination)
    if copied_hash != source_hash:
        raise MigrationError("源库副本与原库 sha256 不一致：拒绝继续（源文件可能在复制中被改写）")

    with SqliteSource(f"sqlite:///{destination}") as copy_source:
        source_head = copy_source.alembic_head()
    revisions = frozen_revisions_after(source_head, manifest)
    progress["source_head"] = source_head
    progress["revisions_planned"] = [entry["revision"] for entry in revisions]
    if not revisions:
        _print(f"[SKIP] upgrade-source：副本已在 head（{source_head}），不重复升级")
    with readwrite_sqlite_engine(destination) as engine:
        for entry in revisions:
            statements = _frozen_statements(entry)
            expected = int(entry.get("statements") or 0)
            if not statements or len(statements) != expected:
                raise MigrationError(
                    f"冻结链 revision {entry['revision']} 语句数不符"
                    f"（manifest={expected} 实际={len(statements)}）：冻结文件被改动，拒绝升级"
                )
            with engine.begin() as connection:
                for statement in statements:
                    connection.exec_driver_sql(statement)
                _stamp_alembic_head(connection, str(entry["revision"]))
            progress["revisions_applied"].append(
                {"revision": entry["revision"], "statements": len(statements)}
            )
            _print(f"[PASS] upgrade-source:{entry['revision']} statements={len(statements)}")
    # 副本由本工具创建（允许写）：把 WAL 合并回主文件后再以 immutable 只读读取，
    # 否则 WAL 模式下的副本会读到「还没 stamp 的 head / 缺行」。
    progress["destination_wal"] = checkpoint_owned_copy(destination)
    with SqliteSource(f"sqlite:///{destination}") as upgraded_source:
        upgraded_head = upgraded_source.alembic_head()
        integrity = dict(upgraded_source.integrity_report())

    stat_after = source_path.stat()
    source_hash_after = sha256_file(source_path)
    unchanged = source_hash_after == source_hash and stat_after.st_mtime_ns == stat_before.st_mtime_ns
    if not unchanged:
        raise MigrationError("原库在 --upgrade-source 期间被改动：拒绝继续（只允许写副本）")
    return {
        "source_sha256": source_hash,
        "source_sha256_after": source_hash_after,
        "source_unchanged": unchanged,
        "destination_sha256": sha256_file(destination),
        "destination_head": upgraded_head,
        "integrity": integrity.get("integrity"),
        "foreign_key_violations": integrity.get("foreign_key_violations"),
        "tables": len(integrity.get("tables") or []),
    }


def destination_schema_gaps(destination: Path, planned: PlannedSchema) -> list[dict[str, Any]]:
    """副本的真实表/列 vs 计划 schema（``PlannedSchema`` = Alembic head 期望形状）。

    只看 ``alembic_version``（R2 m-1 前的实现）会漏掉「stamp 到 head 但 schema 仍 v1.0」
    的源库：副本 head=0014、表=25，``--upgrade-source`` 却报 PASS，到下一条 migrate 才红。
    这里比对表集合与列名集合，任何差异都算失败（列顺序不参与判定，与 gap 判定同口径）。
    """
    expected_tables = set(planned.tables())
    gaps: list[dict[str, Any]] = []
    with SqliteSource(f"sqlite:///{destination}") as copy_source:
        actual_tables = set(copy_source.table_names())
        for table in sorted(expected_tables - actual_tables):
            gaps.append(
                {"table": table, "missing_table": True, "missing_columns": [], "extra_columns": []}
            )
        for table in sorted(actual_tables - expected_tables):
            gaps.append(
                {"table": table, "extra_table": True, "missing_columns": [], "extra_columns": []}
            )
        for table in sorted(expected_tables & actual_tables):
            actual_columns = set(copy_source.columns_of(table))
            expected_columns = {column.name for column in planned.columns_of(table)}
            missing = sorted(expected_columns - actual_columns)
            extra = sorted(actual_columns - expected_columns)
            if missing or extra:
                gaps.append(
                    {"table": table, "missing_columns": missing, "extra_columns": extra}
                )
    return gaps


def _run_upgrade_source(args: argparse.Namespace, report: dict[str, Any]) -> int:
    """``--upgrade-source``：源库 → 副本（冻结链 0001→0014）→ 供正式迁移使用。"""
    source_path = sqlite_path_from_url(args.source)
    manifest = frozen_upgrade_manifest()
    frozen_head = str(manifest["head_revision"])
    code_head = code_alembic_head()
    report["code_head"] = code_head
    report["frozen_head"] = frozen_head
    if frozen_head != code_head:
        raise MigrationError(
            f"冻结迁移链 head={frozen_head} 与代码 head={code_head} 不一致："
            "请重新生成 scripts/sqlite_upgrade/（见其 README）"
        )
    source_report = verify_sqlite_source(source_path)
    report["source_wal"] = assert_wal_checkpointed(source_path, purpose="--upgrade-source")
    _print(
        f"[info] upgrade-source：源库 {source_path} 表={len(source_report['tables'])} "
        f"integrity={source_report['integrity']}（只读；以下只写副本）"
    )
    destination = (
        Path(args.upgrade_destination).expanduser()
        if args.upgrade_destination
        else source_path.with_name(f"{source_path.stem}.upgraded.db")
    )
    if destination.resolve() == source_path.resolve():
        raise UsageError("--upgrade-destination 不能与 --source 是同一个文件（只允许写副本）")
    if destination.exists():
        raise UsageError(
            f"--upgrade-destination 已存在：{destination}"
            "（拒绝覆盖；请换一个路径或先自行移走旧副本）"
        )
    progress: dict[str, Any] = {"revisions_applied": []}
    result = upgrade_source_copy(
        source_path, destination, manifest=manifest, progress=progress
    )
    report["upgrade_source"] = {
        "source": str(source_path),
        "destination": str(destination),
        "source_head": progress.get("source_head"),
        "revisions_planned": progress.get("revisions_planned"),
        "revisions_applied": progress["revisions_applied"],
        **result,
        "next": (
            f"python scripts/migrate_sqlite_to_pg.py --source sqlite:///{destination} "
            "--target postgresql+psycopg://... --dry-run"
        ),
    }
    report["source"] = {
        "path": str(source_path),
        "size_bytes": source_path.stat().st_size,
        "integrity": source_report["integrity"],
        "alembic_head": progress.get("source_head"),
        "tables": len(source_report["tables"]),
    }
    if result["destination_head"] != frozen_head:
        raise MigrationError(
            f"副本升级后 head={result['destination_head']!r} 与冻结链 head={frozen_head!r} 不一致"
        )
    # R2 m-1：head 对了不代表 schema 对了（形如「只把 alembic_version stamp 到 head」
    # 的源库会 0 revision 跳过并把 v1.0 schema 当 PASS）。这里比对真实表/列。
    schema_gaps = destination_schema_gaps(destination, PlannedSchema())
    report["upgrade_source"]["schema_gaps"] = schema_gaps
    report["upgrade_source"]["schema_verified_against"] = "PlannedSchema"
    if schema_gaps:
        raise MigrationError(
            f"--upgrade-source 副本 head={result['destination_head']}，但表/列与代码 "
            f"PlannedSchema 不一致（{len(schema_gaps)} 处，例如 {schema_gaps[:3]}）："
            "源库的 alembic_version 与实际 schema 不符（典型：stamp 到 head 但 schema 仍是 "
            "v1.0）。请换用真正的 v1.0 / v1.0.0-GA 源库重做 --upgrade-source，或先修复源库 "
            "schema（缺的表/列按对应 revision 的 DDL 补齐）后再升级"
        )
    _print(
        f"[PASS] upgrade-source：{len(progress['revisions_applied'])} 个 revision 应用到副本 "
        f"{destination}（head={result['destination_head']}，表={result['tables']}，"
        f"schema 与 PlannedSchema 一致）；原库 sha256 未变={result['source_unchanged']}"
    )
    _print(f"[info] 下一步：{report['upgrade_source']['next']}")
    return 0


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------


def _run_rollback(args: argparse.Namespace, report: dict[str, Any], *, code_head: str) -> int:
    """``--rollback``：只清目标库，**不读源库数据**（W4-6 R3 MINOR-1）。

    回滚不搬任何源数据，``-wal`` 是否已合并与「清空是否正确」无关：W4-6 的 WAL 闸门
    在这里同步豁免（与 JSON 严格/形状闸门对 ``--rollback`` 的豁免口径一致）。生产上
    console 仍在跑（``-wal`` 非空）时回滚必须可用 —— 它是逃生通道。
    源库只作为 ``--source`` 参数存在性检查与报告登记，不参与计划/数据。
    """
    source_path = sqlite_path_from_url(args.source)
    report["source_wal"] = wal_files(source_path)  # 只登记，不拦截
    _print(
        f"[info] rollback：只清空目标库；源库 {source_path} 不参与数据搬运"
        f"（不校验 -wal：{report['source_wal']['wal_bytes']} 字节）"
    )
    target = PgTarget(args.target)
    try:
        target_tables = set(target.tables()) - {MIGRATION_META_TABLE}
        report["target"] = {
            "database": target.parsed.database,
            "schema": target.schema,
            "server_version": target.server_version,
            "alembic_head": target.alembic_head(),
            "table_count": len(target_tables),
            "empty": not target_tables,
        }
        report["rollback_guards"] = rollback_guards(
            target, code_head=code_head, force=args.force_rollback
        )
        result = run_rollback(
            target, planned_tables=PlannedSchema().tables(), report=report
        )
        _print(
            f"[{'PASS' if result['ok'] else 'FAIL'}] rollback: 清空 "
            f"{result['tables_truncated']} 张表（其中计划外 fa_ 表 "
            f"{len(result['unplanned_fa_tables'])} 张），剩余非空 {result['remaining_rows']}，"
            f"其它表非空 {result['other_tables_with_rows']}"
        )
        return 0 if result["ok"] else 1
    finally:
        target.close()


def _print(message: str) -> None:
    print(message, flush=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="SQLite → PostgreSQL 存量数据迁移工具"
        "（preflight/copy/sequences/verify/resume/rollback）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--source", required=True, help="源库：sqlite:////data/flash_agent_console.db")
    parser.add_argument(
        "--target",
        default="",
        help="目标库：postgresql+psycopg://...（--upgrade-source 模式可省略）",
    )
    parser.add_argument(
        "--upgrade-source",
        action="store_true",
        help="把存量 v1.0/v1.0.0-GA 源库沿冻结链（0001→0014）升级到副本"
        "（只写副本，原库只读；不连目标库）",
    )
    parser.add_argument(
        "--upgrade-destination",
        default="",
        help="--upgrade-source 的副本输出路径（默认 <源库>.upgraded.db；已存在则拒绝）",
    )
    parser.add_argument("--dry-run", action="store_true", help="只做 preflight 与计划，不写目标库")
    parser.add_argument("--resume", action="store_true",
                        help="断点续传：跳过已完成（元数据行数与源内容指纹均一致）的表")
    parser.add_argument("--fresh", action="store_true", help="要求目标库为空（拒绝非空库，防误覆盖）")
    parser.add_argument("--rollback", action="store_true",
                        help="回退：清空目标库全部 fa_ 表数据并删除迁移元数据表（保留 schema）")
    parser.add_argument(
        "--yes",
        action="store_true",
        help="--rollback 的二次确认（破坏性操作：不加 --yes 直接 exit 2）",
    )
    parser.add_argument(
        "--force-rollback",
        action="store_true",
        help="--rollback 跳过「迁移元数据存在 / head 匹配」护栏（确认要清一个非本工具"
        "迁移过的库时使用；隐含 --yes）",
    )
    parser.add_argument("--verify-only", action="store_true", help="只跑 7 项校验（迁移后复核）")
    parser.add_argument("--no-schema", action="store_true", help="不自动执行 alembic upgrade head")
    parser.add_argument(
        "--allow-empty-json",
        action="store_true",
        help="空串 JSON 按 §5.4 兜底（数组列 '[]'/对象列 '{}'）并计入报告",
    )
    parser.add_argument("--batch-size", type=int, default=1000, help="单批 INSERT 行数（默认 1000）")
    parser.add_argument("--sample-rows", type=int, default=200, help="抽样逐字段比对行数（默认 200）")
    parser.add_argument("--report", default="", help="JSON 报告输出路径")
    parser.add_argument("--json", action="store_true", help="把 JSON 报告打印到 stdout")
    parser.add_argument(
        "--fail-after",
        type=int,
        default=None,
        help="故障注入：提交 N 张表后中断（演练 --resume 幂等；退出码 3）",
    )
    return parser


def _sequence_columns(target: PgTarget, table: str) -> list[TargetColumn]:
    """需要 setval 的列：IDENTITY 或带 nextval(...) 默认值的列。"""
    return [
        column
        for column in target.columns_of(table)
        if column.is_identity or (column.column_default or "").startswith("nextval(")
    ]


def _run(args: argparse.Namespace, report: dict[str, Any]) -> int:
    if args.upgrade_source:
        return _run_upgrade_source(args, report)
    code_head = code_alembic_head()
    json_columns = model_json_columns()
    report["code_head"] = code_head

    # 回滚只清目标库、不搬源数据：走独立路径（WAL 闸门按 W4-6 R3 MINOR-1 豁免）。
    if args.rollback:
        return _run_rollback(args, report, code_head=code_head)

    # R2 M-1：任何只读快照 / 文件复制之前先确认源库 WAL 已 checkpoint。
    report["source_wal"] = assert_wal_checkpointed(
        sqlite_path_from_url(args.source), purpose=f"{report.get('mode')} 源库体检"
    )

    with SqliteSource(args.source) as source:
        # ---- 0) preflight（源库侧永远先做：只读） ----
        plans, _ = plan_tables(source, None, json_columns=json_columns)
        json_stats = preflight_json_stats(source, plans)
        blob_stat = blob_stats(source, plans)
        # `--rollback` 只清空目标库，不搬任何 JSON：不做「空串 JSON strict」闸门
        # （否则一个与回退无关的历史脏值会挡住回退 —— 回退必须是可用的逃生通道）。
        # JSON **形状**闸门同理：回滚不拷数据，形状脏不影响清空。
        checks = check_source_preflight(
            source,
            plans,
            json_stats,
            allow_empty_json=args.allow_empty_json or args.rollback,
            enforce_json_shape=not args.rollback,
        )
        source_head = source.alembic_head()
        if source_head == code_head or args.rollback:
            checks.append(
                {"check": "source_head_matches_code", "passed": True, "detail": {"head": code_head}}
            )
        else:
            checks.append(
                {
                    "check": "source_head_matches_code",
                    "passed": False,
                    "detail": {
                        "source": source_head,
                        "code": code_head,
                        "hint": "源库需先升到 head：python scripts/migrate_sqlite_to_pg.py"
                        " --source <源库 SQLite 文件> --upgrade-source（只写源库副本、原库只读），"
                        "再用 --source 指向副本迁移；v1.1 运行期入口仍是 PG-only，不再接受 SQLite URL",
                    },
                }
            )
        report["source"] = {
            "path": str(source.path),
            "size_bytes": source.path.stat().st_size,
            "integrity": source.integrity_report().get("integrity"),
            "alembic_head": source_head,
            "wal": getattr(source, "wal_state", None),
            "tables": len(plans),
            "rows": sum(plan.source_rows for plan in plans),
            "per_table_rows": {plan.name: plan.source_rows for plan in plans},
            "json_columns": json_stats,
            "blob_columns": blob_stat,
        }
        report["plan"] = {"copy_order": [plan.name for plan in plans]}
        report["preflight"] = {
            "checks": checks,
            "ok": all(check["passed"] for check in checks),
        }
        for check in checks:
            _print(f"[{'PASS' if check['passed'] else 'FAIL'}] preflight:{check['check']}")
        if not report["preflight"]["ok"]:
            raise MigrationError("preflight 未通过，拒绝迁移（源库需先修复/升级到 head）")

        # ---- 目标库 ----
        target = PgTarget(args.target)
        try:
            target_tables = set(target.tables()) - {MIGRATION_META_TABLE}
            target_head = target.alembic_head()
            is_empty = not target_tables
            report["target"] = {
                "database": target.parsed.database,
                "schema": target.schema,
                "server_version": target.server_version,
                "alembic_head": target_head,
                "table_count": len(target_tables),
                "empty": is_empty,
            }
            _print(
                f"[info] target schema={target.schema} tables={len(target_tables)} "
                f"empty={is_empty} head={target_head}"
            )
            # 追加式表清单进 preflight 报告（W4-1 R1 MINOR-4）：运维在迁移前就能看到
            # 哪些表一旦需要「整表替换」就必须走 --rollback 路径。
            append_only = sorted(set(APPEND_ONLY_TABLES) | target.append_only_tables())
            report["preflight"]["append_only_tables"] = append_only
            if append_only:
                _print(f"[info] append-only 表（禁止整表替换）：{append_only}")

            # ---- 1) schema ----
            if is_empty and not args.dry_run:
                if args.no_schema:
                    raise MigrationError(
                        "目标库为空且指定了 --no-schema：请先人工 alembic upgrade head"
                    )
                _print(f"[info] 目标库为空 → alembic upgrade head（{code_head}）")
                target.ensure_schema(code_head)
                report["schema_applied"] = True
                target_head = target.alembic_head()
            elif not is_empty and target_head != code_head:
                # dry-run 与正式迁移同一判定（W4-6 R1 m-1）：目标库 head 不匹配时
                # dry-run 也必须红，否则演练会给假绿灯。
                raise MigrationError(
                    f"目标库 schema 与代码 head 不匹配（target={target_head} code={code_head}）："
                    "拒绝迁移（先对目标库执行 alembic upgrade head，或 --rollback 后重建）"
                )

            # dry-run 在空目标库上按**计划 schema**（ORM=Alembic head）做同一套 gap 判定：
            # 正式迁移此时会先 alembic upgrade head 再内省，二者得到的列集合一致。
            gap_schema = PlannedSchema() if (is_empty and args.dry_run) else target
            plans, gaps = plan_tables(
                source,
                gap_schema,
                json_columns=json_columns,
            )
            report["preflight"]["schema_gaps"] = gaps
            if gaps:
                raise MigrationError(f"源库与目标库 schema 不一致：{gaps[:5]}")

            if args.dry_run:
                report["dry_run"] = {
                    "would_copy": [
                        {"table": plan.name, "rows": plan.source_rows} for plan in plans
                    ],
                    "would_apply_schema": is_empty,
                    "target_non_empty": not is_empty,
                }
                _print(
                    f"[PASS] dry-run：{len(plans)} 张表 / "
                    f"{sum(plan.source_rows for plan in plans)} 行待迁移（未写入目标库）"
                )
                return 0

            target.ensure_metadata_table()

            # ---- 2) copy ----
            if args.verify_only:
                report["copy"] = {"tables": [], "skipped_resumed": [], "skipped": True}
            else:
                _print(f"[info] copy：{len(plans)} 张表（外键拓扑顺序）")
                report["copy"] = {"tables": [], "skipped_resumed": []}
                copy_tables(
                    source,
                    target,
                    plans,
                    batch_size=args.batch_size,
                    allow_empty_json=args.allow_empty_json,
                    resume=args.resume,
                    fresh=args.fresh,
                    source_head=source_head,
                    fail_after=args.fail_after,
                    progress=report["copy"],
                )
                for entry in report["copy"]["tables"]:
                    _print(
                        f"[PASS] copy:{entry['table']} rows={entry['rows']} "
                        f"sha256={entry['sha256'][:12]}… {entry['seconds']}s"
                    )
                for entry in report["copy"]["skipped_resumed"]:
                    _print(
                        f"[SKIP] copy:{entry['table']} rows={entry['rows']}"
                        "（resume: 行数与内容指纹均一致）"
                    )
                for entry in report["copy"]["resume_rejected"]:
                    _print(
                        f"[RECOPY] copy:{entry['table']}（resume 元数据不再匹配：{entry['reason']}）"
                    )
                report["copy"]["rows"] = sum(
                    entry["rows"] for entry in report["copy"]["tables"]
                )

                # ---- 3) sequences ----
                target.connection.commit()
                for plan in plans:
                    for column in _sequence_columns(target, plan.name):
                        state = target.sequence_state(plan.name, column.name)
                        if state is not None:
                            report["sequences"].append(state)
                            _print(
                                f"[PASS] sequences:{plan.name}.{column.name} "
                                f"max_id={state['max_id']} nextval={state['nextval']}"
                            )
                target.connection.commit()

            # ---- 4) verify ----
            ctx = VerifyContext(
                source=source,
                target=target,
                plans=plans,
                code_head=code_head,
                sample_rows=args.sample_rows,
                allow_empty_json=args.allow_empty_json,
            )
            report["verify"] = run_verify(ctx)
            for check in report["verify"]["checks"]:
                _print(f"[{'PASS' if check['passed'] else 'FAIL'}] verify:{check['name']}")
            _print(f"[info] verify: {report['verify']['passed']}/{len(VERIFY_CHECKS)} 项通过")
            return 0 if report["verify"]["ok"] else 1
        finally:
            target.close()


def main(argv: Sequence[str] | None = None) -> int:
    started = time.monotonic()
    report: dict[str, Any] = {"tool": "migrate_sqlite_to_pg", "version": "v1.1-w4-1"}
    args: argparse.Namespace | None = None
    exit_code = 1
    try:
        args = build_parser().parse_args(argv)
        if args.batch_size < 1:
            raise UsageError("--batch-size 必须 >= 1")
        if args.sample_rows < 0:
            raise UsageError("--sample-rows 必须 >= 0")
        if args.dry_run and (args.rollback or args.fresh or args.verify_only):
            raise UsageError("--dry-run 不能与 --rollback/--fresh/--verify-only 组合")
        if args.rollback and (args.fresh or args.verify_only or args.resume):
            raise UsageError("--rollback 不能与 --fresh/--verify-only/--resume 组合")
        # W4-1 R1 MINOR-3：--rollback 是「一条命令清空 36 张表」的破坏性操作。
        # 强制二次确认（--yes），并要求目标库能证明是「本工具迁移过的库」（见 rollback_guards）。
        if args.yes and not args.rollback:
            raise UsageError("--yes 只能与 --rollback 一起使用（它是 --rollback 的二次确认）")
        if args.force_rollback and not args.rollback:
            raise UsageError("--force-rollback 只能与 --rollback 一起使用")
        if args.rollback and not (args.yes or args.force_rollback):
            raise UsageError(
                "--rollback 会清空目标库全部 fa_ 表数据（保留 schema），必须显式确认："
                "请加 --yes（清空本工具迁移的目标库）或 --force-rollback"
                "（确认要清一个非本工具迁移过的库）"
            )
        if args.rollback:
            for flag, value in (
                ("--no-schema", args.no_schema),
                ("--allow-empty-json", args.allow_empty_json),
                ("--fail-after", args.fail_after is not None),
            ):
                if value:
                    raise UsageError(f"--rollback 只清目标库数据，不接受 {flag}")
        if args.upgrade_source:
            # 升级源库副本是离线动作：不连目标库、不做迁移/回退/复核组合。
            if args.rollback or args.verify_only or args.resume or args.fresh or args.dry_run:
                raise UsageError(
                    "--upgrade-source 不能与 --dry-run/--rollback/--verify-only/--resume/--fresh 组合"
                )
            if args.target:
                raise UsageError("--upgrade-source 只写源库副本、不连目标库：不要同时给 --target")
            if args.no_schema or args.fail_after is not None or args.allow_empty_json:
                raise UsageError("--upgrade-source 不接受 --no-schema/--fail-after/--allow-empty-json")
        elif not args.target:
            raise UsageError("--target 必填（postgresql+psycopg://...）；只有 --upgrade-source 例外")
        elif args.upgrade_destination:
            raise UsageError("--upgrade-destination 只能与 --upgrade-source 一起使用")

        report.update(
            {
                "started_at": utc_now(),
                "source_url": redact_url(args.source),
                "target_url": redact_url(args.target),
                "mode": (
                    "upgrade-source" if args.upgrade_source
                    else "rollback" if args.rollback
                    else "verify-only" if args.verify_only
                    else "dry-run" if args.dry_run
                    else "migrate"
                ),
                "options": {
                    "resume": args.resume,
                    "fresh": args.fresh,
                    "batch_size": args.batch_size,
                    "allow_empty_json": args.allow_empty_json,
                    "no_schema": args.no_schema,
                    "upgrade_source": args.upgrade_source,
                    "rollback": args.rollback,
                    "yes": args.yes,
                    "force_rollback": args.force_rollback,
                },
                "preflight": {"checks": [], "ok": False},
                "copy": {},
                "sequences": [],
                "verify": {},
                "upgrade_source": {},
                "ok": False,
            }
        )
        exit_code = _run(args, report)
        report["ok"] = exit_code == 0
    except SimulatedCrash as exc:
        report["interrupted"] = str(exc)
        report["ok"] = False
        _print(f"[INTERRUPTED] {exc}")
        exit_code = 3
    except UsageError as exc:
        report["error"] = str(exc)
        print(f"[usage] ERROR {exc}", file=sys.stderr, flush=True)
        exit_code = 2
    except MigrationError as exc:
        report["error"] = redact_urls(str(exc))
        print(f"[migrate] ERROR {report['error']}", file=sys.stderr, flush=True)
        exit_code = 1
    except Exception as exc:  # noqa: BLE001 - 驱动/网络异常统一收敛为退出码 1
        message = redact_urls(f"{type(exc).__name__}: {exc}")
        report["error"] = message
        print(f"[migrate] ERROR {message}", file=sys.stderr, flush=True)
        exit_code = 1
    return _finish(report, args, started, exit_code)


def _finish(
    report: dict[str, Any], args: argparse.Namespace | None, started: float, exit_code: int
) -> int:
    report.setdefault("ok", False)
    report["finished_at"] = utc_now()
    report["duration_s"] = round(time.monotonic() - started, 3)
    report["exit_code"] = exit_code
    payload = json.dumps(report, ensure_ascii=False, indent=2, default=str)
    if args is not None and args.report:
        path = Path(args.report)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(payload + "\n", encoding="utf-8")
        _print(f"[report] {path}")
    if args is not None and args.json:
        print(payload)
    _print(
        f"[summary] ok={report['ok']} exit={exit_code} duration={report['duration_s']}s "
        f"mode={report.get('mode')}"
    )
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
