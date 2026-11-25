"""启动期存储类型守卫：Console 热库必须落在**本地**文件系统（fail-closed）。

为什么必须有这道闸
------------------
2026-11-21 测试服务器事故：Console 的 ``/data`` 放在 NFS 上，真实并发写流量
（心跳 + 配置下发 + L1~L4 派发）下 NFS 写延迟约 2.8s（本地盘约 0.3s），
多个写事务在进程内写闸（``console/db/base.py``）上排队，击穿 6s 写闸预算 →
``write gate timeout`` → control plane tick 失败 → Console unhealthy、L1~L4 全部超时。

旧版 0.1.0 同样跑在 NFS 上 17h 零错误，但它没有写闸、写路径也轻 —— "旧版能跑"
不构成对 NFS 的支持。SQLite WAL 依赖本地文件锁，网络盘的语义（缓存、锁、延迟）
都不满足，因此这里**拒绝启动**而不是降级运行：误部署当场失败，比线上全超时好排障。

判定方式
--------
``statfs(2)`` 的 ``f_type`` 魔数（不依赖 ``/proc/mounts``，容器内也可靠）。Python 3.13/3.14
的 ``os`` 模块**没有** ``os.statfs``（只有 ``statvfs``，不含 ``f_type``），因此这里用
``ctypes`` 直接调用 libc 的 ``statfs``，并用 256 字节缓冲区只读首字段 ``f_type``
（``struct statfs`` 的首字段类型为 ``long``，缓冲区足够大即可，避免绑定具体架构的布局）。
若将来标准库提供 ``os.statfs``，优先使用它。

- NFS ``0x6969``、SMB/CIFS（``0xFF534D42`` / ``0xFE534D42`` / ``0x517B``）、
  FUSE ``0x65735546``（可能是本地 fuse-overlayfs，但也可能是 rclone/sshfs/s3fs 之类的网络盘，
  无法在此静态区分，按 fail-closed 拒绝）、Ceph ``0x00C36400``、Lustre ``0x0BD00BD0``、
  AFS ``0x5346414F``、9P ``0x01021997``、CODA ``0x73757245``、GPFS ``0x47504653``。

未知魔数按「本地」放行（Linux 本地文件系统种类太多，无法穷举；已知的网络文件系统
全部显式列出）。逃生阀：``FA_DB_FS_GUARD_ENABLED=0``（默认 ``1``），仅用于确认安全的
特殊环境（如本地 fuse-overlayfs），启动时会打印 WARNING 留痕。文档见
``docs/deployment/02_console.md`` §4 与 ``docs/deployment/08_operations.md``。

URL 解析（解析错 = 守错盘，因此这里 fail-closed）
-------------------------------------------------
``FA_DATABASE_URL`` 的写法直接决定探测哪个目录，必须与 pysqlite 的真实语义一致：

==================  ==================================================
写成                实际热库位置（本模块解析结果）
==================  ==================================================
``sqlite:////data/x.db``               ``/data/x.db``
``sqlite:///./var/x.db``               ``$CWD/var/x.db``（相对路径按工作目录解析）
``sqlite:///file:/data/x.db?uri=true`` ``/data/x.db``（SQLite ``file:`` URI 形式）
``sqlite:///file:///data/x.db``        ``/data/x.db``（空 authority）
``sqlite:///file:rel/x.db?uri=true``   ``$CWD/rel/x.db``
``sqlite+pysqlite:////data/x.db``      ``/data/x.db``
==================  ==================================================

内存库显式豁免（无磁盘文件，探测无意义）：``sqlite://``、``sqlite:///:memory:``、
``file::memory:?cache=shared&uri=true``、``mode=memory``。

**其余一律拒绝**（空 URL、语法非法、非 SQLite 方言、``file:`` URI 解析不出路径）：
放行等于让"配错"绕过守卫，而守卫的价值恰恰是拦住配错。之前只认 ``sqlite:///`` 前缀，
``file:`` URI 形式会被判成"内存/非 sqlite"而**探测 CWD**（容器内 ``/app``，本地
overlay）→ 放行 → 迁移与写入全落网络盘，即本次事故场景（复审 MAJOR-02）。
"""

