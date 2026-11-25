"""备份 / 校验 / 恢复（B-01；v1.1 起双方言）。

- **SQLite（过渡期，W3-7 移除）**：Python sqlite3 的 Online Backup API
  （`Connection.backup`），可在 WAL 模式下对活跃库做一致性快照，无需停机
  （需求 §8.1 生产说明 4）。
- **PostgreSQL**：`pg_dump --format=custom`（自定义格式，可用 `pg_restore`
  选择性恢复）→ `pg_restore --list` 校验归档可解析 → `pg_restore` 恢复到**全新空库**
  并核对表数/alembic head。设计依据 `01_postgresql_migration.md` §5.6。

纪律
----
- 口令只经 ``PGPASSWORD`` 环境变量传给子进程，**绝不进 argv / 日志 / 异常文本**；
- `pg_dump` 先写 ``.partial-*`` 临时文件，校验通过后才原子改名：**失败不产生半截备份**；
- 恢复**拒绝**指向源库或非空库（PG 没有文件级 `.pre-restore` 副本可退）。
"""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import Engine
from sqlalchemy.engine import URL, make_url

from console.db.base import BUSY_TIMEOUT_MS
from shared.protocols.urls import redact_urls


class BackupError(RuntimeError):
    """备份或恢复失败。"""


@dataclass(frozen=True, slots=True)
class BackupResult:
    id: str
    file_path: str
    size_bytes: int
    checksum: str
    started_at: str
    completed_at: str
    #: 产物所属方言（`sqlite` / `postgresql`）——落 `fa_backups.db_dialect`
    dialect: str = "sqlite"
    #: 产物格式（SQLite 文件库 `sqlite`；PG 归档 `custom`）——落 `fa_backups.backup_format`
    backup_format: str = "sqlite"
    #: 源库服务端版本（PG `16.16`；SQLite 为库文件 `user_version` 之外的引擎版本，留空）——
    #: 落 `fa_backups.server_version`
    server_version: str | None = None


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def database_path(engine: Engine) -> Path:
    raw = engine.url.database
    if not raw or raw == ":memory:":
        raise BackupError("内存数据库不支持在线备份")
    return Path(raw)


def create_backup(engine: Engine, backup_dir: str | Path, *, label: str = "") -> BackupResult:
    """创建一致性在线备份并返回元数据（调用方负责写入 fa_backups）。"""
    source_path = database_path(engine)
    if not source_path.exists():
        raise BackupError(f"数据库文件不存在: {source_path}")

    target_dir = Path(backup_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    suffix = f"-{label}" if label else ""
    backup_id = str(uuid.uuid4())
    target_path = target_dir / f"flash_agent_console-{stamp}-{backup_id[:8]}{suffix}.db"

    started_at = _utc_now()
    try:
        with sqlite3.connect(str(source_path), timeout=BUSY_TIMEOUT_MS / 1000) as src:
            src.execute("PRAGMA busy_timeout=5000")
            with sqlite3.connect(str(target_path)) as dst:
                src.backup(dst)
                dst.execute("PRAGMA journal_mode=DELETE")
    except sqlite3.Error as exc:  # pragma: no cover - 依赖文件系统故障
        raise BackupError(f"在线备份失败: {exc}") from exc

    verify_backup(target_path)
    return BackupResult(
        id=backup_id,
        file_path=str(target_path),
        size_bytes=target_path.stat().st_size,
        checksum=_sha256_file(target_path),
        started_at=started_at,
        completed_at=_utc_now(),
    )


def verify_backup(path: str | Path, *, expected_tables: int | None = None) -> dict[str, object]:
    """校验备份可用性：integrity_check / foreign_key_check / 表数量。"""
    backup_path = Path(path)
    if not backup_path.exists():
        raise BackupError(f"备份文件不存在: {backup_path}")
    try:
        with sqlite3.connect(f"file:{backup_path}?mode=ro", uri=True) as conn:
            integrity = conn.execute("PRAGMA integrity_check").fetchone()
            if not integrity or integrity[0] != "ok":
                raise BackupError(f"integrity_check 失败: {integrity}")
            fk_violations = conn.execute("PRAGMA foreign_key_check").fetchall()
            if fk_violations:
                raise BackupError(f"foreign_key_check 发现 {len(fk_violations)} 条违规")
            tables = [
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name NOT LIKE 'sqlite_%' AND name != 'alembic_version' ORDER BY name"
                )
            ]
    except sqlite3.Error as exc:
        raise BackupError(f"备份校验失败: {exc}") from exc

    if expected_tables is not None and len(tables) != expected_tables:
        raise BackupError(f"表数量不符：期望 {expected_tables}，实际 {len(tables)}")
    return {"integrity": "ok", "foreign_key_violations": 0, "tables": tables}


