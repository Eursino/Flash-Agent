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
"""

from __future__ import annotations

import argparse
import ctypes
import logging
import os
import sys
from pathlib import Path
from typing import Any

logger = logging.getLogger("flashagent.console.db.fsguard")

#: 已确认不可用于 Console 热库的网络文件系统魔数（``statfs.f_type``）。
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
}

#: 常见本地文件系统魔数（仅用于日志可读性，判定以「是否在网络清单里」为准）。
LOCAL_FILESYSTEM_TYPES: dict[int, str] = {
    0xEF53: "ext2/ext3/ext4",
    0x58465342: "XFS",
    0x9123683E: "Btrfs",
    0x01021994: "tmpfs",
    0x794C7630: "overlayfs",
    0x2FC12FC1: "ZFS",
    0x858458F6: "ramfs",
    0x7461636F: "OCFS2",
}

_TRUE_VALUES = {"1", "true", "yes", "on"}
_FALSE_VALUES = {"0", "false", "no", "off"}

#: 文档位置（错误信息里要指出来，避免运维去翻代码）。
DOC_HINT = "docs/deployment/02_console.md §4（SQLite 持久卷）/ docs/deployment/08_operations.md §2.5"


class StorageFilesystemError(RuntimeError):
    """热库落在不可接受的存储上：拒绝启动（fail-closed）。"""


def guard_enabled(explicit: bool | None = None) -> bool:
    """守卫开关；``explicit`` 优先，否则读 ``FA_DB_FS_GUARD_ENABLED``（默认开）。"""
    if explicit is not None:
        return bool(explicit)
    raw = os.environ.get("FA_DB_FS_GUARD_ENABLED")
    if raw is None:
        return True
    value = raw.strip().lower()
    if value in _FALSE_VALUES:
        return False
    if value in _TRUE_VALUES:
        return True
    return True  # 无法识别的值按「开启」处理（fail-closed）


def database_path(database_url: str) -> Path | None:
    """从 SQLite URL 取磁盘路径；内存库返回 ``None``。"""
    prefix = "sqlite:///"
    if not database_url.startswith(prefix):
        return None
    raw = database_url[len(prefix):]
    if not raw or raw == ":memory:" or "mode=memory" in raw:
        return None
    return Path(raw)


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
    return int(ctypes.c_long.from_buffer(buffer).value)


def statfs_f_type(path: str | Path) -> int:
    """返回路径所在文件系统的 ``statfs`` ``f_type`` 魔数（测试直接替换此函数）。"""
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
            "热库路径=%s；Console 热库必须位于本地盘（%s）",
            path,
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
    """按 ``FA_DATABASE_URL`` 校验热库所在文件系统；内存库跳过。"""
    path = database_path(database_url)
    if path is None:
        return {"checked": False, "reason": "in-memory-or-non-sqlite", "path": database_url}
    return assert_local_filesystem(path, enabled=enabled)


def main(argv: list[str] | None = None) -> int:
    """入口脚本用：``python -m console.db.fsguard --database-url ...``。"""
    parser = argparse.ArgumentParser(description="Console 热库存储类型检测（fail-closed）")
    parser.add_argument("--database-url", required=True)
    parser.add_argument("--allow-network", action="store_true", help="仅排障：跳过检测")
    args = parser.parse_args(argv)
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
        print(f"[fsguard] SKIP {info.get('path')} ({info.get('reason')})", flush=True)
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI 入口
    sys.exit(main())
