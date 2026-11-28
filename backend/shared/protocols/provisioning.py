"""v1.2 F1（W2-7）：``NODE_OPERATION`` 的 provisioning 线协议形式化。

设计输入：``docs/design/v1.2/01_node_provisioning.md`` §4.2（请求/payload）/
§5.4（错误码）/§7（旧 Node 兼容）。

为什么需要本模块
----------------
W2-2..W2-6 把 Node 侧能力、provisioner、Console 服务层、deprovision 分别落地，
但「provision / deprovision 段长什么样」在四处各写一遍：``node/provisioner.py``、
``node/container_spec.py``、``node/supervisor.py``、``console/services/*_service.py``。
本模块把它们收敛成**唯一一份** wire schema：

- 键白名单（顶层 + 嵌套段）、必填键、类型/字符集约束；
- Node 能力名单（``container_provision``）与能力解析；
- provisioning 错误码（设计 §5.4 全表 + 各卡实际新增的码）；
- **旧 Node 降级**：`classify_rejection()` 把旧 Node 的 NACK（``UNSUPPORTED_TYPE`` /
  「动作不在白名单」``COMMAND_REJECTED``）统一映射成 ``NODE_PROVISION_UNSUPPORTED``，
  `manual_fallback()` 给出人工回退出口（设计 §4.7 / §7）。

不升协议版本
------------
provision/deprovision 复用既有 ``NODE_OPERATION`` 信封（设计 §4.2 决策）：旧 Node 收到
未知 ``operation_type`` 会以既有错误码明确拒绝，Console 据此降级到人工命令；新增的只是
``operation_type`` 取值与 payload 段，属于向后兼容的增量。

边界
----
本模块只做**线协议形状**校验（未知键/类型/必填/取值域）。与策略相关的校验仍在各自
归属地：镜像仓库前缀/网络/卷前缀/特权字段由 Node ``container_spec`` 判（fail-closed），
Node 存在/在线/容量/二次确认由 Console 服务层判。两处都不允许「猜」未知键。
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Mapping, Sequence

from shared.protocols.images import ImageRejected, validate_image

# --- 能力协商（设计 §4.2）---------------------------------------------------
CAPABILITY_CONTAINER_PROVISION = "container_provision"
#: 旧 Node / 旧 Console 已在上报的基础能力（追加能力不改变其语义）。
NODE_BASE_CAPABILITIES: tuple[str, ...] = ("docker_api", "supervisor", "labels")
#: 新 Node 上报的完整能力清单（注册 / HELLO / 心跳三处同源）。
NODE_CAPABILITIES: tuple[str, ...] = NODE_BASE_CAPABILITIES + (CAPABILITY_CONTAINER_PROVISION,)
#: 单个设备最多接受的能力条目数（与 Console 落库上限一致）。
MAX_CAPABILITIES = 32

#: 走 ``NODE_OPERATION`` 的容器生命周期操作类型（设计 §5）。
CONTAINER_OPERATION_TYPES: tuple[str, ...] = ("provision", "deprovision")

# --- provision 段（设计 §4.2 请求示例逐字段）-------------------------------
PROVISION_KEYS = frozenset(
    {
        "container_name",
        "image",
        "network",
        "labels",
        "env",
        "volumes",
        "restart_policy",
        "health",
        "init",
        "limits",
    }
)
#: 缺一即不可执行（health/init/limits 允许缺省，由 Node 侧取默认值）。
REQUIRED_PROVISION_KEYS = frozenset(
    {"container_name", "image", "network", "labels", "env", "volumes", "restart_policy"}
)
ENV_KEYS = frozenset(
    {
        "FA_RUNTIME_ID",
        "FA_RUNTIME_NAME",
        "FA_CONSOLE_URL",
        "FA_ENROLLMENT_TOKEN",
        "FA_RUNTIME_STATE_DIR",
        "FA_RUNTIME_WORKSPACE",
        "FA_PROVIDER_BASE_URL",
        "FA_PROVIDER_MODEL",
        "FA_RUNTIME_INTERNAL_TOKEN",
    }
)
#: Console 可下发的归属 Label；Node 自行追加 ``provisioned_by``（设计 §6.1）。
LABEL_KEYS = frozenset(
    {
        "com.flashagent.managed",
        "com.flashagent.node_id",
        "com.flashagent.runtime_id",
    }
)
VOLUME_KEYS = frozenset({"name", "target"})
HEALTH_KEYS = frozenset({"url", "timeout_seconds"})
INIT_KEYS = frozenset({"chown"})
LIMIT_KEYS = frozenset({"memory_bytes", "nano_cpus"})
ALLOWED_RESTART_POLICIES = frozenset({"unless-stopped"})
MAX_VOLUMES = 8
MAX_ENV_VALUE_BYTES = 4096
MAX_HEALTH_TIMEOUT_SECONDS = 600

# --- deprovision 段（设计 §4.2 / §6.3）--------------------------------------
DEPROVISION_KEYS = frozenset({"container_name", "remove_volumes", "volume_names"})

# --- 错误码（设计 §5.4；★ 为本卡/前序卡实际新增）----------------------------
CODE_NODE_PROVISION_UNSUPPORTED = "NODE_PROVISION_UNSUPPORTED"
CODE_PROVISION_PARAMS_INVALID = "PROVISION_PARAMS_INVALID"
CODE_DEPROVISION_PARAMS_INVALID = "DEPROVISION_PARAMS_INVALID"
CODE_PROVISION_NETWORK_NOT_ALLOWED = "PROVISION_NETWORK_NOT_ALLOWED"
#: 设计 §5.4 的完整错误面（前端按码分支；★ = W2-2..W2-6 实际新增）。
PROVISION_ERROR_CODES = frozenset(
    {
        "NODE_NOT_FOUND",
        "NODE_NOT_ONLINE",
        CODE_NODE_PROVISION_UNSUPPORTED,
        "PROVISION_CAPACITY_EXCEEDED",
        "PROVISION_IMAGE_REJECTED",
        "PROVISION_IMAGE_PULL_FAILED",
        "PROVISION_CREATE_FAILED",
        "PROVISION_START_FAILED",
        "PROVISION_HEALTH_TIMEOUT",
        "PROVISION_LABEL_CONFLICT",
        "PROVISION_IMAGE_CONFLICT",
        CODE_PROVISION_NETWORK_NOT_ALLOWED,
        "PROVISION_VOLUME_INIT_FAILED",
        CODE_PROVISION_PARAMS_INVALID,
        "PROVISION_UNKNOWN",
        "RUNTIME_NOT_MANAGED",
        "DEPROVISION_NOT_FOUND",
        # ★ 前序卡实际新增（W2-2..W2-6，见各卡证据包 §8）
        "PROVISION_IMAGE_NOT_PRESENT",
        "PROVISION_IN_PROGRESS",
        "PROVISION_CAPACITY_CHECK_FAILED",
        CODE_DEPROVISION_PARAMS_INVALID,
        "DEPROVISION_VOLUME_NOT_OWNED",
        "RUNTIME_REGISTRY_FAILED",
    }
)

#: 人工回退出口（设计 §4.7 / §7）：旧 Node / 无 Node 时照旧签发部署命令。
MANUAL_FALLBACK_ENDPOINT = "/api/v1/runtimes/{runtime_id}/enrollment"

#: Node 回执的「外壳」码：节点把具体码写进 message 前缀时，error_code 只剩这些壳。
#: v1.2 W4-FIX（P3-3）：``operation.error_code`` 不许被壳码冲掉节点原始码。
CODE_COMMAND_REJECTED = "COMMAND_REJECTED"
SHELL_ERROR_CODES = frozenset({CODE_COMMAND_REJECTED, "INVALID_PAYLOAD", "UNSUPPORTED_TYPE"})

#: ``COMMAND_REJECTED: PROVISION_IMAGE_REJECTED: ...`` / ``PROVISION_IMAGE_REJECTED: ...``
_CODE_PREFIX = re.compile(
    r"^\s*(?:COMMAND_REJECTED\s*[:：]\s*)?([A-Z][A-Z0-9_]{2,63})\s*[:：]"
)
_CODE_ANYWHERE = re.compile(r"[A-Z][A-Z0-9_]{2,63}")

_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_OWNER_PATTERN = re.compile(r"^\d{1,10}:\d{1,10}$")
#: 旧 Node 拒绝「未知动作」时的措辞（pre-W2 ``_precheck``；再老的实现可能走信封锁型）。
#: 刻意收窄：镜像/网络/归属类消息里也常出现「不在白名单/不支持」，不能一律当成降级。
_OLD_NODE_MARKERS = (
    "动作不在白名单",
    "unsupported_type",
    "unsupported operation",
    "unsupported action",
    "不支持该操作",
    "不支持的操作",
)


class ProvisionProtocolError(ValueError):
    """provision/deprovision 段不满足线协议约束。``code`` 可直接写给客户端。"""

    def __init__(self, code: str, message: str, *, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details: dict[str, Any] = dict(details or {})


# ---------------------------------------------------------------------------
# 能力协商
# ---------------------------------------------------------------------------
def normalize_capabilities(raw: Any) -> list[str]:
    """把「能力」字段收敛成 ``list[str]``（容忍 ``None`` / 非列表 / 非字符串项）。

    Console 与 Node 共用：Node 上报、Console 落库/判断、旧 Node 无字段都走这一处，
    避免「一处截断 64、一处不截断」造成的判断漂移。
    """
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Iterable):
        return []
    result: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        value = item.strip()[:64]
        if value and value not in result:
            result.append(value)
        if len(result) >= MAX_CAPABILITIES:
            break
    return result


def supports_capability(raw: Any, capability: str = CAPABILITY_CONTAINER_PROVISION) -> bool:
    return capability in normalize_capabilities(raw)


# ---------------------------------------------------------------------------
# 形状校验
# ---------------------------------------------------------------------------
def _dict(name: str, value: Any, code: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ProvisionProtocolError(code, f"{name} 必须是对象")
    return dict(value)


def _unknown(name: str, value: Mapping[str, Any], allowed: frozenset[str], code: str) -> None:
    unknown = sorted(str(key) for key in set(value) - allowed)
    if unknown:
        raise ProvisionProtocolError(
            code,
            f"{name} 含未授权键 {unknown}（只允许 {sorted(allowed)}）",
            details={"unknown": unknown, "allowed": sorted(allowed)},
        )


def _non_empty_str(name: str, value: Any, code: str, *, limit: int = 300) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ProvisionProtocolError(code, f"{name} 必须是非空字符串")
    if len(value) > limit:
        raise ProvisionProtocolError(code, f"{name} 过长（>{limit}）")
    return value


def _validate_labels(raw: Any, code: str) -> None:
    labels = _dict("provision.labels", raw, code)
    _unknown("provision.labels", labels, LABEL_KEYS, code)
    for key, value in labels.items():
        if not isinstance(value, str) or not value:
            raise ProvisionProtocolError(code, f"provision.labels[{key}] 必须是非空字符串")


def _validate_env(raw: Any, code: str) -> None:
    env = _dict("provision.env", raw, code)
    _unknown("provision.env", env, ENV_KEYS, code)
    for key, value in env.items():
        if not isinstance(value, str):
            raise ProvisionProtocolError(code, f"provision.env[{key}] 必须是字符串")
        if _CONTROL_CHARS.search(value):
            raise ProvisionProtocolError(code, f"provision.env[{key}] 含控制字符")
        if len(value.encode("utf-8")) > MAX_ENV_VALUE_BYTES:
            raise ProvisionProtocolError(
                code, f"provision.env[{key}] 超过 {MAX_ENV_VALUE_BYTES} 字节"
            )


def _validate_volumes(raw: Any, code: str) -> None:
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
        raise ProvisionProtocolError(code, "provision.volumes 必须是数组")
    if len(raw) > MAX_VOLUMES:
        raise ProvisionProtocolError(code, f"provision.volumes 最多 {MAX_VOLUMES} 项")
    seen: set[str] = set()
    for index, item in enumerate(raw):
        volume = _dict(f"provision.volumes[{index}]", item, code)
        _unknown(f"provision.volumes[{index}]", volume, VOLUME_KEYS, code)
        name = _non_empty_str(f"provision.volumes[{index}].name", volume.get("name"), code, limit=128)
        _non_empty_str(f"provision.volumes[{index}].target", volume.get("target"), code, limit=200)
        if name in seen:
            raise ProvisionProtocolError(code, f"provision.volumes 重复卷名 {name}")
        seen.add(name)


def _validate_health(raw: Any, code: str) -> None:
    health = _dict("provision.health", raw, code)
    _unknown("provision.health", health, HEALTH_KEYS, code)
    timeout = health.get("timeout_seconds")
    if timeout is not None:
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise ProvisionProtocolError(code, "provision.health.timeout_seconds 必须是数字")
        if not 0 < float(timeout) <= MAX_HEALTH_TIMEOUT_SECONDS:
            raise ProvisionProtocolError(
                code,
                f"provision.health.timeout_seconds 必须在 (0, {MAX_HEALTH_TIMEOUT_SECONDS}] 内",
            )
    url = health.get("url")
    if url is not None:
        _non_empty_str("provision.health.url", url, code, limit=500)


def _validate_init(raw: Any, code: str) -> None:
    init = _dict("provision.init", raw, code)
    _unknown("provision.init", init, INIT_KEYS, code)
    chown = init.get("chown")
    if chown is not None and (not isinstance(chown, str) or not _OWNER_PATTERN.match(chown)):
        raise ProvisionProtocolError(code, "provision.init.chown 必须是 uid:gid")


def _validate_limits(raw: Any, code: str) -> None:
    limits = _dict("provision.limits", raw, code)
    _unknown("provision.limits", limits, LIMIT_KEYS, code)
    for key, value in limits.items():
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ProvisionProtocolError(code, f"provision.limits[{key}] 必须是非负整数")


def validate_provision_section(raw: Any) -> dict[str, Any]:
    """校验 Console → Node 的 ``provision`` 段；返回原对象（不复制、不改写）。"""
    code = CODE_PROVISION_PARAMS_INVALID
    section = _dict("provision", raw, code)
    _unknown("provision", section, PROVISION_KEYS, code)
    missing = sorted(REQUIRED_PROVISION_KEYS - set(section))
    if missing:
        raise ProvisionProtocolError(
            code, f"provision 缺少必填键 {missing}", details={"missing": missing}
        )
    _non_empty_str("provision.container_name", section.get("container_name"), code, limit=128)
    image = _non_empty_str("provision.image", section.get("image"), code, limit=300)
    try:
        validate_image(image)
    except (ImageRejected, ValueError) as exc:
        raise ProvisionProtocolError("PROVISION_IMAGE_REJECTED", f"镜像引用被拒绝: {exc}") from exc
    _non_empty_str("provision.network", section.get("network"), code, limit=128)
    _validate_labels(section.get("labels"), code)
    _validate_env(section.get("env"), code)
    _validate_volumes(section.get("volumes"), code)
    policy = section.get("restart_policy")
    if policy not in ALLOWED_RESTART_POLICIES:
        raise ProvisionProtocolError(
            code, f"provision.restart_policy 非法: {policy!r}（只允许 {sorted(ALLOWED_RESTART_POLICIES)}）"
        )
    if "health" in section:
        _validate_health(section["health"], code)
    if "init" in section:
        _validate_init(section["init"], code)
    if "limits" in section:
        _validate_limits(section["limits"], code)
    return section


def validate_deprovision_section(raw: Any) -> dict[str, Any]:
    """校验 Console → Node 的 ``deprovision`` 段；返回原对象。

    口径（W2-6 / D8）：``remove_volumes`` 缺省 False；给了 ``volume_names`` 却不说删卷
    属于语义歧义 → 拒绝（不做隐含推导）。**段整体缺省**等价于空对象（默认保留卷），
    与 W2-4 起「按 runtime_id 寻址、不传段即只删容器」的既有行为一致。
    """
    code = CODE_DEPROVISION_PARAMS_INVALID
    section = {} if raw is None else _dict("deprovision", raw, code)
    _unknown("deprovision", section, DEPROVISION_KEYS, code)
    name = section.get("container_name")
    if name is not None:
        _non_empty_str("deprovision.container_name", name, code, limit=128)
    remove = section.get("remove_volumes", False)
    if not isinstance(remove, bool):
        raise ProvisionProtocolError(code, "deprovision.remove_volumes 必须是布尔值")
    names = section.get("volume_names")
    if names is not None:
        if isinstance(names, (str, bytes)) or not isinstance(names, Sequence):
            raise ProvisionProtocolError(code, "deprovision.volume_names 必须是数组")
        for item in names:
            _non_empty_str("deprovision.volume_names[]", item, code, limit=128)
        if names and not remove:
            raise ProvisionProtocolError(
                code, "deprovision 给了 volume_names 但 remove_volumes=false（语义歧义）"
            )
    return section


def validate_section(operation_type: str, raw: Any) -> dict[str, Any]:
    """按 ``operation_type`` 分派校验；非容器操作 → 原样返回。"""
    if operation_type == "provision":
        return validate_provision_section(raw)
    if operation_type == "deprovision":
        return validate_deprovision_section(raw)
    return dict(raw) if isinstance(raw, Mapping) else {}


# ---------------------------------------------------------------------------
# 旧 Node 降级（设计 §7）
# ---------------------------------------------------------------------------
def classify_rejection(
    *, operation_type: str, error_code: Any = None, message: Any = None
) -> str | None:
    """识别「旧 Node 不认识 provision/deprovision」的 NACK，返回降级后的错误码。

    旧 Node 的两种实际表现：

    1. ``UNSUPPORTED_TYPE``：极老实现把未知操作按「不支持的指令型别」拒绝；
    2. ``COMMAND_REJECTED`` + 「动作不在白名单: provision」：pre-W2 的 ``_precheck``
       对它自己 ``ALLOWED_ACTIONS`` 之外的 action 的第一道拒绝（设计 §4.2 依据）。

    只对容器生命周期操作生效；其它错误（镜像非法、参数非法、归属不符）**不**降级，
    否则真正的可修复错误会被伪装成「Node 太旧」。返回 ``None`` 表示不做降级。
    """
    if operation_type not in CONTAINER_OPERATION_TYPES:
        return None
    code = str(error_code or "").strip().upper()
    text = str(message or "")
    if code == CODE_NODE_PROVISION_UNSUPPORTED:
        return CODE_NODE_PROVISION_UNSUPPORTED
    if code == "UNSUPPORTED_TYPE":
        return CODE_NODE_PROVISION_UNSUPPORTED
    if code in {"COMMAND_REJECTED", "INVALID_PAYLOAD"}:
        lowered = text.lower()
        if any(marker in lowered for marker in _OLD_NODE_MARKERS):
            return CODE_NODE_PROVISION_UNSUPPORTED
        return None
    if not code and text.upper().startswith("COMMAND_REJECTED"):
        # 进度路径（OPERATION_PROGRESS）没有独立 error_code，只有
        # ``message="COMMAND_REJECTED: 动作不在白名单: provision"`` 这种前缀。
        lowered = text.lower()
        if any(marker in lowered for marker in _OLD_NODE_MARKERS):
            return CODE_NODE_PROVISION_UNSUPPORTED
    return None


def node_error_code(*, error_code: Any = None, message: Any = None) -> str:
    """从 Node 的拒绝/失败回执里取出**节点侧原始错误码**（v1.2 W4-FIX P3-3）。

    根因：Node 的 ACK/进度回执常用壳码 ``COMMAND_REJECTED`` 包住真正的业务码
    （``message="PROVISION_IMAGE_REJECTED: 未配置 ..."``），Console 若把壳码直接写进
    ``operation.error_code``，前端失败块只会显示 ``COMMAND_REJECTED``，运维看不到
    「到底哪一步不合规」。这里按如下顺序收敛：

    1. ``error_code`` 本身就是具体码（不在 :data:`SHELL_ERROR_CODES`）→ 原样保留；
    2. ``message`` 前缀（允许再套一层 ``COMMAND_REJECTED:``）是已知 provisioning 码 → 用它；
    3. ``message`` 任意位置出现已知 provisioning 码 → 用它（兼容「失败：xxx: 码」）；
    4. 都不匹配 → 返回原 ``error_code``（壳码/空），绝不凭空造码。
    """
    code = str(error_code or "").strip().upper()
    if code and code not in SHELL_ERROR_CODES:
        return code
    text = str(message or "")
    match = _CODE_PREFIX.match(text)
    if match and match.group(1) in PROVISION_ERROR_CODES:
        return match.group(1)
    for token in _CODE_ANYWHERE.findall(text):
        if token in PROVISION_ERROR_CODES:
            return token
    return code


def manual_fallback(
    *,
    operation_type: str,
    runtime_id: str | None = None,
    volume_names: Iterable[str] | None = None,
    error_code: str | None = None,
    detail: str = "",
    remove_volumes: bool = False,
) -> dict[str, Any]:
    """人工回退出口（设计 §4.7 / §7）：失败/被拒后运维该执行什么。

    返回结构化字段（可直接塞进 Operation ``result_json`` / 前端失败页），不依赖 Console
    业务模块，因此 Node/测试也能复用。``command`` 只在 ``runtime_id`` 可知时生成：

    - **deprovision**：真实人工清理命令（``runtime_teardown_command`` 同源；默认保留卷）；
    - **provision**：``command=""`` —— 部署命令需要一次性注册令牌，必须由
      ``POST /runtimes/{id}/enrollment`` 现签，不能预先内联（前端据此渲染 message +
      endpoint 引导，不渲染空命令框）。

    v1.2 W4-FIX（P2-1）：不再只服务「旧 Node 不认识 provision」这一种降级 ——
    **所有** provision/deprovision 失败终态都调它，``code`` 保留节点原始码
    （见 :func:`node_error_code`），``message`` 说清自助恢复路径。
    """
    from shared.protocols import enrollment as enrollment_protocol

    endpoint = MANUAL_FALLBACK_ENDPOINT
    if runtime_id:
        endpoint = endpoint.format(runtime_id=runtime_id)
    code = str(error_code or "").strip() or CODE_NODE_PROVISION_UNSUPPORTED
    old_node = code == CODE_NODE_PROVISION_UNSUPPORTED
    reason = str(detail or "").strip()[:300]
    if operation_type == "deprovision":
        volumes = list(volume_names or ())
        command = (
            enrollment_protocol.runtime_teardown_command(
                runtime_id=runtime_id,
                remove_volumes=remove_volumes,
                volume_names=volumes,
            )
            if runtime_id
            else ""
        )
        if old_node:
            message = (
                "Node 未声明 container_provision 能力（旧 Node），无法自动 deprovision："
                "请在目标主机执行人工清理命令（默认保留数据卷）"
            )
        else:
            prefix = f"自动 deprovision 失败（{reason}）" if reason else f"自动 deprovision 失败（{code}）"
            message = (
                f"{prefix}：请在目标主机执行人工清理命令（默认保留数据卷；"
                "删卷需显式 remove_volumes=true 并二次确认）"
            )
    else:
        command = ""
        if old_node:
            message = (
                "Node 未声明 container_provision 能力（旧 Node），无法自动 provisioning："
                "请改用人工部署命令（POST "
                f"{endpoint} 获取 docker run 命令），Runtime 注册流不受影响"
            )
        else:
            prefix = f"自动 provisioning 失败（{reason}）" if reason else f"自动 provisioning 失败（{code}）"
            message = (
                f"{prefix}：可在 Console 重试 provisioning，或改用人工部署命令（POST "
                f"{endpoint} 获取 docker run 命令），Runtime 注册流不受影响"
            )
    return {
        "code": code,
        "operation_type": operation_type,
        "endpoint": endpoint,
        "message": message,
        "command": command,
    }


def failure_message(
    *,
    operation_type: str,
    error_code: str,
    detail: str = "",
    runtime_id: str | None = None,
    volume_names: Iterable[str] | None = None,
    remove_volumes: bool = False,
) -> str:
    """失败终态的单行文案：``原始码 + 节点原文 + 人工出口``（写入 ``error_message``）。

    与 :func:`rejection_message` 的区别：那个只服务旧 Node 降级（码恒为
    ``NODE_PROVISION_UNSUPPORTED``），本函数服务**任意** provisioning 失败（P2-1）。
    """
    fallback = manual_fallback(
        operation_type=operation_type,
        runtime_id=runtime_id,
        volume_names=volume_names,
        error_code=error_code,
        detail=detail,
        remove_volumes=remove_volumes,
    )
    detail = str(detail or "").strip()
    if detail and str(error_code) in detail:
        head = detail
    elif detail:
        head = f"{error_code}: {detail}"
    else:
        head = str(error_code)
    return "；".join(part for part in (head, str(fallback["message"])) if part)[:1000]


def rejection_message(
    *, operation_type: str, error_code: str, detail: str = "", runtime_id: str | None = None
) -> str:
    """把 NACK 收敛成「错误码 + 原始信息 + 人工出口」的单行文案（Operation.error_message）。"""
    fallback = manual_fallback(operation_type=operation_type, runtime_id=runtime_id)
    parts = [f"{error_code}: {detail}".strip(": ")] if detail else [error_code]
    parts.append(str(fallback["message"]))
    text = "；".join(part for part in parts if part)
    return text[:1000]


__all__ = [
    "ALLOWED_RESTART_POLICIES",
    "CAPABILITY_CONTAINER_PROVISION",
    "CODE_COMMAND_REJECTED",
    "CODE_DEPROVISION_PARAMS_INVALID",
    "CODE_NODE_PROVISION_UNSUPPORTED",
    "CODE_PROVISION_NETWORK_NOT_ALLOWED",
    "CODE_PROVISION_PARAMS_INVALID",
    "CONTAINER_OPERATION_TYPES",
    "DEPROVISION_KEYS",
    "ENV_KEYS",
    "HEALTH_KEYS",
    "INIT_KEYS",
    "LABEL_KEYS",
    "LIMIT_KEYS",
    "MANUAL_FALLBACK_ENDPOINT",
    "MAX_CAPABILITIES",
    "NODE_BASE_CAPABILITIES",
    "NODE_CAPABILITIES",
    "PROVISION_ERROR_CODES",
    "PROVISION_KEYS",
    "ProvisionProtocolError",
    "REQUIRED_PROVISION_KEYS",
    "SHELL_ERROR_CODES",
    "VOLUME_KEYS",
    "classify_rejection",
    "failure_message",
    "manual_fallback",
    "node_error_code",
    "normalize_capabilities",
    "rejection_message",
    "supports_capability",
    "validate_deprovision_section",
    "validate_provision_section",
    "validate_section",
]