def restore_backup(
    backup_path: str | Path, target_path: str | Path, *, safety_copy: bool = True
) -> dict[str, object]:
    """从备份恢复到目标库（就地恢复，不删除目标文件）。

    恢复前先把现有目标库另存为 `.pre-restore` 副本，避免恢复失败造成数据丢失。
    恢复后重新校验 integrity / foreign_key。
    """
    backup = Path(backup_path)
    target = Path(target_path)
    verify_backup(backup)

    safety_path: Path | None = None
    if safety_copy and target.exists():
        safety_path = target.with_suffix(target.suffix + ".pre-restore")
        shutil.copy2(target, safety_path)

    try:
        # 清掉目标库残留的 WAL/SHM，否则就地覆盖会出现 database is locked 或脏页
        if target.exists():
            with sqlite3.connect(str(target)) as checkpoint:
                checkpoint.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        for suffix in ("-wal", "-shm"):
            Path(f"{target}{suffix}").unlink(missing_ok=True)
        with sqlite3.connect(str(backup)) as src, sqlite3.connect(str(target)) as dst:
            src.backup(dst)
        with sqlite3.connect(str(target)) as dst:
            dst.execute("PRAGMA journal_mode=WAL")
    except sqlite3.Error as exc:
        raise BackupError(f"恢复失败: {exc}") from exc

    report = verify_backup(target)
    report["safety_copy"] = str(safety_path) if safety_path else None
    report["checksum"] = _sha256_file(target)
    return report


# ======================================================================
# PostgreSQL：pg_dump --format=custom → pg_restore --list → pg_restore
# ======================================================================

#: 归档格式（`pg_dump --format=custom`；落 `fa_backups.backup_format`）
PG_BACKUP_FORMAT = "custom"
#: `pg_dump` 可执行文件/命令前缀（允许 ``ssh ... docker exec ... pg_dump`` 这类转发前缀，
#: 供容器化开发环境使用；生产默认就地安装的 ``pg_dump``）
PG_DUMP_ENV = "FA_PG_DUMP_BIN"
PG_RESTORE_ENV = "FA_PG_RESTORE_BIN"
DEFAULT_PG_DUMP = "pg_dump"
DEFAULT_PG_RESTORE = "pg_restore"
#: 备份/恢复子进程超时（秒）——防止 pg_dump 卡住把请求线程拖死
PG_TIMEOUT_ENV = "FA_PG_BACKUP_TIMEOUT_SECONDS"
DEFAULT_PG_TIMEOUT_SECONDS = 900

#: ``pg_restore --list`` 的目录条目：``215; 1259 16385 TABLE public fa_users owner``
_TOC_ENTRY = re.compile(r"^(?P<id>\d+);\s+(?P<oid>\d+)\s+(?P<parent>\d+)\s+(?P<rest>.+)$")
_TOC_HEADER = re.compile(r"^;\s+(?P<key>[A-Za-z][^:]*):\s*(?P<value>.*)$")
#: 双词目录类型（其余类型为单 token）——避免把 ``TABLE DATA`` 误切成一词类型
_TWO_WORD_KINDS = ("TABLE DATA", "SEQUENCE SET", "SEQUENCE OWNED BY",
                   "MATERIALIZED VIEW", "MATERIALIZED VIEW DATA", "FOREIGN TABLE")


