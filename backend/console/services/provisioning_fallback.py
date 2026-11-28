"""v1.2 W4-FIX（A 类）：provision/deprovision **失败终态**的人工出口。

设计口径（``docs/design/v1.2/01_node_provisioning.md`` §4.7 / §5.1 / §7）：
失败即可自助恢复 —— 任何一个 provision/deprovision 失败终态都必须让前端失败页
拿到结构化人工出口（``result_json.manual_fallback``），而不是只有「旧 Node 不认识
操作」这一种降级才有。

本模块是 Console 侧的唯一组装点，被三条失败路径共用：

- ``console/control/plane.py``：Node ACK 拒绝（``_apply_ack``）、控制面拒绝下发脏段；
- ``console/control/handlers.py``：Node ``OPERATION_PROGRESS`` 的失败终态；
- 其它新增失败路径（应直接复用 ``node_failure()``，不许各写一套）。

错误码口径（P3-3）：``error_code`` 保留**节点原始码**（``PROVISION_IMAGE_REJECTED``
等），壳码 ``COMMAND_REJECTED`` 只在节点消息里没有更具体码时才保留；
原始消息原样写进 ``error_message``（截断 1000 字符）。
"""

from __future__ import annotations

from typing import Any

from console.db.models import Operation
from shared.protocols import provisioning as provisioning_protocol


def operation_section(operation: Operation, key: str) -> dict[str, Any]:
    """取 Operation ``request_json`` 里的一个段（仅用于生成人工命令，不做校验）。"""
    from console.services import operation_service

    try:
        params = operation_service.request_params(operation)
    except Exception:  # pragma: no cover - 脏 request_json 不该阻断失败落库
        return {}
    section = params.get(key) if isinstance(params, dict) else None
    return dict(section) if isinstance(section, dict) else {}


def fallback_for(
    operation: Operation, error_code: str, message: str
) -> tuple[str, dict[str, Any]]:
    """返回 ``(error_message 文案, manual_fallback)``（不判定错误码）。"""
    operation_type = operation.operation_type or "provision"
    section = operation_section(operation, "deprovision") if operation_type == "deprovision" else {}
    volume_names = section.get("volume_names") or ()
    remove_volumes = bool(section.get("remove_volumes"))
    fallback = provisioning_protocol.manual_fallback(
        operation_type=operation_type,
        runtime_id=operation.runtime_id,
        volume_names=volume_names,
        error_code=error_code,
        detail=message,
        remove_volumes=remove_volumes,
    )
    text = provisioning_protocol.failure_message(
        operation_type=operation_type,
        error_code=error_code,
        detail=message,
        runtime_id=operation.runtime_id,
        volume_names=volume_names,
        remove_volumes=remove_volumes,
    )
    return text, fallback


def node_failure(
    operation: Operation, error_code: Any, message: Any
) -> tuple[str, str, dict[str, Any]]:
    """收敛 Node 失败回执：``(节点原始码, error_message, manual_fallback)``。

    对非 provision/deprovision 操作不做加工（调用方自行判断）——
    本函数只负责「容器生命周期操作」的错误码回收 + 人工出口。
    """
    detail = str(message or "")
    code = provisioning_protocol.node_error_code(error_code=error_code, message=detail)
    code = code or str(error_code or "") or provisioning_protocol.CODE_COMMAND_REJECTED
    text, fallback = fallback_for(operation, code, detail)
    return code, text, fallback


__all__ = ["fallback_for", "node_failure", "operation_section"]
