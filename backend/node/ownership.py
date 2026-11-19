"""C-02：容器归属白名单（Docker Label）与命令白名单校验。

规则：
- Runtime 容器必须带 ``com.flashagent.managed=true``、``com.flashagent.node_id`` 与
  ``com.flashagent.runtime_id`` 三个 Label，且与 Console 下发的操作目标一致；
- Node 只能操作自己名下的 Runtime（local allowlist），未知 runtime_id 一律拒绝；
- 命令只允许 Supervisor 的白名单（restart/start/stop/health/reconcile），
  禁止任意 shell、Compose 文件、镜像名或参数透传。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

LABEL_MANAGED = "com.flashagent.managed"
LABEL_NODE_ID = "com.flashagent.node_id"
LABEL_RUNTIME_ID = "com.flashagent.runtime_id"

REQUIRED_LABELS = (LABEL_MANAGED, LABEL_NODE_ID, LABEL_RUNTIME_ID)


@dataclass(frozen=True, slots=True)
class OwnershipResult:
    ok: bool
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "errors": self.errors}


def expected_labels(node_id: str, runtime_id: str) -> dict[str, str]:
    return {
        LABEL_MANAGED: "true",
        LABEL_NODE_ID: node_id,
        LABEL_RUNTIME_ID: runtime_id,
    }


def container_labels(inspect_payload: dict[str, Any] | None) -> dict[str, str]:
    if not isinstance(inspect_payload, dict):
        return {}
    config = inspect_payload.get("Config") or {}
    labels = config.get("Labels") or inspect_payload.get("Labels") or {}
    return {str(key): str(value) for key, value in labels.items()} if isinstance(labels, dict) else {}


def verify_container_ownership(
    inspect_payload: dict[str, Any] | None, *, node_id: str, runtime_id: str | None = None
) -> OwnershipResult:
    """校验容器归属 Label。

    ``runtime_id=None`` 表示调用方不知道（也不关心）目标 Runtime（例如 Node 的
    HTTP 旁路只管理本机唯一一个容器），此时仍要求 ``managed`` 与 ``node_id`` 正确；
    三个 Label 都必须存在，缺失即拒绝（fail-closed）。
    """
    labels = container_labels(inspect_payload)
    errors: list[str] = []
    for label in REQUIRED_LABELS:
        if label not in labels:
            errors.append(f"缺少归属 Label: {label}")
    if labels.get(LABEL_MANAGED) not in (None, "true"):
        errors.append(f"{LABEL_MANAGED} 不是 true")
    if labels.get(LABEL_NODE_ID) and labels[LABEL_NODE_ID] != node_id:
        errors.append(f"容器属于 Node {labels[LABEL_NODE_ID]}，不是本机 {node_id}")
    if runtime_id and labels.get(LABEL_RUNTIME_ID) and labels[LABEL_RUNTIME_ID] != runtime_id:
        errors.append(f"容器属于 Runtime {labels[LABEL_RUNTIME_ID]}，不是目标 {runtime_id}")
    return OwnershipResult(ok=not errors, errors=errors)


def is_runtime_allowed(runtime_id: str, allowed_runtime_ids: set[str] | frozenset[str] | None) -> bool:
    """``None`` 表示由 Label 归属校验兜底；显式白名单则必须先命中。"""
    return allowed_runtime_ids is None or runtime_id in allowed_runtime_ids


def parse_allowlist(raw: str | None) -> set[str]:
    return {item.strip() for item in (raw or "").split(",") if item.strip()}