def _command_parts(env_var: str, default: str) -> list[str]:
    """读取可执行文件（或命令前缀），按 shell 词法切分；空值走默认。"""
    raw = os.environ.get(env_var, "").strip()
    if not raw:
        return [default]
    parts = shlex.split(raw)
    if not parts:
        raise BackupError(f"{env_var} 解析为空：无法确定可执行文件")
    return parts


def _pg_timeout_seconds() -> float:
    try:
        value = float(os.environ.get(PG_TIMEOUT_ENV, DEFAULT_PG_TIMEOUT_SECONDS))
    except ValueError:
        value = float(DEFAULT_PG_TIMEOUT_SECONDS)
    return max(5.0, value)


def _as_pg_url(target: str | URL | Engine) -> URL:
    """归一化 PG 连接目标（``Engine`` / DSN 字符串 / ``URL``）。"""
    if isinstance(target, Engine):
        return make_url(str(target.url))
    if isinstance(target, URL):
        url = target
    else:
        try:
            url = make_url(str(target))
        except Exception as exc:  # noqa: BLE001 - 畸形 DSN 一律 fail-closed
            raise BackupError("无法解析 PostgreSQL 连接串") from exc
    if url.get_backend_name() != "postgresql":
        raise BackupError(
            f"备份/恢复需要 PostgreSQL 连接串（实际方言 {url.get_backend_name()!r}）"
        )
    return url


def _pg_connection_args(url: URL) -> tuple[list[str], dict[str, str]]:
    """构造 pg_dump/pg_restore 的连接参数；口令只经环境变量（绝不进 argv）。"""
    args: list[str] = []
    # 显式给出 -d：否则工具会读 PGDATABASE 等环境变量，行为依赖部署机（不可复现）
    if url.database:
        args += ["--dbname", url.database]
    if url.host:
        args += ["--host", url.host]
    if url.port:
        args += ["--port", str(url.port)]
    if url.username:
        args += ["--username", url.username]
    extra: dict[str, str] = {"PGAPPNAME": "flashagent-console-backup"}
    if url.password:
        extra["PGPASSWORD"] = url.password
    sslmode = url.query.get("sslmode") if url.query else None
    if sslmode:
        extra["PGSSLMODE"] = str(sslmode)
    return args, extra


def _pg_subprocess_env(extra: dict[str, str]) -> dict[str, str]:
    base = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
    base.update(extra)
    return base


def _redact(text: str, *, password: str | None) -> str:
    """异常/日志文本脱敏：口令字面量 + 任何 URL 形态的凭据。"""
    cleaned = redact_urls(text or "")
    if password:
        cleaned = cleaned.replace(password, "***")
    return cleaned


def _stderr_tail(proc: subprocess.CompletedProcess[bytes], *, password: str | None) -> str:
    raw = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
    if not raw:
        return "（无 stderr 输出）"
    lines = [line for line in raw.splitlines() if line.strip()]
    return _redact("\n".join(lines[-8:]), password=password)


def _parse_toc(listing: str) -> dict[str, object]:
    """解析 ``pg_restore --list`` 输出：表清单 + 归档头元数据。"""
    tables: list[str] = []
    entries = 0
    meta: dict[str, str] = {}
    for line in listing.splitlines():
        header = _TOC_HEADER.match(line)
        if header:
            meta[header.group("key").strip().lower()] = header.group("value").strip()
            continue
        entry = _TOC_ENTRY.match(line)
        if not entry:
            continue
        entries += 1
        tokens = entry.group("rest").split()
        kind = tokens[0] if tokens else ""
        pair = " ".join(tokens[:2])
        if pair in _TWO_WORD_KINDS:
            kind = pair
            tokens = tokens[2:]
        else:
            tokens = tokens[1:]
        if kind == "TABLE DATA" and len(tokens) >= 2:
            tables.append(tokens[1])  # "<schema> <table> <owner>"
    return {"tables": sorted(set(tables)), "entries": entries, "meta": meta}


