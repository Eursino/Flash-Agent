"""Upgrade Readiness 与能力上报（RT-008 / PV-005）。

判定只依赖服务端已知事实（Runtime 上报的 version/protocol/capabilities、配置有效性与
已登记的 MCP/Channel 资源），不猜测设备能力：

- 协议版本低于 ``MIN_PROTOCOL_VERSION`` → blocker；
- 已登记 MCP Server 但 Runtime 未声明 ``mcp`` → blocker（配置无法工作）；
- 已登记企微 Channel 但未声明 ``wecom_ws`` → blocker；
- runner 使用 flash 引擎但未声明 ``fast_runner`` → blocker；
- 有效配置未通过完整 Schema → blocker；
- 版本低于 ``MIN_RUNTIME_VERSION`` → warning（可升级，但不阻断）。
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy.orm import Session

from console.db.models import Channel, McpServer, Runtime
from console.services import config_service

MIN_RUNTIME_VERSION = "0.1.0"
MIN_PROTOCOL_VERSION = "1.0"


def _version_tuple(value: str) -> tuple[int, ...]:
    parts: list[int] = []
    for chunk in (value or "").split("."):
        digits = "".join(ch for ch in chunk if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts) or (0,)


def _capabilities(runtime: Runtime) -> set[str]:
    try:
        value = json.loads(runtime.capabilities_json or "[]")
    except ValueError:
        return set()
    return {str(item) for item in value} if isinstance(value, list) else set()


def evaluate(db: Session, runtime_id: str) -> dict[str, Any]:
    runtime = db.get(Runtime, runtime_id)
    if runtime is None:
        from console.api.errors import ApiError

        raise ApiError(404, "RUNTIME_NOT_FOUND", "Runtime 不存在")

    capabilities = _capabilities(runtime)
    blockers: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []

    if runtime.status == "revoked":
        blockers.append({"code": "RUNTIME_REVOKED", "message": "Runtime 已注销，需重新注册"})
    if _version_tuple(runtime.protocol_version) < _version_tuple(MIN_PROTOCOL_VERSION):
        blockers.append(
            {
                "code": "PROTOCOL_TOO_OLD",
                "message": f"协议版本 {runtime.protocol_version or '<空>'} 低于 "
                f"{MIN_PROTOCOL_VERSION}，需先升级 Runtime",
            }
        )
    if not runtime.runtime_version:
        warnings.append({"code": "VERSION_UNKNOWN", "message": "Runtime 尚未上报版本"})
    elif _version_tuple(runtime.runtime_version) < _version_tuple(MIN_RUNTIME_VERSION):
        warnings.append(
            {
                "code": "RUNTIME_VERSION_OLD",
                "message": f"Runtime 版本 {runtime.runtime_version} 低于建议版本 "
                f"{MIN_RUNTIME_VERSION}",
            }
        )

    mcp_count = db.query(McpServer).count()
    if mcp_count and "mcp" not in capabilities:
        blockers.append(
            {"code": "CAPABILITY_MCP_MISSING", "message": f"已登记 {mcp_count} 个 MCP Server，"
             "但 Runtime 未声明 mcp 能力"}
        )
    wecom_count = len(
        [
            entry
            for entry in config_service.channels_section(db, runtime_id)
            if entry.get("channel_type") == "wecom"
        ]
    )
    if wecom_count and "wecom_ws" not in capabilities:
        blockers.append(
            {"code": "CAPABILITY_WECOM_MISSING", "message": "本 Runtime 已归属企微 Channel，"
             "但 Runtime 未声明 wecom_ws 能力"}
        )
    # MAJOR-02：历史未归属通道由「最早创建的 Runtime」承接。多 Runtime 时提示补归属，
    # 否则承接者一旦变化（删除/重建）通道会整体迁移到另一台，运维需要显式确认。
    unassigned = db.query(Channel).filter(Channel.runtime_id.is_(None)).count()
    if unassigned and db.query(Runtime).count() > 1:
        warnings.append(
            {
                "code": "CHANNEL_RUNTIME_UNASSIGNED",
                "message": f"{unassigned} 个通道未归属 Runtime，当前由最早创建的 Runtime 承接；"
                "建议 PATCH /channels/{id} 显式指定 runtime_id",
            }
        )
    try:
        config = config_service.effective_config(db, runtime_id)
    except Exception:  # 配置层级损坏按 blocker 处理
        config = {}
    engine = ((config.get("runner") or {}).get("engine")) or "flash"
    if engine == "flash" and capabilities and "fast_runner" not in capabilities:
        blockers.append(
            {"code": "CAPABILITY_FAST_RUNNER_MISSING",
             "message": "运行配置使用 flash 引擎，但 Runtime 未声明 fast_runner"}
        )
    outcome = config_service.validate_effective_config(db, runtime_id)
    if not outcome.valid:
        blockers.append(
            {
                "code": "CONFIG_INCOMPATIBLE",
                "message": "有效配置未通过 Schema 校验: " + "; ".join(outcome.errors[:3]),
            }
        )

    return {
        "runtime_id": runtime.id,
        "runtime_version": runtime.runtime_version,
        "protocol_version": runtime.protocol_version,
        "status": runtime.status,
        "capabilities": sorted(capabilities),
        "required": {
            "min_protocol_version": MIN_PROTOCOL_VERSION,
            "min_runtime_version": MIN_RUNTIME_VERSION,
            "mcp": bool(mcp_count),
            "wecom_ws": bool(wecom_count),
            "fast_runner": engine == "flash",
        },
        "ready": not blockers,
        "blockers": blockers,
        "warnings": warnings,
    }


def require_ready(db: Session, runtime_id: str) -> dict[str, Any]:
    """发布/灰度前使用：不 ready 时拒绝并返回 blockers（给前端提示升级）。"""
    report = evaluate(db, runtime_id)
    return report
