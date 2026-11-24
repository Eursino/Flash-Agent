"""三级配置继承与变更分类（CFG-001~007）。

继承顺序（后者覆盖前者，深合并）：

    company default (scope_type=global)
      → group template (scope_type=runtime_group)
        → runtime template (scope_type=runtime)

变更分类决定应用方式（需求 §7.5 的 CONFIG_PREPARED/APPLIED 双阶段）：

- ``hot_reload``        —— 运行内核预算、工具白名单、采样参数等可原地刷新；
- ``component_restart`` —— provider / MCP / 通道客户端需要重建；
- ``container_recreate``—— schema_version 变更或运行镜像/入口变化，必须重建容器。

分类**由服务端计算**，Runtime 回传的分类与服务端不一致时按拒绝处理（不允许设备
自行下调变更等级）。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

CHANGE_HOT_RELOAD = "hot_reload"
CHANGE_COMPONENT_RESTART = "component_restart"
CHANGE_CONTAINER_RECREATE = "container_recreate"

CHANGE_CLASSES = (CHANGE_HOT_RELOAD, CHANGE_COMPONENT_RESTART, CHANGE_CONTAINER_RECREATE)

#: 影响 provider/MCP/channel 客户端构造的字段 → 组件重启
_COMPONENT_RESTART_PREFIXES = ("provider.", "mcp.", "channels.", "channels")
#: 需要重建容器的字段（Schema 大版本、入口、镜像）
_CONTAINER_RECREATE_PATHS = frozenset(
    {"schema_version", "runtime_image", "container.image", "container.entrypoint"}
)

#: 同作用域内「按身份必须最后合并」的层的优先级（见 :class:`ConfigLayer`）。
#: UI-12 的 Runner 策略模板用它：策略层永远在 runtime 作用域里最后合并，不会被同 scope
#: 的第二份模板（例如 ``runtime-config``）按名字字典序覆盖（M-09 审查 MAJOR-2）。
POLICY_LAYER_PRECEDENCE = 10


def canonical_json(body: dict[str, Any]) -> str:
    return json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def body_sha256(body: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class ConfigLayer:
    """一层配置来源（global / runtime_group / runtime）。

    ``precedence`` 是**同作用域内的显式层优先级**（数值越大越靠后合并 = 越优先），
    默认 0 = 历史行为（同级多模板按传入顺序，即模板名/ID）。只有「按身份必须最后合并」
    的层才会设置它（UI-12 的 ``runner-policy`` → :data:`POLICY_LAYER_PRECEDENCE`），
    这样「哪个模板生效」由模板身份决定，而不是靠名字字典序猜（M-09 审查 MAJOR-2）。
    它只影响合并顺序，不进入任何 API 响应（``as_dict`` 不含它）。
    """

    scope_type: str
    scope_id: str
    body: dict[str, Any]
    version_id: str | None = None
    version_no: int | None = None
    name: str = ""
    precedence: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "scope_type": self.scope_type,
            "scope_id": self.scope_id,
            "version_id": self.version_id,
            "version_no": self.version_no,
            "name": self.name,
        }


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """深合并：dict 递归，其余类型整体覆盖；不修改入参。"""
    merged: dict[str, Any] = {}
    for key, value in base.items():
        merged[key] = _copy(value)
    for key, value in override.items():
        if (
            key in merged
            and isinstance(merged[key], dict)
            and isinstance(value, dict)
        ):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = _copy(value)
    return merged


def _copy(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _copy(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_copy(item) for item in value]
    return value


def resolve_effective_config(layers: list[ConfigLayer]) -> dict[str, Any]:
    """按 global → runtime_group → runtime 顺序合并，返回有效配置。

    调用方负责保证层顺序（:func:`ordered_layers` 可用）。
    """
    effective: dict[str, Any] = {}
    for layer in ordered_layers(layers):
        effective = deep_merge(effective, layer.body)
    return effective


def ordered_layers(layers: list[ConfigLayer]) -> list[ConfigLayer]:
    """按「作用域层级 → 作用域 id → 同作用域显式优先级」排序（稳定排序）。

    ``precedence`` 只在**同一作用域 id 内**比较：默认 0 的层保持历史行为（传入顺序，
    即模板名/ID），策略层（:data:`POLICY_LAYER_PRECEDENCE`）永远最后合并。
    """
    order = {"global": 0, "runtime_group": 1, "runtime": 2}
    return sorted(
        layers,
        key=lambda layer: (
            order.get(layer.scope_type, 9),
            layer.scope_id or "",
            layer.precedence,
        ),
    )


def flatten_paths(body: Any, prefix: str = "") -> dict[str, Any]:
    """把嵌套 JSON 摊平成 ``path -> value``（数组整体作为一个值）。"""
    flat: dict[str, Any] = {}
    if isinstance(body, dict):
        for key, value in body.items():
            path = f"{prefix}.{key}" if prefix else key
            flat.update(flatten_paths(value, path))
        if not body and prefix:
            flat[prefix] = {}
        return flat
    flat[prefix or "<root>"] = body
    return flat


def diff_paths(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    left = flatten_paths(before)
    right = flatten_paths(after)
    changed: list[str] = []
    for path in sorted(set(left) | set(right)):
        if left.get(path, _MISSING) != right.get(path, _MISSING):
            changed.append(path)
    return changed


class _Missing:
    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return "<missing>"


_MISSING = _Missing()


@dataclass(frozen=True, slots=True)
class ChangeClassification:
    change_class: str
    changed_paths: list[str]
    reasons: list[str]

    def as_dict(self) -> dict[str, Any]:
        return {
            "change_class": self.change_class,
            "changed_paths": self.changed_paths,
            "reasons": self.reasons,
        }


def classify_config_change(
    previous: dict[str, Any] | None, current: dict[str, Any]
) -> ChangeClassification:
    """计算变更等级；取最严格的一档（container_recreate > component_restart > hot_reload）。"""
    if previous is None:
        return ChangeClassification(
            CHANGE_CONTAINER_RECREATE, sorted(flatten_paths(current)), ["首次下发配置"]
        )
    changed = diff_paths(previous, current)
    if not changed:
        return ChangeClassification(CHANGE_HOT_RELOAD, [], ["配置无变化"])

    reasons: list[str] = []
    level = 0
    for path in changed:
        if path in _CONTAINER_RECREATE_PATHS or path.startswith("container."):
            reasons.append(f"{path}: 需要重建容器")
            level = max(level, 2)
        elif path.startswith(_COMPONENT_RESTART_PREFIXES):
            reasons.append(f"{path}: 需要重启组件")
            level = max(level, 1)
        else:
            reasons.append(f"{path}: 可热加载")

    change_class = (CHANGE_HOT_RELOAD, CHANGE_COMPONENT_RESTART, CHANGE_CONTAINER_RECREATE)[level]
    return ChangeClassification(change_class, changed, reasons)


def requires_restart(change_class: str) -> bool:
    return change_class in (CHANGE_COMPONENT_RESTART, CHANGE_CONTAINER_RECREATE)


def change_rank(change_class: str) -> int:
    try:
        return CHANGE_CLASSES.index(change_class)
    except ValueError:
        return -1