def verify_postgres_backup(
    path: str | Path,
    *,
    expected_tables: int | None = None,
    restore_cmd: list[str] | None = None,
) -> dict[str, object]:
    """校验 PG 归档：``pg_restore --list`` 可解析 + （可选）表数量匹配。

    ``pg_restore --list`` 只读归档本身（不连数据库），因此不需要任何凭据；
    归档被截断/损坏/不是 custom 格式时退出码非 0，这里 fail-closed。
    """
    dump = Path(path)
    if not dump.exists():
        raise BackupError(f"备份文件不存在: {dump}")
    if dump.stat().st_size == 0:
        raise BackupError(f"备份文件为空: {dump}")

    cmd = restore_cmd or _command_parts(PG_RESTORE_ENV, DEFAULT_PG_RESTORE)
    try:
        with dump.open("rb") as handle:
            proc = subprocess.run(  # noqa: S603 - 命令来自部署配置，参数为常量
                [*cmd, "--list"],
                stdin=handle,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=_pg_timeout_seconds(),
            )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BackupError(f"无法执行 pg_restore --list: {type(exc).__name__}") from exc

    if proc.returncode != 0:
        raise BackupError(
            f"pg_restore --list 失败（退出码 {proc.returncode}）：{_stderr_tail(proc, password=None)}"
        )

    parsed = _parse_toc(proc.stdout.decode("utf-8", errors="replace"))
    tables = [name for name in parsed["tables"] if name != "alembic_version"]
    if not tables:
        raise BackupError("归档目录中没有 TABLE DATA 条目（可能是空归档或格式不匹配）")
    if expected_tables is not None and len(tables) != expected_tables:
        raise BackupError(f"表数量不符：期望 {expected_tables}，实际 {len(tables)}")

    meta = parsed["meta"]
    return {
        "integrity": "ok",
        "dialect": "postgresql",
        "backup_format": PG_BACKUP_FORMAT,
        "archive_format": meta.get("format"),
        "server_version": meta.get("dumped from database version"),
        "database": meta.get("dbname"),
        "toc_entries": parsed["entries"],
        "tables": tables,
        "checksum": None,
    }


def create_postgres_backup(
    engine: Engine, backup_dir: str | Path, *, label: str = ""
) -> BackupResult:
    """``pg_dump --format=custom`` 备份 + ``pg_restore --list`` 校验。

    产物先写同目录 ``.partial-*``，校验通过才 ``os.replace`` 成正式文件名：
    pg_dump 非 0 退出/超时/校验失败都会删掉临时文件（设计 §5.6「失败不产生半截文件」）。
    """
    url = _as_pg_url(engine)
    target_dir = Path(backup_dir)
    target_dir.mkdir(parents=True, exist_ok=True)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    suffix = f"-{label}" if label else ""
    backup_id = str(uuid.uuid4())
    filename = f"flash_agent_console-{stamp}-{backup_id[:8]}{suffix}.dump"
    target_path = target_dir / filename
    partial_path = target_dir / f".{filename}.partial-{uuid.uuid4().hex[:8]}"

    dump_cmd = _command_parts(PG_DUMP_ENV, DEFAULT_PG_DUMP)
    conn_args, env_extra = _pg_connection_args(url)
    argv = [
        *dump_cmd,
        "--format=custom",
        "--no-owner",
        "--no-privileges",
        "--no-password",  # 非交互：没有可用口令就失败，绝不阻塞等输入
        *conn_args,
    ]

    started_at = _utc_now()
    try:
        with partial_path.open("wb") as out:
            proc = subprocess.run(  # noqa: S603 - 命令来自部署配置，参数为常量
                argv,
                stdout=out,
                stderr=subprocess.PIPE,
                env=_pg_subprocess_env(env_extra),
                timeout=_pg_timeout_seconds(),
            )
    except subprocess.TimeoutExpired as exc:
        partial_path.unlink(missing_ok=True)
        raise BackupError("pg_dump 超时（已删除临时文件，未产生半截备份）") from exc
    except OSError as exc:
        partial_path.unlink(missing_ok=True)
        raise BackupError(f"无法执行 pg_dump: {type(exc).__name__}") from exc

    if proc.returncode != 0:
        partial_path.unlink(missing_ok=True)
        raise BackupError(
            f"pg_dump 失败（退出码 {proc.returncode}）："
            f"{_stderr_tail(proc, password=url.password)}"
        )

    try:
        info = verify_postgres_backup(partial_path)
        os.replace(partial_path, target_path)
    except BaseException:
        partial_path.unlink(missing_ok=True)
        raise

    return BackupResult(
        id=backup_id,
        file_path=str(target_path),
        size_bytes=target_path.stat().st_size,
        checksum=_sha256_file(target_path),
        started_at=started_at,
        completed_at=_utc_now(),
        dialect="postgresql",
        backup_format=PG_BACKUP_FORMAT,
        server_version=str(info.get("server_version") or "") or None,
    )


