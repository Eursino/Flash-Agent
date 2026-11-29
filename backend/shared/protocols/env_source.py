"""「进程环境变量 + ``.env`` 文件」的统一读取口（t_9bd98757 / MAJOR-2）。

为什么需要它
------------

pydantic-settings 的 ``env_file`` 只把 ``.env`` 读进 ``Settings`` 对象，**不写
``os.environ``**；而 token 上限的读取点在 :mod:`shared.protocols.providers`（Console 与
Runtime 共用，Runtime 侧根本没有 ``Settings``）。于是运维按文档把
``FA_CONFIG_MAX_INPUT_TOKENS`` / ``FA_CONFIG_MAX_OUTPUT_TOKENS`` 写进 ``.env`` 时，上限
纹丝不动 —— 人类批准的「改 ``.env`` 可配置」等于没接线。

本模块提供**每次现取**、两级来源的读取器：

1. ``os.environ``：docker/compose/``docker run -e`` 注入的进程环境，**永远优先**
   （容器语义：显式注入的环境变量绝不被镜像里的文件覆盖）；
2. ``FA_CONFIG_ENV_FILE`` 指向的文件（默认 ``./.env``，与 Console 的
   ``SettingsConfigDict(env_file=".env")`` **同一路径口径**）。按 ``(mtime_ns, size, inode)``
   缓存解析结果，每次读取只多一次 ``stat`` —— 所以改完 ``.env`` 后**下一次请求**就是新值，
   不需要重启进程。

安全 / 健壮性
-------------

- 只做朴素 ``KEY=VALUE`` 解析：**不执行任何东西**、不展开 ``${...}``、不做变量插值、
  不认 ``export`` 之外的语法（``export KEY=VALUE`` 会被剥掉 ``export``）；
- 行首 ``#`` 是注释；**值里的 ``#`` 保留**（与 docker ``--env-file`` 口径一致，
  避免密钥里带 ``#`` 被截断）；
- 成对的首尾引号剥离（``'...'`` / ``"..."``），不处理转义序列；
- 文件不存在 / 不是普通文件 / 读不出来 → 视作**没有该键**（fail-safe：调用方回落默认值，
  绝不因为一个坏文件让服务起不来）；``FA_CONFIG_ENV_FILE`` 写成展开不了的 ``~用户``
  （``expanduser`` 抛 ``RuntimeError``）同样回落默认路径并告警一次，不向上抛
  （审查 R2 MINOR-N1）；
- 键名只接受 ``[A-Za-z_][A-Za-z0-9_]*``（其它行忽略），值不做任何求值。
"""

from __future__ import annotations

import logging
import os
import re
import stat
from pathlib import Path

#: 指定 ``.env`` 路径的 env（空/未设置 → 当前工作目录的 ``.env``）。
ENV_FILE_VAR = "FA_CONFIG_ENV_FILE"
#: 默认相对路径，与 ``console.config.Settings`` 的 ``env_file=".env"`` 一致。
DEFAULT_ENV_FILE = ".env"

_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

logger = logging.getLogger(__name__)

#: 同一个展开不了的 ``FA_CONFIG_ENV_FILE`` 只告警一次（它在每次读取的请求路径上）。
_WARNED_UNEXPANDABLE: set[str] = set()

#: ``.env`` 解析缓存：``路径 → ((mtime_ns, size, inode), {key: value})``。
_CACHE: dict[str, tuple[tuple[int, int, int], dict[str, str]]] = {}


def env_file_path() -> Path | None:
    """当前生效的 ``.env`` 路径（``FA_CONFIG_ENV_FILE`` 优先，默认 ``./.env``）。

    ``~用户`` 写错时 ``Path.expanduser()`` 抛 ``RuntimeError``（用户不存在 / 容器内
    拿不到 ``HOME``）。这里**回落默认路径并告警一次**，与「坏 ``.env`` 绝不让服务起
    不来」同一 fail-safe 口径（审查 R2 MINOR-N1）；进程 env 仍然优先，不受影响。
    """
    raw = (os.environ.get(ENV_FILE_VAR) or "").strip()
    if not raw:
        return Path(DEFAULT_ENV_FILE)
    try:
        return Path(raw).expanduser()
    except RuntimeError:
        if raw not in _WARNED_UNEXPANDABLE:
            _WARNED_UNEXPANDABLE.add(raw)
            logger.warning(
                "%s=%r 无法展开 ~ 用户（用户不存在或进程没有 HOME），回落到默认 %r",
                ENV_FILE_VAR, raw, DEFAULT_ENV_FILE,
            )
        return Path(DEFAULT_ENV_FILE)


def parse_env_text(text: str) -> dict[str, str]:
    """把 ``.env`` 文本解析成 ``{key: value}``（见模块 docstring 的口径）。"""
    values: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[len("export ") :].lstrip()
        key, sep, raw_value = stripped.partition("=")
        if not sep:
            continue
        key = key.strip()
        if not _KEY_RE.match(key):
            continue
        value = raw_value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        values[key] = value
    return values


def _load_env_file(path: Path) -> dict[str, str]:
    try:
        info = path.stat()
    except OSError:
        return {}
    if not stat.S_ISREG(info.st_mode):
        return {}
    signature = (info.st_mtime_ns, info.st_size, getattr(info, "st_ino", 0))
    cached = _CACHE.get(str(path))
    if cached is not None and cached[0] == signature:
        return cached[1]
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    values = parse_env_text(text)
    _CACHE[str(path)] = (signature, values)
    return values


def read_env_value(name: str) -> str | None:
    """读一个键：进程环境变量优先，其次 ``.env``；都没有 → ``None``。"""
    raw = os.environ.get(name)
    if raw is not None:
        return raw
    path = env_file_path()
    if path is None:
        return None
    return _load_env_file(path).get(name)


def env_value_source(name: str) -> str | None:
    """``"env"``（进程环境）/ ``"env_file"``（.env）/ ``None``（未配置）—— 供日志与排障。"""
    if os.environ.get(name) is not None:
        return "env"
    path = env_file_path()
    if path is not None and _load_env_file(path).get(name) is not None:
        return "env_file"
    return None


def reset_env_file_cache() -> None:
    """清空 ``.env`` 解析缓存（测试用；生产不需要）。"""
    _CACHE.clear()