from __future__ import annotations

import argparse
import ctypes
import logging
import os
import sys
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

from shared.protocols.urls import redact_url

logger = logging.getLogger("flashagent.console.db.fsguard")

#: 已确认不可用于 Console 热库的**拒绝清单**（``statfs.f_type``）。
#: 魔数权威来源：内核头文件 ``linux/magic.h`` 与各 ``fs/<type>/`` 实现；
#: Lustre ``0x0BD00BD0`` / GPFS ``0x47504653`` / ZFS ``0x2FC12FC1`` 未被该头文件导出，
#: 取值来自文件系统上游文档（复审 I-02：无法用本机头文件核对，保留但按此来源标注）。
NETWORK_FILESYSTEM_TYPES: dict[int, str] = {
    0x6969: "NFS",
    0xFF534D42: "SMB/CIFS (cifs magic)",
    0xFE534D42: "SMB2/SMB3",
    0x517B: "SMB (smb1)",
    0x65735546: "FUSE",  # sshfs / rclone / s3fs / fuse-overlayfs 等共用此魔数
    0x00C36400: "Ceph",
    0x0BD00BD0: "Lustre",
    0x5346414F: "AFS",
    0x01021997: "9P",
    0x73757245: "CODA",
    0x47504653: "GPFS",
    0x564C: "NCP (NetWare)",  # magic.h 有定义，风险极低，仍显式列出（复审 I-02）
}

#: 集群文件系统：多节点共享块设备，多写入者语义风险与网络盘同类 → 归入拒绝清单（复审 I-03）。
CLUSTER_FILESYSTEM_TYPES: dict[int, str] = {
    0x7461636F: "OCFS2 (集群文件系统)",
}
NETWORK_FILESYSTEM_TYPES.update(CLUSTER_FILESYSTEM_TYPES)

#: 常见本地文件系统魔数（仅用于日志可读性，判定以「是否在拒绝清单里」为准）。
LOCAL_FILESYSTEM_TYPES: dict[int, str] = {
    0xEF53: "ext2/ext3/ext4",
    0x58465342: "XFS",
    0x9123683E: "Btrfs",
    0x01021994: "tmpfs",
    0x794C7630: "overlayfs",  # 只按「写落 upper」成立：lowerdir 在 NFS 但 upper 本地时放行正确
    0x2FC12FC1: "ZFS",
    0x858458F6: "ramfs",
}

_TRUE_VALUES = {"1", "true", "yes", "on"}
_FALSE_VALUES = {"0", "false", "no", "off"}

#: 内存库（无磁盘文件）的判定原因，CLI 输出与文档共用。
MEMORY_SKIP_REASON = "in-memory-sqlite"

#: 文档位置（错误信息里要指出来，避免运维去翻代码）。
DOC_HINT = "docs/deployment/02_console.md §4（SQLite 持久卷）/ docs/deployment/08_operations.md §2.5"


class StorageFilesystemError(RuntimeError):
    """热库落在不可接受的存储上：拒绝启动（fail-closed）。"""


def parse_guard_switch(raw: str) -> bool | None:
    """解析守卫开关字符串；无法识别返回 ``None``（由调用方决定默认值）。"""
    value = (raw or "").strip().lower()
    if value in _TRUE_VALUES:
        return True
    if value in _FALSE_VALUES:
        return False
    return None


def guard_enabled(explicit: bool | None = None) -> bool:
    """守卫开关；``explicit`` 优先，否则读 ``FA_DB_FS_GUARD_ENABLED``（默认开）。"""
    if explicit is not None:
        return bool(explicit)
    raw = os.environ.get("FA_DB_FS_GUARD_ENABLED")
    if raw is None:
        return True
    parsed = parse_guard_switch(raw)
    if parsed is None:
        return True  # 无法识别的值按「开启」处理（fail-closed）
    return parsed