def postgres_row_counts(target: str | URL | Engine) -> dict[str, int]:
    """逐表行数（``fa_`` 表，排除 ``alembic_version``）——恢复演练一致性比对用。"""
    from sqlalchemy import text

    url = _as_pg_url(target)
    engine = target if isinstance(target, Engine) else _engine_for(url)
    owns_engine = not isinstance(target, Engine)
    try:
        with engine.connect() as conn:
            names = [
                row[0]
                for row in conn.execute(
                    text(
                        "SELECT table_name FROM information_schema.tables "
                        "WHERE table_schema = 'public' AND table_name LIKE 'fa\\_%' "
                        "AND table_name <> 'alembic_version' ORDER BY 1"
                    )
                )
            ]
            counts: dict[str, int] = {}
            for name in names:
                counts[name] = int(
                    conn.execute(text(f'SELECT count(*) FROM public."{name}"')).scalar_one()
                )
        return counts
    finally:
        if owns_engine:
            engine.dispose()


def _engine_for(url: URL) -> Engine:
    """按 URL 建只读用 Engine（不池化、短连接；调用方负责 dispose）。"""
    from sqlalchemy import create_engine

    return create_engine(url, poolclass=None)


def _postgres_schema_facts(target: str | URL) -> dict[str, object]:
    """恢复后的事实核对：``fa_`` 表数 + ``alembic_version`` head。"""
    from sqlalchemy import text

    url = _as_pg_url(target)
    engine = _engine_for(url)
    try:
        with engine.connect() as conn:
            tables = [
                row[0]
                for row in conn.execute(
                    text(
                        "SELECT table_name FROM information_schema.tables "
                        "WHERE table_schema = 'public' AND table_name LIKE 'fa\\_%' ORDER BY 1"
                    )
                )
            ]
            head: str | None = None
            try:
                head = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
            except Exception:  # noqa: BLE001 - 归档里没有 alembic_version 时不算致命
                conn.rollback()
        return {"table_count": len(tables), "tables": tables, "alembic_head": head}
    finally:
        engine.dispose()


def _occupied_objects(conn, *, schema: str = "public") -> dict[str, list[str]]:  # noqa: ANN001
    """目标 schema 内已存在的对象（表 / 序列 / 枚举类型）—— 恢复前的非空判定。

    m-2（W3-6 R1）：旧实现只数 ``fa_`` 前缀的表。归档里不只有 ``fa_`` 表：``CREATE TABLE`` /
    ``CREATE SEQUENCE`` / ``CREATE TYPE`` 任一已存在都会让 ``pg_restore`` 在**中途**失败
    （虽有 ``--single-transaction`` 兜底不留半截，但应在动手前就拒绝）。这里一次问清三类对象，
    恢复前给出「哪些对象占了位」的可读清单。
    """
    from sqlalchemy import text

    tables = [
        row[0]
        for row in conn.execute(
            text(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = :schema ORDER BY 1"
            ),
            {"schema": schema},
        )
    ]
    sequences = [
        row[0]
        for row in conn.execute(
            text(
                "SELECT sequence_name FROM information_schema.sequences "
                "WHERE sequence_schema = :schema ORDER BY 1"
            ),
            {"schema": schema},
        )
    ]
    enum_types = [
        row[0]
        for row in conn.execute(
            text(
                "SELECT t.typname FROM pg_type t "
                "JOIN pg_namespace n ON n.oid = t.typnamespace "
                "WHERE n.nspname = :schema AND t.typtype = 'e' ORDER BY 1"
            ),
            {"schema": schema},
        )
    ]
    return {"表": tables, "序列": sequences, "枚举类型": enum_types}


