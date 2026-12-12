"""C-02：容器归属白名单（Docker Label）与命令白名单校验。

规则：
- Runtime 容器必须带 ``com.flashagent.managed=true``、``com.flashagent.node_id`` 与
  ``com.flashagent.runtime_id`` 三个 Label，且与 Console 下发的操作目标一致；
- Node 只能操作自己名下的 Runtime（local allowlist），未知 runtime_id 一律拒绝；
- 命令只允许 Supervisor 的白名单（restart/start/stop/health/reconcile），
  禁止任意 shell、Compose 文件、镜像名或参数透传。

``ensure_container_owned`` 是「inspect + 归属校验 + 错误面收敛」的唯一入口：HTTP 旁路
（``node/service.py``）与 WSS 路径（``node/control_client.py``）都调它，保证后端 404/不可达
等故障在两条入口上给出同一套业务语义（400 ``COMMAND_REJECTED`` / 503 ``BACKEND_UNAVAILABLE``），
而不是漏成 HTTP 500。
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

import httpx

from node.backends import BackendUnavailable
from node.container_spec import validate_labels
from node.supervisor import CommandRejected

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


def is_runtime_allowed(
    runtime_id: str,
    allowed_runtime_ids: set[str] | frozenset[str] | None,
    *,
    registry_ids: Iterable[str] | None = None,
) -> bool:
    """``None`` 表示由 Label 归属校验兜底；显式白名单则必须先命中。

    v1.2 F1 W2-4：一 Node 多 Runtime 时 ``FA_NODE_ALLOWED_RUNTIMES`` 是**静态**配置，
    而 provision 出来的 runtime_id 由 Console 动态决定。因此白名单扩为「静态名单 ∪ 本 Node
    注册表」：注册表条目只可能来自经过 Console 凭据校验的 provision，且每条都要过归属 Label
    校验，不构成越权面；注册表为空时行为与旧版完全一致。
    """
    if allowed_runtime_ids is None:
        return True
    if runtime_id in allowed_runtime_ids:
        return True
    return registry_ids is not None and runtime_id in registry_ids


def parse_allowlist(raw: str | None) -> set[str]:
    return {item.strip() for item in (raw or "").split(",") if item.strip()}


def validate_provision_labels(
    labels: dict[str, str] | None, *, node_id: str, runtime_id: str
) -> dict[str, str]:
    """创建容器**前**的归属 Label 强制校验（v1.2 F1 W2-2，设计 §4.4）。

    与 ``verify_container_ownership``（创建后 inspect 校验）互补：这里要求
    ``labels`` 与 ``expected_labels(node_id, runtime_id)`` **完全一致**，
    多余/缺失/串号一律拒绝（``ProvisionRejected``，错误码 ``PROVISION_PARAMS_INVALID``）。
    ``com.flashagent.provisioned_by`` 由 Node 自行附加，Console 不可下发。
    """
    return validate_labels(labels, required=expected_labels(node_id, runtime_id))


async def inspect_container_labels(backend: Any, container: str) -> dict[str, str] | None:
    """inspect 目标容器并返回其 Label 映射；容器不存在（404）→ ``None``。

    v1.2 W4-FIX P2-2b：``deprovision`` 的**单容器回落**路径需要在「归属校验失败」之前
    先判断「这个回落容器到底属于谁」。只读、不删除任何东西；后端故障与
    ``ensure_container_owned`` 同口径收敛成 ``BackendUnavailable``（fail-closed）。
    """
    inspect = getattr(backend, "inspect", None)
    if inspect is None:
        raise CommandRejected("容器后端不支持归属 Label 校验")
    try:
        detail = await inspect(container)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            return None
        raise BackendUnavailable(
            f"容器后端 inspect 失败（HTTP {exc.response.status_code}），无法判定归属: {exc}"
        ) from exc
    except httpx.RequestError as exc:
        raise BackendUnavailable(
            f"容器后端不可达（{type(exc).__name__}），无法判定归属: {exc}"
        ) from exc
    except Exception as exc:  # 兜底：未知异常同样不得漏成 500 / 误删容器
        raise BackendUnavailable(
            f"归属探测时容器后端异常（{type(exc).__name__}），拒绝执行: {exc}"
        ) from exc
    return container_labels(detail)


async def ensure_container_owned(
    backend: Any,
    container: str,
    *,
    node_id: str,
    runtime_id: str | None = None,
    unsupported_message: str = "容器后端不支持归属 Label 校验",
    allow_missing: bool = False,
) -> bool:
    """inspect 目标容器并校验归属 Label；**无法校验一律 fail-closed**。

    HTTP 旁路（``node/service.py``）与 WSS 路径（``node/control_client.py``）共用本函数，
    保证两条入口对后端故障给出同一套语义。错误面收敛（此前 ``httpx`` 异常会原样漏到
    FastAPI → HTTP 500，或被 WSS 的兜底分支记成 ``OPERATION_UNCERTAIN``）：

    | 后端结果 | 抛出异常 | HTTP 旁路 | WSS |
    |---|---|---|---|
    | 后端没有 ``inspect`` | ``CommandRejected`` | 400 ``COMMAND_REJECTED`` | 拒绝回执 |
    | ``inspect`` 404（容器不存在 = 名字/后端配错） | ``CommandRejected``｜``allow_missing`` 时返回 ``False`` | 400 | 拒绝回执 |
    | ``inspect`` 其它非 2xx（4xx/5xx） | ``BackendUnavailable`` | 503 ``BACKEND_UNAVAILABLE`` | ``reconcile_required`` |
    | 连接/TLS/超时（``httpx.RequestError``） | ``BackendUnavailable`` | 503 | ``reconcile_required`` |
    | 后端抛其它异常 | ``BackendUnavailable`` | 503 | ``reconcile_required`` |
    | Label 缺失/不符 | ``CommandRejected`` | 400 | 拒绝回执 |

    语义要点：404 是**部署方配错**（``FA_NODE_RUNTIME_CONTAINER`` 与实际容器名不一致），
    属于干净的 4xx 业务拒绝，Console 可据此提示配置问题；只有「后端本身不可用/状态未知」
    才用 503 或 ``reconcile_required``，避免污染告警与重试策略。

    ``allow_missing=True``（v1.2 F1 W2-4，``deprovision`` 专用）：容器不存在不再是错误，
    返回 ``False`` 让调用方按「已清理 = 幂等成功」处理；此时**没有容器可校验**，
    所以不存在越权风险（不会对任何容器下手）。
    """
    inspect = getattr(backend, "inspect", None)
    if inspect is None:
        raise CommandRejected(unsupported_message)
    try:
        detail = await inspect(container)
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status == 404:
            if allow_missing:
                return False
            raise CommandRejected(
                f"目标容器不存在（{container}），无法校验归属，拒绝执行；"
                "请核对 FA_NODE_RUNTIME_CONTAINER 与容器实际名称"
            ) from exc
        raise BackendUnavailable(
            f"容器后端 inspect 失败（HTTP {status}），无法校验归属: {exc}"
        ) from exc
    except httpx.RequestError as exc:
        raise BackendUnavailable(
            f"容器后端不可达（{type(exc).__name__}），无法校验归属: {exc}"
        ) from exc
    except Exception as exc:  # 兜底：归属校验失败的未知异常同样不得漏成 500
        raise BackendUnavailable(
            f"归属校验时容器后端异常（{type(exc).__name__}），拒绝执行: {exc}"
        ) from exc
    result = verify_container_ownership(detail, node_id=node_id, runtime_id=runtime_id)
    if not result.ok:
        raise CommandRejected("归属校验失败: " + "; ".join(result.errors))
    return True