_SQLITE_PREFIX = "sqlite"
_FILE_URI_SCHEME = "file"
#: SQLite ``file:`` URI 的 authority 只允许空或 localhost（与 sqlite3 一致）。
_FILE_URI_ALLOWED_HOSTS = {"", "localhost"}


def is_sqlite_url(database_url: str) -> bool:
    """``FA_DATABASE_URL`` 是否走 SQLite 方言 —— fsguard 只对 SQLite 热库有意义。

    v1.1（W3-ep M-2）：PG 是唯一发布目标，其连通性/版本/扩展/TLS/迁移 head 预检由
    ``console.db.dialect.postgres.profile.verify_startup`` fail-closed 承担（uvicorn
    lifespan 启动期执行）。容器入口 ``deploy/entrypoint-console.sh`` 与
    ``scripts/migrate_and_bootstrap.py`` 都按本口径（scheme 以 ``sqlite`` 开头）分流：
    把 PG DSN 传进只认 SQLite 的存储守卫只会 fail-closed 拒启动（旧行为：入口 exit 1 /
    迁移 exit 2，PG 部署下 Console 容器起不来）。

    实现上**不做 URL 解析**：入口是 POSIX sh，只能做前缀判定；这里与 shell 保持同口径，
    避免「脚本放行、Python 拒绝」这种两套规则。
    """
    return (database_url or "").strip().lower().startswith(_SQLITE_PREFIX)


def _query_value(value: object) -> str:
    """把 URL query 值规整成小写字符串（重复键取最后一个）。"""
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        value = value[-1] if value else ""
    return str(value).strip().lower()


def _absolute_path(raw: str) -> Path:
    """相对路径按**当前工作目录**解析（pysqlite 的真实语义就是相对 CWD）。"""
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    return path


def _path_from_file_uri(value: str, query: dict[str, str]) -> Path | None:
    """解析 SQLite ``file:`` URI 形式；内存库返回 ``None``，解析不出就 fail-closed。"""
    if _query_value(query.get("mode")) == "memory":
        return None
    try:
        parts = urlsplit(value)
    except ValueError as exc:  # 非法 URI（如括号不配对）
        raise StorageFilesystemError(
            f"无法解析 FA_DATABASE_URL 的 file: URI（{exc}），不能判定热库位置，拒绝启动（fail-closed）。"
            f"文档：{DOC_HINT}。"
        ) from exc
    if parts.scheme.lower() != _FILE_URI_SCHEME:
        raise StorageFilesystemError(
            f"FA_DATABASE_URL 的 URI 形式不认识（scheme={parts.scheme!r}），拒绝启动（fail-closed）。"
            f"文档：{DOC_HINT}。"
        )
    if parts.netloc.lower() not in _FILE_URI_ALLOWED_HOSTS:
        raise StorageFilesystemError(
            f"file: URI 的 authority 只支持空或 localhost（收到 {parts.netloc!r}），"
            f"无法判定热库位置，拒绝启动（fail-closed）。文档：{DOC_HINT}。"
        )
    inner_query = {str(k).lower(): _query_value(v) for k, v in parse_qsl(parts.query)}
    if inner_query.get("mode") == "memory":
        return None
    raw_path = unquote(parts.path or "")
    if not raw_path or raw_path == ":memory:":
        return None  # file::memory: → 内存库
    return _absolute_path(raw_path)


