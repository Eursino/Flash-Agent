"""存储守卫开关的**容错解析**（环境变量 ``FA_DB_FS_GUARD_ENABLED``）。

为什么单独一个模块（v1.1 W3-7）
------------------------------
v1.0 里 ``console/config.py``（**每个进程启动必 import 的运行时配置**）直接
``from console.db.fsguard import parse_guard_switch``。fsguard 是 SQLite 热库专属的
本地盘守卫，v1.1 D1=A 之后它只应由**历史导入/过渡期 SQLite 路径**引用；让运行时
配置模块反向依赖它，会把「SQLite 守卫」钉死在 PG 部署的 import 图上。

这里只放纯解析逻辑（无文件系统探测、无 ctypes、无第三方依赖）：

- ``parse_guard_switch``：识别 ``1/true/yes/on`` 与 ``0/false/no/off``，其余返回
  ``None``（由调用方决定默认值）；
- ``guard_enabled``：``explicit`` 优先，否则读环境变量，**无法识别按「开启」**
  （fail-closed，与 v1.0 语义逐字一致）。

``console/db/fsguard.py`` 保留同名 re-export（CLI 与测试仍可直接引用），行为不变。
"""

from __future__ import annotations

import os

#: 守卫开关环境变量名（CLI 逃生阀同源）。
GUARD_SWITCH_ENV = "FA_DB_FS_GUARD_ENABLED"

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})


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
    raw = os.environ.get(GUARD_SWITCH_ENV)
    if raw is None:
        return True
    parsed = parse_guard_switch(raw)
    if parsed is None:
        return True  # 无法识别的值按「开启」处理（fail-closed）
    return parsed
