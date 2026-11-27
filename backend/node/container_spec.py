"""D14 容器规格白名单（Node 侧最终防线，fail-closed）。

背景
----
v1.2 F1 从「强制 pull」改为 **镜像预构建模型**（``docs/requirements_v1.2.md`` D14）：
Node 部署阶段在宿主机本地 build 好 runtime 镜像，provisioning 阶段默认
``image_pull_policy=Never``，只做 ``create + start``。因此本模块把「Node 能建什么」
收窄成一份可审计的白名单：

- 镜像：``validate_image``（禁 latest）+ 仓库前缀白名单 ``FA_NODE_ALLOWED_IMAGE_PREFIXES``
  （**空 = 拒绝所有 provisioning**，强制管理员显式开启）；
- 网络：``FA_NODE_ALLOWED_NETWORKS``（默认 ``flash-agent_default``）；``host``/``none``/
  ``bridge``/``default`` 无论配置如何一律拒绝；
- 卷：只允许 ``FA_NODE_VOLUME_PREFIX`` 前缀的**具名卷**；拒绝 bind mount、``docker.sock``；
- 主机配置：未知键一律拒绝（``privileged``/``cap_add``/``devices``/``pid_mode``/``ipc_mode``/
  ``userns_mode``/``ports``/``binds``/``cmd`` 等全部落到「未知键」）；强制
  ``SecurityOpt=["no-new-privileges"]``、``PortBindings={}``、``Privileged=False``；
- env / Label：键白名单 + 长度/控制字符约束；Label 必须与期望完全一致，
  ``com.flashagent.provisioned_by`` 由 Node 自行附加、Console 不可覆盖。

本模块只做**纯校验与 Docker create body 组装**，不发起任何 HTTP 请求；网络调用在
``node/backends.py``，两个文件一起构成设计 §4.4 的 Node 侧能力。

错误码与设计 §5.4 对齐；``PROVISION_IMAGE_NOT_PRESENT`` 是 D14 新增语义（``Never`` 下
本地镜像缺失，早于 create 就失败，避免把 Docker 的 404 镜像错误当成 create 失败）。
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from shared.protocols.images import ImageRejected, validate_image

# --- 镜像拉取策略（D14）-----------------------------------------------------
PULL_POLICY_NEVER = "Never"
PULL_POLICY_IF_NOT_PRESENT = "IfNotPresent"
PULL_POLICY_ALWAYS = "Always"
PULL_POLICIES = frozenset({PULL_POLICY_NEVER, PULL_POLICY_IF_NOT_PRESENT, PULL_POLICY_ALWAYS})
#: D14：node 本地预构建镜像，默认**不 pull**（创建容器只要求本地存在）。
DEFAULT_PULL_POLICY = PULL_POLICY_NEVER

# --- 环境变量（设计 §4.4 配置）----------------------------------------------
POLICY_IMAGE_PREFIXES_ENV = "FA_NODE_ALLOWED_IMAGE_PREFIXES"
POLICY_NETWORKS_ENV = "FA_NODE_ALLOWED_NETWORKS"
POLICY_VOLUME_PREFIX_ENV = "FA_NODE_VOLUME_PREFIX"
POLICY_PULL_POLICY_ENV = "FA_NODE_IMAGE_PULL_POLICY"

DEFAULT_ALLOWED_NETWORK = "flash-agent_default"
DEFAULT_VOLUME_PREFIX = "fa-rt-"
#: 与 docker 默认网络/危险网络同名的值：即使管理员误配也拒绝（Runtime 必须走内网自定义网络）。
RESERVED_NETWORKS = frozenset({"host", "none", "bridge", "default"})

# --- Label / env 口径 ------------------------------------------------------
LABEL_PROVISIONED_BY = "com.flashagent.provisioned_by"
PROVISIONED_BY_VALUE = "node"
FLASHAGENT_LABEL_PREFIX = "com.flashagent."

#: 设计 §4.2：Console 只能下发这些 env 键（``FA_RUNTIME_INTERNAL_TOKEN`` 由 Node 现场生成）。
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

#: provision 对象允许的键（未知键一律拒绝，见 §4.2 约束）。
CONTAINER_SPEC_KEYS = frozenset(
    {
        "container_name",
        "image",
        "network",
        "labels",
        "env",
        "volumes",
        "restart_policy",
        "limits",
    }
)
VOLUME_SPEC_KEYS = frozenset({"name", "target"})
LIMIT_KEYS = frozenset({"memory_bytes", "nano_cpus"})
#: Runtime 容器只允许 unless-stopped（与人工部署命令一致）。
ALLOWED_RESTART_POLICIES = frozenset({"unless-stopped"})

# --- 错误码（设计 §5.4；新增的在 docstring 里说明）--------------------------
CODE_PARAMS_INVALID = "PROVISION_PARAMS_INVALID"
CODE_IMAGE_REJECTED = "PROVISION_IMAGE_REJECTED"
CODE_IMAGE_NOT_PRESENT = "PROVISION_IMAGE_NOT_PRESENT"
CODE_IMAGE_PULL_FAILED = "PROVISION_IMAGE_PULL_FAILED"
CODE_NETWORK_NOT_ALLOWED = "PROVISION_NETWORK_NOT_ALLOWED"
CODE_CREATE_FAILED = "PROVISION_CREATE_FAILED"
CODE_VOLUME_INIT_FAILED = "PROVISION_VOLUME_INIT_FAILED"
#: 卷 create/remove 失败（设计未单列，W2-3/W2-6 按"卷阶段失败"归并）。
CODE_VOLUME_OP_FAILED = "PROVISION_VOLUME_OP_FAILED"
#: 删容器失败（deprovision 阶段；404 视为幂等成功，不抛）。
CODE_CONTAINER_REMOVE_FAILED = "CONTAINER_REMOVE_FAILED"

#: 容器名必须带该前缀：Node 只允许创建/删除自己命名的 Runtime / init 容器，
#: 防止 CONTAINER_NAME 被用作「删掉 console/node/postgres 容器」的原语。
CONTAINER_NAME_PREFIX = "fa-"

CONTAINER_NAME_PATTERN = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")
VOLUME_NAME_PATTERN = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")
#: 容器内挂载点：绝对路径、无 bind 分隔符、无 ``..`` 段。
TARGET_PATTERN = re.compile(r"^/(?:[A-Za-z0-9._-]+/)*[A-Za-z0-9._-]+$")
OWNER_PATTERN = re.compile(r"^\d{1,10}:\d{1,10}$")

MAX_ENV_VALUE_BYTES = 4096
MAX_LABEL_VALUE_BYTES = 4096
MAX_MEMORY_BYTES = 1 << 40  # 1 TiB
MAX_NANO_CPUS = 1 << 40

DEFAULT_OWNER = "10001:10001"


class ProvisionRejected(ValueError):
    """请求越过白名单（fail-closed）：``code`` 为设计 §5.4 的错误码。"""

    def __init__(self, code: str, message: str, *, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.details: dict[str, Any] = dict(details or {})


class ProvisionFailed(RuntimeError):
    """执行阶段失败（pull/create/chown/remove）：``code`` 供 Operation 失败原因使用。"""

    def __init__(self, code: str, message: str, *, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.details: dict[str, Any] = dict(details or {})


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _byte_len(value: str) -> int:
    return len(value.encode("utf-8", errors="replace"))


def normalize_pull_policy(raw: str | None) -> str:
    """把配置值规范化成 ``Never``/``IfNotPresent``/``Always``（空 = D14 默认 Never）。"""
    value = (raw or "").strip()
    if not value:
        return DEFAULT_PULL_POLICY
    for candidate in PULL_POLICIES:
        if value.lower() == candidate.lower():
            return candidate
    raise ProvisionRejected(
        CODE_PARAMS_INVALID,
        f"image_pull_policy 非法: {value!r}；只允许 {sorted(PULL_POLICIES)}",
    )


def _split_list(raw: str | None) -> tuple[str, ...]:
    return tuple(item.strip() for item in (raw or "").split(",") if item.strip())


@dataclass(frozen=True, slots=True)
class ProvisionPolicy:
    """Node 侧 provisioning 白名单（``from_env`` 是唯一生产构造入口）。

    - ``allowed_image_prefixes`` 为空 = **拒绝所有 provisioning**（设计 §6.1 / D8-3）；
    - ``config_error`` 非空 = 环境变量非法： provisioning 全部 fail-closed，
      但**不阻塞** Node 启动与既有生命周期动作（restart/stop/... 不读本策略）；
    - 删除类操作（remove_container/remove_volume）不受 ``provisioning_enabled`` 约束 ——
      配置写错时仍必须能清理残留。
    """

    allowed_image_prefixes: tuple[str, ...] = ()
    allowed_networks: tuple[str, ...] = (DEFAULT_ALLOWED_NETWORK,)
    volume_prefix: str = DEFAULT_VOLUME_PREFIX
    pull_policy: str = DEFAULT_PULL_POLICY
    config_error: str | None = None

    def __post_init__(self) -> None:
        if self.pull_policy not in PULL_POLICIES:
            raise ProvisionRejected(
                CODE_PARAMS_INVALID,
                f"image_pull_policy 非法: {self.pull_policy!r}；只允许 {sorted(PULL_POLICIES)}",
            )
        if not self.volume_prefix:
            raise ProvisionRejected(CODE_PARAMS_INVALID, "volume_prefix 不能为空")

    @property
    def provisioning_enabled(self) -> bool:
        """镜像前缀白名单为空 = 关闭 provisioning（默认，fail-closed）。"""
        return bool(self.allowed_image_prefixes) and not self.config_error

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "ProvisionPolicy":
        source = os.environ if env is None else env
        prefixes = _split_list(source.get(POLICY_IMAGE_PREFIXES_ENV))
        networks = _split_list(source.get(POLICY_NETWORKS_ENV)) or (DEFAULT_ALLOWED_NETWORK,)
        volume_prefix = (source.get(POLICY_VOLUME_PREFIX_ENV) or "").strip() or DEFAULT_VOLUME_PREFIX
        error: str | None = None
        try:
            pull_policy = normalize_pull_policy(source.get(POLICY_PULL_POLICY_ENV))
        except ProvisionRejected as exc:
            # 不抛：让 Node 仍能启动并提供 /ready 与既有生命周期动作；provisioning fail-closed。
            pull_policy = DEFAULT_PULL_POLICY
            error = str(exc)
        return cls(
            allowed_image_prefixes=prefixes,
            allowed_networks=networks,
            volume_prefix=volume_prefix,
            pull_policy=pull_policy,
            config_error=error,
        )


def ensure_provisioning_enabled(policy: ProvisionPolicy) -> None:
    """把「白名单未配置」与「配置写错」变成显式的 ``PROVISION_IMAGE_REJECTED``。"""
    if policy.config_error:
        raise ProvisionRejected(CODE_IMAGE_REJECTED, f"Node provisioning 配置非法: {policy.config_error}")
    if not policy.allowed_image_prefixes:
        raise ProvisionRejected(
            CODE_IMAGE_REJECTED,
            f"未配置 {POLICY_IMAGE_PREFIXES_ENV}（空 = 拒绝所有 provisioning；"
            "部署时显式填仓库/镜像前缀，例如 flash-agent-runtime 或 192.168.112.55:5000/）",
        )


def _prefix_matches(image: str, prefix: str) -> bool:
    """仓库前缀匹配按**组件边界**：``flash-agent-runtime`` 不匹配 ``flash-agent-runtime-evil``。"""
    candidate = prefix.strip().rstrip("/")
    if not candidate:
        return False
    if image == candidate:
        return True
    return image.startswith(candidate + "/") or image.startswith(candidate + ":") or image.startswith(
        candidate + "@"
    )


def ensure_image_allowed(image: str, policy: ProvisionPolicy) -> str:
    """引用格式（禁 latest）+ 仓库前缀白名单，双重校验后返回规范镜像引用。"""
    try:
        value = validate_image(image)
    except (ImageRejected, ValueError) as exc:
        raise ProvisionRejected(CODE_IMAGE_REJECTED, str(exc)) from exc
    ensure_provisioning_enabled(policy)
    if not any(_prefix_matches(value, prefix) for prefix in policy.allowed_image_prefixes):
        raise ProvisionRejected(
            CODE_IMAGE_REJECTED,
            f"镜像仓库不在白名单: {value}（{POLICY_IMAGE_PREFIXES_ENV}="
            f"{','.join(policy.allowed_image_prefixes)}）",
        )
    return value


def validate_container_name(name: str, *, prefix: str = CONTAINER_NAME_PREFIX) -> str:
    value = (name or "").strip()
    if not CONTAINER_NAME_PATTERN.match(value):
        raise ProvisionRejected(
            CODE_PARAMS_INVALID, f"容器名非法: {value!r}（只允许 [a-zA-Z0-9][a-zA-Z0-9_.-]{{0,127}}）"
        )
    if not value.startswith(prefix):
        raise ProvisionRejected(
            CODE_PARAMS_INVALID,
            f"容器名必须以 {prefix!r} 开头（Node 只操作自身命名的 Runtime/init 容器）: {value}",
        )
    return value


def validate_target(target: str) -> str:
    value = (target or "").strip()
    if not TARGET_PATTERN.match(value) or ".." in value.split("/") or "docker.sock" in value:
        raise ProvisionRejected(
            CODE_PARAMS_INVALID,
            f"挂载点非法: {target!r}（只允许容器内绝对路径，禁止 bind 源与 docker.sock）",
        )
    return value


def validate_volume_name(name: str, policy: ProvisionPolicy) -> str:
    value = (name or "").strip()
    if not VOLUME_NAME_PATTERN.match(value):
        raise ProvisionRejected(
            CODE_PARAMS_INVALID, f"卷名非法: {value!r}（具名卷，禁止绝对路径/bind mount）"
        )
    if not value.startswith(policy.volume_prefix):
        raise ProvisionRejected(
            CODE_PARAMS_INVALID,
            f"卷名必须以 {policy.volume_prefix!r} 开头（{POLICY_VOLUME_PREFIX_ENV}）: {value}",
        )
    return value


def normalize_volumes(raw: Any, policy: ProvisionPolicy) -> tuple[tuple[str, str], ...]:
    """``[{"name":..., "target":...}]`` → ``((name, target), ...)``；拒绝 bind/未知键/重复挂载点。"""
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        raise ProvisionRejected(CODE_PARAMS_INVALID, "volumes 必须是数组")
    result: list[tuple[str, str]] = []
    seen_targets: set[str] = set()
    for item in raw:
        if not isinstance(item, Mapping):
            raise ProvisionRejected(CODE_PARAMS_INVALID, "volumes 元素必须是对象")
        unknown = set(item) - VOLUME_SPEC_KEYS
        if unknown:
            raise ProvisionRejected(
                CODE_PARAMS_INVALID,
                f"volumes 元素含未授权键 {sorted(unknown)}（只允许 {sorted(VOLUME_SPEC_KEYS)}）",
            )
        name = validate_volume_name(str(item.get("name") or ""), policy)
        target = validate_target(str(item.get("target") or ""))
        if target in seen_targets:
            raise ProvisionRejected(CODE_PARAMS_INVALID, f"重复的挂载点: {target}")
        seen_targets.add(target)
        result.append((name, target))
    return tuple(result)


def normalize_env(raw: Any) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ProvisionRejected(CODE_PARAMS_INVALID, "env 必须是对象")
    unknown = sorted(str(key) for key in set(raw) - ENV_KEYS)
    if unknown:
        raise ProvisionRejected(
            CODE_PARAMS_INVALID, f"env 含未授权键 {unknown}（只允许 {sorted(ENV_KEYS)}）"
        )
    result: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise ProvisionRejected(CODE_PARAMS_INVALID, f"env {key!r} 的键/值必须是字符串")
        if _has_control_chars(key) or _has_control_chars(value):
            raise ProvisionRejected(CODE_PARAMS_INVALID, f"env {key} 含控制字符")
        if _byte_len(value) > MAX_ENV_VALUE_BYTES:
            raise ProvisionRejected(CODE_PARAMS_INVALID, f"env {key} 超过 {MAX_ENV_VALUE_BYTES} 字节")
        result[key] = value
    return result


def validate_labels(
    raw: Any, *, required: Mapping[str, str] | None = None
) -> dict[str, str]:
    """Label 必须与期望值**完全一致**；``com.flashagent.provisioned_by`` 是 Node 保留键。"""
    if raw is None:
        raw = {}
    if not isinstance(raw, Mapping):
        raise ProvisionRejected(CODE_PARAMS_INVALID, "labels 必须是对象")
    cleaned: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise ProvisionRejected(CODE_PARAMS_INVALID, "labels 的键/值必须是字符串")
        if not key or len(key) > 200 or _has_control_chars(key) or _has_control_chars(value):
            raise ProvisionRejected(CODE_PARAMS_INVALID, f"label {key!r} 非法（空/控制字符/超长键）")
        if _byte_len(value) > MAX_LABEL_VALUE_BYTES:
            raise ProvisionRejected(CODE_PARAMS_INVALID, f"label {key} 的值超过 {MAX_LABEL_VALUE_BYTES} 字节")
        if key == LABEL_PROVISIONED_BY:
            raise ProvisionRejected(
                CODE_PARAMS_INVALID, f"{LABEL_PROVISIONED_BY} 是 Node 保留标签，不可由 Console 下发"
            )
        cleaned[key] = value

    if required is None:
        unexpected = sorted(key for key in cleaned if key.startswith(FLASHAGENT_LABEL_PREFIX))
        if unexpected:
            raise ProvisionRejected(
                CODE_PARAMS_INVALID,
                f"未提供期望 Label 时禁止下发 {FLASHAGENT_LABEL_PREFIX}* 标签: {unexpected}",
            )
        return cleaned

    expected = {str(key): str(value) for key, value in required.items()}
    missing = sorted(expected.keys() - cleaned.keys())
    extra = sorted(cleaned.keys() - expected.keys())
    mismatched = sorted(key for key in expected.keys() & cleaned.keys() if expected[key] != cleaned[key])
    if missing or extra or mismatched:
        raise ProvisionRejected(
            CODE_PARAMS_INVALID,
            f"labels 与期望不符（missing={missing}, extra={extra}, mismatched={mismatched}）",
            details={"missing": missing, "extra": extra, "mismatched": mismatched},
        )
    return cleaned


def normalize_limits(raw: Any) -> tuple[int, int]:
    if raw is None:
        return 0, 0
    if not isinstance(raw, Mapping):
        raise ProvisionRejected(CODE_PARAMS_INVALID, "limits 必须是对象")
    unknown = sorted(str(key) for key in set(raw) - LIMIT_KEYS)
    if unknown:
        raise ProvisionRejected(
            CODE_PARAMS_INVALID, f"limits 含未授权键 {unknown}（只允许 {sorted(LIMIT_KEYS)}）"
        )

    def _number(key: str, upper: int) -> int:
        value = raw.get(key, 0)
        if isinstance(value, bool) or not isinstance(value, int):
            raise ProvisionRejected(CODE_PARAMS_INVALID, f"limits.{key} 必须是整数")
        if value < 0 or value > upper:
            raise ProvisionRejected(CODE_PARAMS_INVALID, f"limits.{key} 超出范围 0..{upper}")
        return value

    return _number("memory_bytes", MAX_MEMORY_BYTES), _number("nano_cpus", MAX_NANO_CPUS)


def _check_restart_policy(raw: Any) -> str:
    value = "unless-stopped" if raw is None else str(raw)
    if value not in ALLOWED_RESTART_POLICIES:
        raise ProvisionRejected(
            CODE_PARAMS_INVALID,
            f"restart_policy 非法: {value!r}（只允许 {sorted(ALLOWED_RESTART_POLICIES)}）",
        )
    return value


@dataclass(frozen=True, slots=True)
class ContainerSpec:
    """规范化后的 Runtime 容器规格（``as_create_body`` 是唯一 Docker body 出口）。"""

    container_name: str
    image: str
    network: str
    labels: dict[str, str] = field(default_factory=dict)
    env: dict[str, str] = field(default_factory=dict)
    volumes: tuple[tuple[str, str], ...] = ()
    restart_policy: str = "unless-stopped"
    memory_bytes: int = 0
    nano_cpus: int = 0

    def as_create_body(self) -> dict[str, Any]:
        labels = dict(self.labels)
        labels[LABEL_PROVISIONED_BY] = PROVISIONED_BY_VALUE
        return {
            "Image": self.image,
            "Env": [f"{key}={value}" for key, value in self.env.items()],
            "Labels": labels,
            "HostConfig": {
                # 具名卷（``name:target``）；bind mount 在 normalize_volumes 已被拒绝
                "Binds": [f"{name}:{target}" for name, target in self.volumes],
                "NetworkMode": self.network,
                "RestartPolicy": {"Name": self.restart_policy},
                "Memory": self.memory_bytes,
                "NanoCpus": self.nano_cpus,
                # 设计 §6.1：强制 no-new-privileges、不发布端口、不可提权
                "SecurityOpt": ["no-new-privileges"],
                "PortBindings": {},
                "Privileged": False,
            },
        }


def normalize_container_spec(
    spec: Mapping[str, Any],
    policy: ProvisionPolicy,
    *,
    required_labels: Mapping[str, str] | None = None,
) -> ContainerSpec:
    """把 Console 的 ``provision`` 对象收敛成白名单规格；未知键一律拒绝。"""
    if not isinstance(spec, Mapping):
        raise ProvisionRejected(CODE_PARAMS_INVALID, "provision 必须是对象")
    unknown = sorted(str(key) for key in set(spec) - CONTAINER_SPEC_KEYS)
    if unknown:
        raise ProvisionRejected(
            CODE_PARAMS_INVALID,
            f"provision 含未授权键 {unknown}（只允许 {sorted(CONTAINER_SPEC_KEYS)}；"
            "privileged/cap_add/devices/pid_mode/ipc_mode/userns_mode/ports/binds/cmd 等必须走白名单路径）",
        )

    name = validate_container_name(str(spec.get("container_name") or ""))
    image = ensure_image_allowed(str(spec.get("image") or ""), policy)

    network = str(spec.get("network") or "").strip()
    if not network or network in RESERVED_NETWORKS or network not in policy.allowed_networks:
        raise ProvisionRejected(
            CODE_NETWORK_NOT_ALLOWED,
            f"网络不在白名单: {network!r}（{POLICY_NETWORKS_ENV}={','.join(policy.allowed_networks)}；"
            f"{sorted(RESERVED_NETWORKS)} 一律拒绝）",
        )

    labels = validate_labels(spec.get("labels"), required=required_labels)
    env = normalize_env(spec.get("env"))
    volumes = normalize_volumes(spec.get("volumes"), policy)
    restart_policy = _check_restart_policy(spec.get("restart_policy"))
    memory_bytes, nano_cpus = normalize_limits(spec.get("limits"))
    return ContainerSpec(
        container_name=name,
        image=image,
        network=network,
        labels=labels,
        env=env,
        volumes=volumes,
        restart_policy=restart_policy,
        memory_bytes=memory_bytes,
        nano_cpus=nano_cpus,
    )


def build_init_owner_body(
    image: str,
    volumes: Any,
    *,
    policy: ProvisionPolicy,
    owner: str = DEFAULT_OWNER,
) -> tuple[dict[str, Any], tuple[str, ...]]:
    """一次性 root chown 容器（设计 §6.1「用户」行）。

    - 命令**由 Node 生成**：``chown -R <owner> <target>...``，不接受 Console 传命令；
    - ``owner`` 只允许 ``uid:gid``；镜像同样过白名单（init 容器也来自预构建镜像）；
    - ``NetworkMode=none``、``Privileged=False``、``no-new-privileges``、无端口发布。
    """
    value = ensure_image_allowed(image, policy)
    if not OWNER_PATTERN.match((owner or "").strip()):
        raise ProvisionRejected(CODE_PARAMS_INVALID, f"init.owner 非法: {owner!r}（只允许 uid:gid）")
    normalized_volumes = normalize_volumes(volumes, policy)
    targets = tuple(target for _name, target in normalized_volumes)
    if not targets:
        raise ProvisionRejected(CODE_PARAMS_INVALID, "init_owner 至少需要一个卷挂载点")
    body: dict[str, Any] = {
        "Image": value,
        # 唯一允许 root 的场景：一次性 chown 容器（设计 §6.1）
        "User": "0:0",
        "Cmd": ["chown", "-R", owner.strip(), *targets],
        "Labels": {LABEL_PROVISIONED_BY: PROVISIONED_BY_VALUE},
        "HostConfig": {
            "Binds": [f"{name}:{target}" for name, target in normalized_volumes],
            "NetworkMode": "none",
            "AutoRemove": False,
            "SecurityOpt": ["no-new-privileges"],
            "PortBindings": {},
            "Privileged": False,
        },
    }
    return body, targets


def split_image_ref(image: str) -> tuple[str, str | None]:
    """``repo:tag`` → (repo, tag)；digest 引用 → (完整引用, None)。"""
    if "@" in image:
        return image, None
    head, sep, tail = image.rpartition(":")
    if sep and "/" not in tail:
        return head, tail
    return image, None


__all__ = [
    "PULL_POLICY_NEVER",
    "PULL_POLICY_IF_NOT_PRESENT",
    "PULL_POLICY_ALWAYS",
    "PULL_POLICIES",
    "DEFAULT_PULL_POLICY",
    "POLICY_IMAGE_PREFIXES_ENV",
    "POLICY_NETWORKS_ENV",
    "POLICY_VOLUME_PREFIX_ENV",
    "POLICY_PULL_POLICY_ENV",
    "DEFAULT_ALLOWED_NETWORK",
    "DEFAULT_VOLUME_PREFIX",
    "DEFAULT_OWNER",
    "RESERVED_NETWORKS",
    "LABEL_PROVISIONED_BY",
    "PROVISIONED_BY_VALUE",
    "CONTAINER_NAME_PREFIX",
    "ENV_KEYS",
    "CONTAINER_SPEC_KEYS",
    "CODE_PARAMS_INVALID",
    "CODE_IMAGE_REJECTED",
    "CODE_IMAGE_NOT_PRESENT",
    "CODE_IMAGE_PULL_FAILED",
    "CODE_NETWORK_NOT_ALLOWED",
    "CODE_CREATE_FAILED",
    "CODE_VOLUME_INIT_FAILED",
    "CODE_VOLUME_OP_FAILED",
    "CODE_CONTAINER_REMOVE_FAILED",
    "ProvisionRejected",
    "ProvisionFailed",
    "ProvisionPolicy",
    "ContainerSpec",
    "normalize_pull_policy",
    "ensure_provisioning_enabled",
    "ensure_image_allowed",
    "validate_container_name",
    "validate_target",
    "validate_volume_name",
    "normalize_volumes",
    "normalize_env",
    "validate_labels",
    "normalize_limits",
    "normalize_container_spec",
    "build_init_owner_body",
    "split_image_ref",
]