def database_path(database_url: str) -> Path | None:
    """把 SQLAlchemy SQLite URL 解析成热库磁盘路径（绝对）；内存库返回 ``None``。

    支持的形式见模块 docstring 的表格（绝对路径 / 相对路径 / ``file:`` URI /
    ``sqlite+pysqlite`` 显式驱动）。**解析不了就 fail-closed**：空 URL、语法非法、
    非 SQLite 方言、``file:`` URI 取不出路径一律抛 :class:`StorageFilesystemError`，
    绝不退化成"内存库 SKIP 放行"——那正是复审 MAJOR-02 的绕过路径。
    """
    raw = (database_url or "").strip()
    if not raw:
        raise StorageFilesystemError(
            "FA_DATABASE_URL 为空，无法判定 Console 热库位置，拒绝启动（fail-closed）。"
            "常见原因：在宿主机上展开容器内变量（如 docker exec … \"$FA_DATABASE_URL\" 被宿主机展开为空串）。"
            f"请传入容器内的真实 URL（sh -c 里展开，或直接写死路径）。文档：{DOC_HINT}。"
        )
    try:
        url = make_url(raw)
    except ArgumentError as exc:
        raise StorageFilesystemError(
            "FA_DATABASE_URL 不是合法的数据库 URL（语法非法），无法判定热库位置，"
            f"拒绝启动（fail-closed）。文档：{DOC_HINT}。"
        ) from exc

    drivername = url.drivername.lower()
    if not drivername.startswith(_SQLITE_PREFIX):
        raise StorageFilesystemError(
            f"Console 热库仅支持 SQLite（当前方言 {url.drivername!r}），存储守卫无法校验，"
            f"拒绝启动（fail-closed）。文档：{DOC_HINT}。"
        )

    query = {str(key).lower(): _query_value(value) for key, value in url.query.items()}
    database = (url.database or "").strip()
    if not database or database == ":memory:":
        return None  # sqlite:// 与 sqlite:///:memory: → 内存库（显式豁免）
    if database.startswith(f"{_FILE_URI_SCHEME}:"):
        return _path_from_file_uri(database, query)
    if query.get("mode") == "memory":
        return None
    return _absolute_path(database)


def probe_path(path: str | Path) -> Path:
    """库里文件可能尚未创建：改用最近的已存在祖先目录做检测。"""
    candidate = Path(path)
    if candidate.exists():
        return candidate
    parent = candidate.parent
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    return parent


_LIBC: ctypes.CDLL | None = None
_STATFS_BUF_BYTES = 256  # >= sizeof(struct statfs)（x86_64 为 120/152 字节）


def _libc() -> ctypes.CDLL:
    global _LIBC
    if _LIBC is None:
        _LIBC = ctypes.CDLL(None, use_errno=True)
    return _LIBC


def platform_supported() -> bool:
    """本守卫的 ``statfs`` 布局解析只对 Linux 成立。

    macOS/BSD 的 ``struct statfs`` 首字段是 ``f_bsize``/``f_version``，且有同名
    ``statfs`` 符号 —— 读首字段会得到垃圾值、归入 unknown 后**静默放行**（复审 MINOR-03）。
    因此非 Linux 一律 fail-closed。
    """
    return sys.platform.startswith("linux")


def _ctypes_statfs_f_type(path: str | Path) -> int:
    """调用 libc ``statfs(2)``，只读首字段 ``f_type``。"""
    libc = _libc()
    fn = getattr(libc, "statfs", None) or getattr(libc, "statfs64", None)
    if fn is None:  # pragma: no cover - 非 Linux/glibc 平台
        raise OSError("当前平台 libc 未提供 statfs(2)，无法校验存储类型")
    fn.argtypes = [ctypes.c_char_p, ctypes.c_void_p]
    fn.restype = ctypes.c_int
    buffer = ctypes.create_string_buffer(_STATFS_BUF_BYTES)
    if fn(os.fsencode(str(path)), ctypes.byref(buffer)) != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), str(path))
    # 必须按**无符号**读：32 位平台（如 python:3.13-slim 的 linux/arm/v7）上
    # CIFS 0xFF534D42 / SMB2 0xFE534D42 的最高位为 1，按 c_long 读会变成负数 →
    # 漏出网络盘清单（复审 MINOR-02）。c_ulong 在 32 位为 4 字节、64 位为 8 字节，
    # 与 ``f_type``（__fsword_t = long）同宽且无符号。
    return int(ctypes.c_ulong.from_buffer(buffer).value)


