"""v1.2 F1 W2-4：Node 侧多 Runtime 容器注册表（``runtime_id → 容器名``）。

设计输入
--------
``docs/design/v1.2/01_node_provisioning.md``

- §4.5「一 Node 多 Runtime：容器注册表」—— ``runtime_containers`` 持久化到状态目录
  ``containers.json``（0600），provision 成功后写入、deprovision 后移除；
- §7「新 Node + 旧 Runtime 容器」—— 注册表未命中时由 Supervisor 回落单容器配置；
- §8.2 证伪 5 —— 同名容器 label 属于别的 runtime 时必须拒绝，且容器不被改动。

职责边界
--------
- 本模块只做**寻址元数据的持久化与校验**（纯本地状态，无网络、无 Docker 调用）；
- 生命周期寻址（注册表 → 回落 → ``RUNTIME_NOT_MANAGED``）由 ``node/supervisor.py``
  的 ``Supervisor.resolve_target()`` 实现；
- provisioning 编排仍在 ``node/provisioner.py``，本模块只被 ``node/control_client.py``
  在 provision 成功后写入 / deprovision 成功后移除。

安全口径
--------
1. **不存凭据**：只保存 runtime_id / 容器名 / 健康 URL / 注册时间；env、token、目录路径
   一律不入盘（``FA_ENROLLMENT_TOKEN`` 只在 Console → Node → 容器 env 链路上流转）。
2. **fail-closed**：文件损坏、版本不认识、node_id 与本机不符、容器名重复绑定、条目非法
   一律抛 ``RuntimeRegistryError``，**绝不静默重置成空表**（静默重置会让已运行的容器
   失去寻址，等于丢掉 Runtime 却继续计费）。
3. **运行期写入失败不吞**：``register`` / ``unregister`` 先写盘再改内存，写盘失败时内存
   保持原状，调用方（control_client）把失败如实上报给 Console。
4. **不越权**：一个容器名只能绑定一个 runtime_id；同一 runtime_id 重复注册视为
   provisioning 重放（幂等），换容器名必须显式 ``replace=True``。
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
from collections.abc import Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from node.container_spec import CONTAINER_NAME_PATTERN

logger = logging.getLogger("flashagent.node.registry")

#: 注册表文件格式版本（向后兼容判断用；不认识就 fail-closed）。
REGISTRY_VERSION = 1
DEFAULT_REGISTRY_FILENAME = "containers.json"

#: runtime_id 文法与 provisioning 侧同源（``node/provisioner.py`` 的 ``RUNTIME_ID_PATTERN``）：
#: 不许出现空白、斜杠、控制字符，避免把注册表当作任意键值存储滥用。
RUNTIME_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,127}$")

#: 单 Node 受管 Runtime 数上限（防御损坏/恶意文件把内存撑爆；正常容量由
#: ``FA_NODE_MAX_RUNTIMES``（默认 3）在 provisioning 闸门处限制）。
MAX_BINDINGS = 256

#: 健康 URL 只允许 http(s) 且必须有 host，且禁止控制字符（与 provisioning 同口径）。
HEALTH_URL_SCHEMES = frozenset({"http", "https"})


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class RuntimeRegistryError(ValueError):
    """注册表状态非法（损坏/串号/重复绑定/写盘失败）：调用方必须 fail-closed。"""


@dataclass(frozen=True, slots=True)
class RuntimeBinding:
    """一个 Runtime → 容器 的绑定（只含寻址元数据，不含凭据）。"""

    runtime_id: str
    container: str
    health_url: str | None = None
    registered_at: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "runtime_id": self.runtime_id,
            "container": self.container,
            "health_url": self.health_url,
            "registered_at": self.registered_at,
        }


def validate_runtime_id(runtime_id: str) -> str:
    value = (runtime_id or "").strip()
    if not RUNTIME_ID_PATTERN.match(value):
        raise RuntimeRegistryError(
            f"runtime_id 非法: {runtime_id!r}（只允许 [A-Za-z0-9][A-Za-z0-9_.:@-]{{0,127}}）"
        )
    return value


def validate_container_binding(container: str) -> str:
    """容器名只做 Docker 名称文法校验（不强制 ``fa-`` 前缀）。

    ``fa-`` 前缀是**创建**侧的约束（``node/container_spec.validate_container_name``）；
    注册表是读取侧，历史/人工容器（如 ``flash-agent-runtime``）也可能被登记，
    这里只拒绝路径穿越、带斜杠、控制字符等非法名。
    """
    value = (container or "").strip()
    if not value or not CONTAINER_NAME_PATTERN.match(value):
        raise RuntimeRegistryError(
            f"容器名非法: {container!r}（只允许 [a-zA-Z0-9][a-zA-Z0-9_.-]{{0,127}}）"
        )
    return value


def validate_health_url(url: str) -> str:
    value = (url or "").strip()
    if not value:
        raise RuntimeRegistryError("health_url 不能为空")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise RuntimeRegistryError("health_url 含控制字符")
    parts = urlsplit(value)
    if parts.scheme not in HEALTH_URL_SCHEMES or not parts.netloc:
        raise RuntimeRegistryError(
            f"health_url 非法: {value!r}（只允许 http(s)://host[:port]/path）"
        )
    return value


class RuntimeRegistry:
    """``runtime_id → RuntimeBinding`` 注册表（可选持久化，线程安全）。

    ``path=None`` 为纯内存模式（测试/单容器部署），生产由 ``NodeClientConfig`` 指向
    ``<FA_NODE_STATE_DIR>/containers.json``。
    """

    def __init__(
        self,
        path: str | os.PathLike[str] | None = None,
        *,
        node_id: str = "",
        max_bindings: int = MAX_BINDINGS,
    ) -> None:
        if max_bindings < 1:
            raise RuntimeRegistryError("max_bindings 必须为正整数")
        self._path = Path(path) if path not in (None, "") else None
        self._node_id = (node_id or "").strip()
        self._max_bindings = max_bindings
        self._lock = threading.RLock()
        self._bindings: dict[str, RuntimeBinding] = {}
        self._load()

    # --- 只读视图 ---------------------------------------------------------
    @property
    def path(self) -> Path | None:
        return self._path

    @property
    def node_id(self) -> str:
        return self._node_id

    def __len__(self) -> int:
        with self._lock:
            return len(self._bindings)

    def __contains__(self, runtime_id: object) -> bool:
        with self._lock:
            return str(runtime_id) in self._bindings

    def binding_for(self, runtime_id: str) -> RuntimeBinding | None:
        with self._lock:
            return self._bindings.get((runtime_id or "").strip())

    def container_for(self, runtime_id: str) -> str | None:
        """命中返回容器名；未命中 ``None``（回落逻辑在 Supervisor）。"""
        binding = self.binding_for(runtime_id)
        return binding.container if binding else None

    def ids(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._bindings))

    def count(self, exclude_runtime_id: str | None = None) -> int:
        """受管 Runtime 数（容量闸数据源；可排除正在重放的那个 runtime_id）。"""
        with self._lock:
            if not exclude_runtime_id:
                return len(self._bindings)
            return sum(1 for rid in self._bindings if rid != exclude_runtime_id)

    def snapshot(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {rid: binding.as_dict() for rid, binding in sorted(self._bindings.items())}

    # --- 写入 -------------------------------------------------------------
    def register(
        self,
        runtime_id: str,
        container: str,
        *,
        health_url: str | None = None,
        replace: bool = True,
    ) -> RuntimeBinding:
        """登记 ``runtime_id → container``；持久化成功后内存才生效。

        - 同一 runtime 换容器名必须 ``replace=True``（显式），否则 ``RuntimeRegistryError``；
        - 容器名已被**别的** runtime 绑定 → 一律拒绝（防别名/越权寻址）。
        """
        rid = validate_runtime_id(runtime_id)
        name = validate_container_binding(container)
        url = validate_health_url(health_url) if health_url else None
        with self._lock:
            existing = self._bindings.get(rid)
            if existing is not None and existing.container != name and not replace:
                raise RuntimeRegistryError(
                    f"Runtime {rid} 已绑定容器 {existing.container}，拒绝改为 {name}（replace=False）"
                )
            for other_id, binding in self._bindings.items():
                if other_id != rid and binding.container == name:
                    raise RuntimeRegistryError(
                        f"容器 {name} 已绑定 Runtime {other_id}，拒绝重复绑定（防越权寻址）"
                    )
            if existing is None and len(self._bindings) >= self._max_bindings:
                raise RuntimeRegistryError(
                    f"注册表条目已达上限 {self._max_bindings}，拒绝登记 {rid}"
                )
            binding = RuntimeBinding(
                runtime_id=rid,
                container=name,
                health_url=url,
                registered_at=utc_now(),
            )
            candidate = dict(self._bindings)
            candidate[rid] = binding
            self._commit(candidate)
            return binding

    def unregister(self, runtime_id: str) -> bool:
        """移除绑定；返回是否真的存在（幂等）。"""
        rid = (runtime_id or "").strip()
        with self._lock:
            if rid not in self._bindings:
                return False
            candidate = dict(self._bindings)
            candidate.pop(rid, None)
            self._commit(candidate)
            return True

    # --- 持久化 -----------------------------------------------------------
    def _commit(self, candidate: Mapping[str, RuntimeBinding]) -> None:
        """先落盘再换内存：写盘失败时内存保持原状（调用方据此上报失败）。"""
        self._write(candidate)
        self._bindings = dict(candidate)

    def _write(self, bindings: Mapping[str, RuntimeBinding]) -> None:
        if self._path is None:
            return
        payload = {
            "version": REGISTRY_VERSION,
            "node_id": self._node_id,
            "updated_at": utc_now(),
            "runtimes": {rid: binding.as_dict() for rid, binding in sorted(bindings.items())},
        }
        data = json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
        directory = self._path.parent
        try:
            directory.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=str(directory), prefix=".containers.", suffix=".tmp")
        except OSError as exc:
            raise RuntimeRegistryError(f"注册表目录不可写（{directory}）: {exc}") from exc
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self._path)
        except OSError as exc:
            with suppress(OSError):
                os.unlink(tmp)
            raise RuntimeRegistryError(f"注册表写入失败（{self._path}）: {exc}") from exc

    def _load(self) -> None:
        if self._path is None or not self._path.exists():
            return
        try:
            raw = self._path.read_text(encoding="utf-8")
        except OSError as exc:
            raise RuntimeRegistryError(f"注册表不可读（{self._path}）: {exc}") from exc
        try:
            payload = json.loads(raw)
        except ValueError as exc:
            raise RuntimeRegistryError(
                f"注册表 JSON 损坏（{self._path}），fail-closed 拒绝启动: {exc}"
            ) from exc
        if not isinstance(payload, Mapping):
            raise RuntimeRegistryError(f"注册表根节点必须是对象（{self._path}）")
        version = payload.get("version", REGISTRY_VERSION)
        if version != REGISTRY_VERSION:
            raise RuntimeRegistryError(
                f"注册表版本不支持: {version!r}（本 Node 只认识 {REGISTRY_VERSION}）"
            )
        stored_node = str(payload.get("node_id") or "").strip()
        if stored_node and self._node_id and stored_node != self._node_id:
            raise RuntimeRegistryError(
                f"注册表属于 Node {stored_node}，与本机 {self._node_id} 不符（拒绝跨 Node 复用状态）"
            )
        if not stored_node and self._node_id:
            # 首次写入时补上 node_id：老文件（无 node_id）不算错，但要立刻绑定到本机。
            stored_node = self._node_id
        runtimes = payload.get("runtimes") or {}
        if not isinstance(runtimes, Mapping):
            raise RuntimeRegistryError("注册表 runtimes 必须是对象")
        if len(runtimes) > self._max_bindings:
            raise RuntimeRegistryError(
                f"注册表条目数 {len(runtimes)} 超过上限 {self._max_bindings}（拒绝加载）"
            )
        bindings: dict[str, RuntimeBinding] = {}
        seen_containers: dict[str, str] = {}
        for raw_id, item in runtimes.items():
            rid = validate_runtime_id(str(raw_id))
            if not isinstance(item, Mapping):
                raise RuntimeRegistryError(f"注册表条目 {rid} 必须是对象")
            name = validate_container_binding(str(item.get("container") or ""))
            url = item.get("health_url")
            url = validate_health_url(str(url)) if url else None
            owner = seen_containers.get(name)
            if owner and owner != rid:
                raise RuntimeRegistryError(
                    f"注册表内容器 {name} 重复绑定（{owner} 与 {rid}），状态非法"
                )
            seen_containers[name] = rid
            bindings[rid] = RuntimeBinding(
                runtime_id=rid,
                container=name,
                health_url=url,
                registered_at=str(item.get("registered_at") or ""),
            )
        self._bindings = bindings
        self._node_id = stored_node or self._node_id
        # 历史文件权限可能更宽：读到就自愈成 0600（不因权限拒绝启动，但留告警）。
        with suppress(OSError):
            mode = self._path.stat().st_mode & 0o777
            if mode & 0o077:
                logger.warning(
                    "注册表权限过宽 %o（应 0600），已自动收紧: %s", mode, self._path
                )
                os.chmod(self._path, 0o600)

    def reload(self) -> None:
        """重新读盘（运维手工修正文件后可用；损坏仍 fail-closed）。"""
        with self._lock:
            self._bindings = {}
            self._load()

    def __iter__(self) -> Iterable[RuntimeBinding]:
        with self._lock:
            return iter(tuple(self._bindings.values()))


__all__ = [
    "DEFAULT_REGISTRY_FILENAME",
    "MAX_BINDINGS",
    "REGISTRY_VERSION",
    "RUNTIME_ID_PATTERN",
    "RuntimeBinding",
    "RuntimeRegistry",
    "RuntimeRegistryError",
    "validate_container_binding",
    "validate_health_url",
    "validate_runtime_id",
]
