"""RT-001 启动期 Schema 校验（G-01）。

审计缺口：Runtime 启动时只把 ``config.json`` 里的缓存配置读出来就用，缺关键字段
（``provider.base_url`` / ``runner`` 段 / ``schema_version`` / 非法数值）时**照常启动并
执行**，静默回落到环境变量或内置默认值；坏配置导致的错误要么没有日志、要么执行时
才 500。需求要求：启动读缓存配置 + Runtime ID 做 Schema 校验，**缺关键字段拒绝执行
并记录**。

本模块是这一校验的唯一实现，被 ``RuntimeStateStore.validate_startup`` 调用。

## 关键字段清单（RK = required key）

| 字段 | 规则 | 缺失/非法时的后果 |
|---|---|---|
| ``runtime_id``（设备身份，来自 ``FA_RUNTIME_ID`` / 控制面配置） | 非空，``^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$``，与已声明的 ID 一致 | 拒绝启动 |
| ``schema_version`` | 必须存在且等于契约版本（``"1.0"``） | 拒绝启动 |
| ``runner`` | 必须是对象 | 拒绝启动 |
| ``runner.mode`` | ``direct`` / ``fast_tool`` / ``complex`` | 拒绝启动 |
| ``runner.max_model_calls`` | 整数 1..64 | 拒绝启动 |
| ``runner.max_tool_rounds`` | 整数 0..16 | 拒绝启动 |
| ``provider.base_url`` | 非空字符串（URI） | 拒绝启动（不再静默回落 env） |
| ``provider.model`` | 非空字符串 | 拒绝启动 |

除关键字段外，整份配置还会用契约 Schema（``shared.protocols.config_schema.
RUNTIME_CONFIG_SCHEMA``）校验一遍，其他字段的类型/枚举/上限错误同样视为非法 ——
避免「关键字段齐了、其他段写坏」仍然启动。

## 启动决策

1. ``applied`` 合法 → 正常启动（``status = valid``）。
2. ``applied`` 非法但 ``last_good`` 合法 → **回退 last_good 继续服务**（RT-006/AT-011：
   Console 推来坏版本不能把在线 Runtime 打死），并把 applied 标记为 unhealthy 让
   ``effective_config`` 走 last_good；``status = fallback_last_good``。
3. ``applied``/``last_good`` 都没有（首次引导）→ 按环境变量解析 Provider；能解析出
   端点即允许启动（``status = env_bootstrap``），否则拒绝。
4. 其余（有缓存配置但非法且无可用回退、或 Runtime ID 非法）→ **拒绝启动**：
   ``status = invalid``，错误逐条记录，进程不进入服务状态。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from shared.protocols.config_schema import (
    EXECUTION_MODES,
    RUNTIME_CONFIG_SCHEMA,
    config_errors as _config_errors,
    critical_config_errors,
    schema_errors as _schema_errors,
)

#: 启动校验的错误码（日志/接口/落盘统一用这个码，便于审计检索）。
STARTUP_INVALID_CODE = "STARTUP_SCHEMA_INVALID"
#: applied 非法、已回退 last_good 时使用的告警码。
STARTUP_FALLBACK_CODE = "STARTUP_CONFIG_FALLBACK"
#: Runtime ID 相关错误码。
RUNTIME_ID_INVALID_CODE = "RUNTIME_ID_INVALID"

RUNTIME_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def runtime_id_errors(runtime_id: str | None, *, declared: str | None = None) -> list[str]:
    """校验 Runtime ID 本身，以及与「已声明 ID」的一致性。"""
    errors: list[str] = []
    value = (runtime_id or "").strip()
    if not value:
        errors.append(f"{RUNTIME_ID_INVALID_CODE}: runtime_id 为空（FA_RUNTIME_ID 未设置）")
    elif not RUNTIME_ID_PATTERN.match(value):
        errors.append(
            f"{RUNTIME_ID_INVALID_CODE}: runtime_id={value!r} 不符合 "
            f"{RUNTIME_ID_PATTERN.pattern}"
        )
    declared_value = (declared or "").strip()
    if value and declared_value and value != declared_value:
        errors.append(
            f"{RUNTIME_ID_INVALID_CODE}: runtime_id={value!r} 与控制面声明 "
            f"{declared_value!r} 不一致"
        )
    return errors


def critical_field_errors(body: Any) -> list[str]:
    """关键字段清单（见模块 docstring 的 RK 表）。

    RT-001 / MAJOR-1：实现已抽到 ``shared.protocols.config_schema.critical_config_errors``
    （单一实现）。Console 的下发/热应用复核与 Runtime 启动期必须同源，否则「启动拒绝、
    热更新放行」的绕过会重现。
    """
    return critical_config_errors(body)


def schema_errors(body: Any) -> list[str]:
    """契约 Schema 的其余错误（关键字段之外的类型/枚举/上限）。"""
    return _schema_errors(body)


def config_errors(body: Any) -> list[str]:
    """关键字段 + 契约 Schema 的合并错误清单（去重、保序）。"""
    return _config_errors(body)


@dataclass
class StartupValidation:
    """一次启动校验的结论（可 JSON 落盘、可从 ``/health`` 读出）。"""

    ok: bool
    status: str
    source: str
    runtime_id: str
    checked_at: str
    errors: list[str] = field(default_factory=list)
    applied_errors: list[str] = field(default_factory=list)
    version_id: str | None = None
    #: applied 非法并已回退 last_good 时，记录被判定为非法的 applied 版本。
    fallback_from_version_id: str | None = None
    #: 拒绝启动时的错误码（None = 未拒绝）。
    code: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "status": self.status,
            "source": self.source,
            "runtime_id": self.runtime_id,
            "checked_at": self.checked_at,
            "errors": list(self.errors),
            "applied_errors": list(self.applied_errors),
            "version_id": self.version_id,
            "fallback_from_version_id": self.fallback_from_version_id,
            "code": self.code,
        }


class StartupSchemaError(RuntimeError):
    """启动期 Schema 校验失败：进程必须拒绝进入服务状态（RT-001）。"""

    def __init__(self, validation: StartupValidation) -> None:
        self.validation = validation
        detail = "; ".join(validation.errors[:8]) or "unknown startup validation failure"
        super().__init__(f"{STARTUP_INVALID_CODE}: {detail}")