def statfs_f_type(path: str | Path) -> int:
    """返回路径所在文件系统的 ``statfs`` ``f_type`` 魔数（测试直接替换此函数）。"""
    if not platform_supported():
        raise OSError(
            f"当前平台 {sys.platform!r} 的 struct statfs 布局与 Linux 不同，"
            "无法判定存储类型（本守卫仅支持 Linux 容器）"
        )
    builtin = getattr(os, "statfs", None)
    if builtin is not None:  # 将来的 Python 若提供标准库实现，优先使用
        return int(builtin(str(path)).f_type)
    return _ctypes_statfs_f_type(path)


def filesystem_type(path: str | Path) -> int:
    """返回路径所在文件系统的 ``statfs`` 魔数。"""
    return statfs_f_type(path)


def filesystem_label(f_type: int) -> str:
    """魔数 → 可读名称（未知类型给出十六进制，便于排障）。"""
    if f_type in NETWORK_FILESYSTEM_TYPES:
        return NETWORK_FILESYSTEM_TYPES[f_type]
    if f_type in LOCAL_FILESYSTEM_TYPES:
        return LOCAL_FILESYSTEM_TYPES[f_type]
    return f"unknown(0x{f_type:08x})"


def is_network_filesystem(f_type: int) -> bool:
    return f_type in NETWORK_FILESYSTEM_TYPES


def assert_local_filesystem(
    path: str | Path, *, enabled: bool | None = None
) -> dict[str, Any]:
    """校验 ``path`` 所在文件系统可用于热库。

    网络文件系统（或 FUSE 这类无法验证的）抛 :class:`StorageFilesystemError`；
    通过时返回检测结果字典。``enabled=False`` 或环境变量关闭守卫时跳过检测。
    """
    if not guard_enabled(enabled):
        logger.warning(
            "存储类型守卫已关闭（FA_DB_FS_GUARD_ENABLED=0）：跳过网络文件系统检测，"
            "热库 URL/路径=%s；Console 热库必须位于本地盘（%s）",
            # B-2（W3-ep）：``path`` 可能是调用方传入的**原始 DSN**（带口令的 PG URL），
            # 也可能只是普通文件路径。``_describe_url`` 走 redact_url：URL 抹掉 userinfo
            # 与查询串，非 URL 文本原样返回，两种入参都安全。
            _describe_url(str(path)),
            DOC_HINT,
        )
        return {"checked": False, "reason": "guard-disabled", "path": str(path)}

    target = probe_path(path)
    try:
        f_type = filesystem_type(target)
    except OSError as exc:  # statfs 不可用/路径不可达：无法验证 → 拒绝启动
        raise StorageFilesystemError(
            f"无法检测 Console 数据库所在文件系统（path={target}，error={exc}）。"
            f"热库必须位于本地盘；请确认路径存在且可访问（{DOC_HINT}）。"
        ) from exc

    label = filesystem_label(f_type)
    if is_network_filesystem(f_type):
        raise StorageFilesystemError(
            f"Console 热库位于网络文件系统 {label}（path={target}，f_type=0x{f_type:08x}），拒绝启动。\n"
            "硬约束：Console 的 SQLite 热库（含 -wal/-shm）必须位于本地持久盘。\n"
            "原因：网络盘写延迟（实测 NFS 约 2.8s，本地盘约 0.3s）会击穿写闸预算，"
            "导致 write gate timeout → control plane tick 失败 → Console 不健康、L1~L4 全部超时。\n"
            f"处理：把 FA_DATABASE_URL 指向本地卷（docker 本地卷 / 宿主机本地目录）后重启。文档：{DOC_HINT}。\n"
            "（备份目标可以是网络盘 —— 在线备份 API 的产物是普通文件；但热库不行。）\n"
            "仅排障逃生阀：FA_DB_FS_GUARD_ENABLED=0（启动会留下 WARNING，非本地盘上仍不建议）。"
        )
    return {
        "checked": True,
        "path": str(target),
        "f_type": f_type,
        "filesystem": label,
        "network": False,
    }