def _reject_occupied_target(database: str, occupied: dict[str, list[str]]) -> None:
    """目标库已有对象 → 拒绝恢复（fail-closed，恢复前而不是中途失败）。"""
    total = sum(len(items) for items in occupied.values())
    if not total:
        return
    summary = "、".join(
        f"{len(items)} 个{label}（{', '.join(items[:5])}{'…' if len(items) > 5 else ''}）"
        for label, items in occupied.items()
        if items
    )
    raise BackupError(
        f"目标库 {database!r} 非空（已有 {total} 个对象：{summary}）：拒绝覆盖（需先创建空库）"
    )


def restore_postgres_backup(
    source: str | Path,
    target: str | URL,
    *,
    source_database: str | None = None,
) -> dict[str, object]:
    """把 PG 归档恢复到**全新空库**并核对表数/alembic head。

    安全约束（与 SQLite `.pre-restore` 副本等价的兜底）：
    1. 目标库必须已存在（本函数不建库，避免误建）；
    2. 目标库的 ``public`` schema 内不得有**任何**对象（表 / 序列 / 枚举类型；
       m-2：旧实现只数 ``fa_`` 表，非 ``fa_`` 同名对象要到 ``pg_restore`` 中途才暴露）；
    3. 目标库不得是源库本身（``source_database`` 比对）。
    """
    from sqlalchemy import text

    dump = Path(source)
    verify_postgres_backup(dump)
    target_url = _as_pg_url(target)
    database = target_url.database
    if not database:
        raise BackupError("PG 恢复目标缺少数据库名")
    if source_database and database == source_database:
        raise BackupError(f"拒绝把备份恢复回源库 {database!r}")

    probe_engine = _engine_for(target_url)
    try:
        try:
            with probe_engine.connect() as conn:
                occupied = _occupied_objects(conn)
        except BackupError:
            raise
        except Exception as exc:  # noqa: BLE001 - 库不存在/无权限都按「不可恢复」处理
            raise BackupError(
                f"目标库 {database!r} 不可用（需先创建空库）：{type(exc).__name__}"
            ) from exc
    finally:
        probe_engine.dispose()

    _reject_occupied_target(database, occupied)

    restore_cmd = _command_parts(PG_RESTORE_ENV, DEFAULT_PG_RESTORE)
    conn_args, env_extra = _pg_connection_args(target_url)
    argv = [
        *restore_cmd,
        "--no-owner",
        "--no-privileges",
        "--no-password",
        "--single-transaction",  # 恢复要么整体成功要么整体回滚，不留半截 schema
        "--exit-on-error",
        *conn_args,
    ]
    try:
        with dump.open("rb") as handle:
            proc = subprocess.run(  # noqa: S603 - 命令来自部署配置，参数为常量
                argv,
                stdin=handle,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=_pg_subprocess_env(env_extra),
                timeout=_pg_timeout_seconds(),
            )
    except subprocess.TimeoutExpired as exc:
        raise BackupError("pg_restore 超时（目标库已按单事务回滚）") from exc
    except OSError as exc:
        raise BackupError(f"无法执行 pg_restore: {type(exc).__name__}") from exc

    if proc.returncode != 0:
        raise BackupError(
            f"pg_restore 失败（退出码 {proc.returncode}）："
            f"{_stderr_tail(proc, password=target_url.password)}"
        )

    facts = _postgres_schema_facts(target_url)
    return {
        "integrity": "ok",
        "dialect": "postgresql",
        "backup_format": PG_BACKUP_FORMAT,
        "source": str(dump),
        "target_database": database,
        "safety_copy": None,  # PG 侧以「目标库必须为空」代替文件级安全副本
        "checksum": _sha256_file(dump),
        "table_count": facts["table_count"],
        "alembic_head": facts["alembic_head"],
        "tables": facts["tables"],
    }