def assert_database_storage_local(
    database_url: str, *, enabled: bool | None = None
) -> dict[str, Any]:
    """按 ``FA_DATABASE_URL`` 校验热库所在文件系统；内存库跳过（显式豁免）。

    - 逃生阀 ``FA_DB_FS_GUARD_ENABLED=0`` 优先：即使 URL 无法解析也放行（留 WARNING）。
    - 内存库（``sqlite://``、``:memory:``、``mode=memory``）→ ``checked=False``，
      ``reason=in-memory-sqlite``：没有磁盘文件可探测，属于**显式豁免**，不是"解析失败"。
    - 其余解析失败一律 fail-closed（见 :func:`database_path`）。
    """
    if not guard_enabled(enabled):
        return assert_local_filesystem(database_url or "", enabled=False)
    path = database_path(database_url)
    if path is None:
        return {"checked": False, "reason": MEMORY_SKIP_REASON, "path": database_url}
    return assert_local_filesystem(path, enabled=True)


def _describe_url(database_url: str) -> str:
    """给 CLI 输出用的 URL 摘要：空值显式标出（MAJOR-01 的判读要点）。

    B-1 同源（W3-6 R1）：``deploy/entrypoint-console.sh`` 会把 ``FA_DATABASE_URL``
    原样传进来，PG 部署下 DSN 带明文口令 → CLI 输出必须走 ``redact_url``
    （抹掉 userinfo 与查询串，保留 scheme/host/port/path 便于排障）。
    """
    raw = (database_url or "").strip()
    return redact_url(raw) if raw else "<空>"


def main(argv: list[str] | None = None) -> int:
    """入口脚本用：``python -m console.db.fsguard --database-url ...``。

    退出码：``0`` = 通过（OK）或内存库豁免（SKIP）；``1`` = 拒绝/无法判定（fail-closed）。
    **SKIP 不是通过**：生产环境的 ``FA_DATABASE_URL`` 必须是文件库，出现 SKIP 说明
    传入的是内存库或空值（空值现在直接是 ERROR），必须排查。
    """
    parser = argparse.ArgumentParser(description="Console 热库存储类型检测（fail-closed）")
    parser.add_argument("--database-url", required=True)
    parser.add_argument("--allow-network", action="store_true", help="仅排障：跳过检测")
    args = parser.parse_args(argv)
    print(f"[fsguard] 校验 URL={_describe_url(args.database_url)}", flush=True)
    try:
        info = assert_database_storage_local(
            args.database_url, enabled=False if args.allow_network else None
        )
    except StorageFilesystemError as exc:
        print(f"[fsguard] ERROR {exc}", file=sys.stderr, flush=True)
        return 1
    if info.get("checked"):
        print(
            f"[fsguard] OK 热库路径={info['path']} 文件系统={info['filesystem']} "
            f"(f_type=0x{int(info['f_type']):08x})",
            flush=True,
        )
    else:
        reason = info.get("reason")
        hint = "（内存库豁免：无磁盘文件；生产环境必须是文件库）" if reason == MEMORY_SKIP_REASON else ""
        # B-2（W3-ep）：guard-disabled 时 ``info['path']`` 是调用方传入的原始 DSN
        # （entrypoint 会把 FA_DATABASE_URL 原样传进来），必须走脱敏口径再输出。
        print(f"[fsguard] SKIP {_describe_url(str(info.get('path') or ''))!r} ({reason}){hint}", flush=True)
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI 入口
    sys.exit(main())
