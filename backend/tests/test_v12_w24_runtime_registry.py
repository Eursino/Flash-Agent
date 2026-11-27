"""v1.2 F1 W2-4：一 Node 多 Runtime 注册表 / 单容器回落 / 生命周期寻址（证伪用例）。

覆盖设计 ``docs/design/v1.2/01_node_provisioning.md``：

- §4.5「一 Node 多 Runtime：容器注册表」—— ``runtime_id → 容器名`` 落盘、按 runtime_id
  寻址、容量以注册表为准；
- §7「旧单容器兼容」—— 注册表未命中回落 ``FA_NODE_RUNTIME_CONTAINER`` /
  ``FA_NODE_RUNTIME_HEALTH_URL``，行为与 v1.1 逐字一致；
- §8.2 证伪 5 —— 同名/其它 Runtime 的容器（Label 不符）必须拒绝且容器不被改动。

本卡证伪面（先红后绿的依据）：
1. 一 Node 两 Runtime：``stop/start/restart/recreate`` 只碰被寻址的那个，另一个零副作用；
2. 旧单容器路径回归：无注册表命中时容器名/健康 URL 完全沿用配置（历史行为不变）；
3. Label 越权拒：注册表把 rt-B 指向 fa-b，但 fa-b 的 Label 属于 rt-C → 拒绝且不调用后端；
   deprovision 下发的 ``container_name`` 与 runtime_id 寻址不一致 → 拒绝；
4. 注册表 fail-closed：损坏/串 Node/重复绑定/非法名一律拒绝，绝不静默重置；
5. 凭据 0：``containers.json`` 里只有寻址元数据，出现任何 token 即失败。
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path

import httpx
import pytest

import node.control_client as control_client_module
from node.backends import NoopBackend
from node.container_spec import ProvisionPolicy
from node.control_client import CODE_REGISTRY_FAILED, NodeClientConfig, NodeControlClient
from node.ownership import expected_labels
from node.provisioner import CODE_CAPACITY_EXCEEDED
from node.runtime_registry import (
    DEFAULT_REGISTRY_FILENAME,
    RuntimeRegistry,
    RuntimeRegistryError,
)
from node.supervisor import (
    CODE_RUNTIME_NOT_MANAGED,
    DEFAULT_RUNTIME_CONTAINER,
    CommandRejected,
    Supervisor,
    SupervisorConfig,
)
from shared.protocols.envelope import Envelope, EnvelopeType

NODE_ID = "node-1"
RID_A = "11111111-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
RID_B = "22222222-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
RID_C = "33333333-cccc-4ccc-8ccc-cccccccccccc"
CONTAINER_A = "fa-runtime-aaaaaaaa"
CONTAINER_B = "fa-runtime-bbbbbbbb"
IMAGE = "flash-agent-runtime:1.2.0"
#: 假令牌：任何输出/落盘文件里出现它都算凭据泄漏。
TOKEN_VALUE = "enroll-token-w24-must-not-leak-9a8b7c6d"


# --------------------------------------------------------------------------- 夹具


def policy(**overrides) -> ProvisionPolicy:
    kwargs = dict(
        allowed_image_prefixes=("flash-agent-runtime",),
        allowed_networks=("flash-agent_default",),
    )
    kwargs.update(overrides)
    return ProvisionPolicy(**kwargs)


def _http_404(container: str) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", f"http://docker.test/containers/{container}/json")
    response = httpx.Response(404, request=request)
    return httpx.HTTPStatusError("not found", request=request, response=response)


def calls(backend: FakeBackend, name: str) -> list[tuple]:
    return [call for call in backend.calls if call[0] == name]


class RecordingHealth:
    def __init__(self, ok: bool = True) -> None:
        self.ok = ok
        self.urls: list[str] = []

    async def check(self, url: str, *, timeout_seconds: float = 5.0) -> bool:
        self.urls.append(url)
        return self.ok


class FakeBackend(NoopBackend):
    """带 inspect 的 Docker API 替身：每个容器有自己的 Label/镜像/运行态。

    ``manual`` 用来模拟「历史人工创建的容器」（不在 ``containers`` 里，但仍可 inspect），
    它是 Label 越权用例的载体；白名单校验仍走 ``NoopBackend`` 的同源实现。
    """

    def __init__(self, *, policy_: ProvisionPolicy | None = None,
                 manual: dict[str, dict] | None = None) -> None:
        super().__init__(images={IMAGE}, policy=policy_ or policy())
        self.running: set[str] = set()
        self.manual: dict[str, dict] = dict(manual or {})
        self.removed: list[tuple[str, bool, bool]] = []
        self.volume_removals: list[str] = []
        self.inspect_calls: list[str] = []

    async def start(self, container: str) -> None:
        await super().start(container)
        self.running.add(container)

    async def stop(self, container: str) -> None:
        await super().stop(container)
        self.running.discard(container)

    async def inspect(self, container: str) -> dict:
        self.inspect_calls.append(container)
        spec = self.containers.get(container)
        if spec is not None:
            return {
                "Name": f"/{container}",
                "Config": {"Labels": dict(spec.labels), "Image": spec.image},
                "State": {"Running": container in self.running},
            }
        manual = self.manual.get(container)
        if manual is not None:
            return {
                "Name": f"/{container}",
                "Config": {"Labels": dict(manual["labels"]), "Image": manual.get("image", IMAGE)},
                "State": {"Running": bool(manual.get("running", True))},
            }
        raise _http_404(container)

    async def remove_container(self, container: str, *, force: bool = False,
                               remove_volumes: bool = False) -> dict:
        existed = container in self.containers or container in self.manual
        result = await super().remove_container(
            container, force=force, remove_volumes=remove_volumes
        )
        self.manual.pop(container, None)
        self.running.discard(container)
        self.removed.append((container, force, remove_volumes))
        return {**result, "removed": bool(result.get("removed") or existed)}

    async def remove_volume(self, name: str, *, policy: ProvisionPolicy | None = None) -> dict:
        result = await super().remove_volume(name, policy=policy)
        self.volume_removals.append(name)
        return result


async def _noop_sleep(_seconds: float) -> None:
    return None


def build_supervisor(
    backend: FakeBackend,
    *,
    registry: RuntimeRegistry | None = None,
    container: str = DEFAULT_RUNTIME_CONTAINER,
    health_url: str = "http://runtime:8080/health",
    fallback: bool = True,
    health: RecordingHealth | None = None,
) -> tuple[Supervisor, RecordingHealth]:
    checker = health or RecordingHealth()
    config = SupervisorConfig(
        node_id=NODE_ID,
        container=container,
        health_url=health_url,
        drain_seconds=0,
        stop_timeout_seconds=2,
        start_timeout_seconds=2,
        health_timeout_seconds=0.01,
        health_poll_interval=0,
        registry=registry,
        fallback_container_enabled=fallback,
    )
    return Supervisor(config, backend, health_checker=checker, sleep=_noop_sleep), checker


def seed_container(backend: FakeBackend, container: str, runtime_id: str) -> None:
    """模拟「已 provision 且运行中」的容器（labels 与 runtime_id 一致）。"""
    backend.manual[container] = {
        "labels": expected_labels(NODE_ID, runtime_id),
        "image": IMAGE,
        "running": True,
    }
    backend.running.add(container)


def two_runtime_registry(tmp_path: Path) -> RuntimeRegistry:
    registry = RuntimeRegistry(tmp_path / DEFAULT_REGISTRY_FILENAME, node_id=NODE_ID)
    registry.register(RID_A, CONTAINER_A, health_url=f"http://{CONTAINER_A}:8080/health")
    registry.register(RID_B, CONTAINER_B, health_url=f"http://{CONTAINER_B}:8080/health")
    return registry


# --------------------------------------------------------------------------- 1 注册表持久化


def test_registry_persists_0600_and_reloads(tmp_path: Path) -> None:
    path = tmp_path / DEFAULT_REGISTRY_FILENAME
    registry = RuntimeRegistry(path, node_id=NODE_ID)
    registry.register(RID_A, CONTAINER_A, health_url=f"http://{CONTAINER_A}:8080/health")
    registry.register(RID_B, CONTAINER_B)

    assert path.exists()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["version"] == 1
    assert payload["node_id"] == NODE_ID
    assert set(payload["runtimes"]) == {RID_A, RID_B}

    reloaded = RuntimeRegistry(path, node_id=NODE_ID)
    assert reloaded.count() == 2
    assert reloaded.container_for(RID_A) == CONTAINER_A
    assert reloaded.binding_for(RID_B).health_url is None


def test_registry_file_contains_only_addressing_metadata(tmp_path: Path) -> None:
    """凭据 0：注册表只存寻址元数据，token/env 一律不落盘。"""
    path = tmp_path / DEFAULT_REGISTRY_FILENAME
    registry = RuntimeRegistry(path, node_id=NODE_ID)
    registry.register(RID_A, CONTAINER_A, health_url=f"http://{CONTAINER_A}:8080/health")
    text = path.read_text(encoding="utf-8")
    payload = json.loads(text)
    for entry in payload["runtimes"].values():
        assert set(entry) == {"runtime_id", "container", "health_url", "registered_at"}
    assert TOKEN_VALUE not in text
    assert "FA_ENROLLMENT_TOKEN" not in text
    assert "env" not in text.lower()


def test_registry_corrupt_file_fails_closed_without_reset(tmp_path: Path) -> None:
    path = tmp_path / DEFAULT_REGISTRY_FILENAME
    path.write_text('{"version": 1, "runtimes": ', encoding="utf-8")
    before = path.read_text(encoding="utf-8")
    with pytest.raises(RuntimeRegistryError):
        RuntimeRegistry(path, node_id=NODE_ID)
    # 绝不静默重置成空表（否则已运行容器直接失去寻址）
    assert path.read_text(encoding="utf-8") == before


def test_registry_rejects_other_node_state(tmp_path: Path) -> None:
    path = tmp_path / DEFAULT_REGISTRY_FILENAME
    RuntimeRegistry(path, node_id="node-1").register(RID_A, CONTAINER_A)
    with pytest.raises(RuntimeRegistryError):
        RuntimeRegistry(path, node_id="node-2")


def test_registry_rejects_duplicate_container_binding(tmp_path: Path) -> None:
    registry = RuntimeRegistry(tmp_path / DEFAULT_REGISTRY_FILENAME, node_id=NODE_ID)
    registry.register(RID_A, CONTAINER_A)
    with pytest.raises(RuntimeRegistryError):
        registry.register(RID_B, CONTAINER_A)
    # 失败不动既有绑定
    assert registry.container_for(RID_A) == CONTAINER_A
    assert registry.container_for(RID_B) is None


@pytest.mark.parametrize(
    ("runtime_id", "container", "health_url"),
    [
        ("bad id with space", CONTAINER_A, None),
        ("../etc/passwd", CONTAINER_A, None),
        (RID_A, "../escape", None),
        (RID_A, "fa-runtime/with-slash", None),
        (RID_A, CONTAINER_A, "file:///etc/passwd"),
        (RID_A, CONTAINER_A, "http://"),
    ],
)
def test_registry_rejects_invalid_addressing(
    tmp_path: Path, runtime_id: str, container: str, health_url: str | None
) -> None:
    registry = RuntimeRegistry(tmp_path / DEFAULT_REGISTRY_FILENAME, node_id=NODE_ID)
    with pytest.raises(RuntimeRegistryError):
        registry.register(runtime_id, container, health_url=health_url)
    assert registry.count() == 0


def test_registry_rebind_requires_explicit_replace(tmp_path: Path) -> None:
    registry = RuntimeRegistry(tmp_path / DEFAULT_REGISTRY_FILENAME, node_id=NODE_ID)
    registry.register(RID_A, CONTAINER_A)
    with pytest.raises(RuntimeRegistryError):
        registry.register(RID_A, CONTAINER_B, replace=False)
    registry.register(RID_A, CONTAINER_B, replace=True)
    assert registry.container_for(RID_A) == CONTAINER_B


def test_registry_unregister_is_idempotent_and_persisted(tmp_path: Path) -> None:
    path = tmp_path / DEFAULT_REGISTRY_FILENAME
    registry = RuntimeRegistry(path, node_id=NODE_ID)
    registry.register(RID_A, CONTAINER_A)
    assert registry.unregister(RID_A) is True
    assert registry.unregister(RID_A) is False
    assert RuntimeRegistry(path, node_id=NODE_ID).count() == 0


# --------------------------------------------------------------------------- 2 寻址隔离


async def test_two_runtimes_stop_is_isolated(tmp_path: Path) -> None:
    backend = FakeBackend()
    seed_container(backend, CONTAINER_A, RID_A)
    seed_container(backend, CONTAINER_B, RID_B)
    supervisor, _ = build_supervisor(backend, registry=two_runtime_registry(tmp_path))

    result = await supervisor.execute("stop", runtime_id=RID_A)

    assert result.ok is True
    assert [(c[0], c[1]) for c in calls(backend, "stop")] == [("stop", CONTAINER_A)]
    assert CONTAINER_A not in backend.running
    assert CONTAINER_B in backend.running  # 另一个 Runtime 零副作用
    assert result.details["source"] == "registry"
    assert result.details["container"] == CONTAINER_A


async def test_two_runtimes_start_is_isolated(tmp_path: Path) -> None:
    backend = FakeBackend()
    seed_container(backend, CONTAINER_A, RID_A)
    seed_container(backend, CONTAINER_B, RID_B)
    backend.running.discard(CONTAINER_B)
    supervisor, _ = build_supervisor(backend, registry=two_runtime_registry(tmp_path))

    result = await supervisor.execute("start", runtime_id=RID_B)

    assert result.ok is True
    assert [(c[0], c[1]) for c in calls(backend, "start")] == [("start", CONTAINER_B)]
    assert CONTAINER_B in backend.running
    assert CONTAINER_A in backend.running


async def test_two_runtimes_restart_uses_own_container_and_health_url(tmp_path: Path) -> None:
    backend = FakeBackend()
    seed_container(backend, CONTAINER_A, RID_A)
    seed_container(backend, CONTAINER_B, RID_B)
    registry = two_runtime_registry(tmp_path)
    supervisor, health = build_supervisor(backend, registry=registry)

    result = await supervisor.execute("restart", runtime_id=RID_A)

    assert result.ok is True
    touched = {call[1] for call in backend.calls if call[0] in {"stop", "start"}}
    assert touched == {CONTAINER_A}
    assert health.urls == [f"http://{CONTAINER_A}:8080/health"]


async def test_two_runtimes_recreate_is_isolated(tmp_path: Path) -> None:
    backend = FakeBackend()
    seed_container(backend, CONTAINER_A, RID_A)
    seed_container(backend, CONTAINER_B, RID_B)
    supervisor, _ = build_supervisor(backend, registry=two_runtime_registry(tmp_path))

    result = await supervisor.execute("recreate", runtime_id=RID_A)

    assert result.ok is True
    assert [c[1] for c in calls(backend, "recreate")] == [CONTAINER_A]
    assert [c[1] for c in calls(backend, "stop")] == [CONTAINER_A]
    assert result.details["container"] == CONTAINER_A


async def test_registry_entry_derives_health_url_when_missing(tmp_path: Path) -> None:
    backend = FakeBackend()
    seed_container(backend, CONTAINER_A, RID_A)
    registry = RuntimeRegistry(tmp_path / DEFAULT_REGISTRY_FILENAME, node_id=NODE_ID)
    registry.register(RID_A, CONTAINER_A)  # 不登记 health_url
    supervisor, health = build_supervisor(backend, registry=registry)

    assert await supervisor.execute("health", runtime_id=RID_A)

    assert health.urls == [f"http://{CONTAINER_A}:8080/health"]


async def test_registry_wins_over_single_container_fallback(tmp_path: Path) -> None:
    """寻址优先级：注册表命中优先，绝不误操作单容器配置里的那个。"""
    backend = FakeBackend()
    seed_container(backend, CONTAINER_A, RID_A)
    seed_container(backend, "flash-agent-runtime", RID_C)
    supervisor, _ = build_supervisor(backend, registry=two_runtime_registry(tmp_path))

    result = await supervisor.execute("stop", runtime_id=RID_A)

    assert result.ok is True
    assert [c[1] for c in calls(backend, "stop")] == [CONTAINER_A]
    assert "flash-agent-runtime" in backend.running


# --------------------------------------------------------------------------- 3 单容器回落回归


async def test_single_container_fallback_behaviour_unchanged() -> None:
    """无注册表命中 → 完全沿用 FA_NODE_RUNTIME_CONTAINER / HEALTH_URL（v1.1 行为）。"""
    backend = FakeBackend()
    backend.manual["flash-agent-runtime"] = {
        "labels": expected_labels(NODE_ID, "rt-legacy"),
        "image": IMAGE,
        "running": True,
    }
    supervisor, health = build_supervisor(
        backend, registry=None,
        container="flash-agent-runtime", health_url="http://runtime:8080/health",
    )

    result = await supervisor.execute("restart", runtime_id="rt-legacy")

    assert result.ok is True
    assert result.details["source"] == "fallback"
    assert result.details["container"] == "flash-agent-runtime"
    assert [c[1] for c in calls(backend, "stop")] == ["flash-agent-runtime"]
    assert [c[1] for c in calls(backend, "start")] == ["flash-agent-runtime"]
    assert health.urls == ["http://runtime:8080/health"]


async def test_legacy_no_runtime_id_still_uses_single_container() -> None:
    """HTTP 旁路（无 runtime_id）继续是单容器语义：调用方不需要知道注册表。"""
    backend = FakeBackend()
    supervisor, _ = build_supervisor(backend, container="flash-agent-runtime")

    result = await supervisor.execute("stop")

    assert result.ok is True
    assert result.details["source"] == "legacy"
    assert [c[1] for c in calls(backend, "stop")] == ["flash-agent-runtime"]


async def test_fallback_disabled_rejects_unmanaged_runtime(tmp_path: Path) -> None:
    backend = FakeBackend()
    registry = RuntimeRegistry(tmp_path / DEFAULT_REGISTRY_FILENAME, node_id=NODE_ID)
    registry.register(RID_A, CONTAINER_A)
    supervisor, _ = build_supervisor(
        backend, registry=registry, container="", fallback=False
    )

    with pytest.raises(CommandRejected) as excinfo:
        supervisor.resolve_target(RID_B)
    assert CODE_RUNTIME_NOT_MANAGED in str(excinfo.value)
    # 解析失败 = 一个后端调用都不发
    assert backend.calls == []


def test_from_env_empty_container_disables_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FA_NODE_RUNTIME_CONTAINER", "")
    config = SupervisorConfig.from_env()
    assert config.container == ""
    assert config.fallback_container_enabled is False

    monkeypatch.delenv("FA_NODE_RUNTIME_CONTAINER")
    legacy = SupervisorConfig.from_env()
    assert legacy.container == DEFAULT_RUNTIME_CONTAINER
    assert legacy.fallback_container_enabled is True
    assert legacy.health_url == "http://runtime:8080/health"


# --------------------------------------------------------------------------- 4 控制面：Label 越权 / 寻址


class FakeWS:
    def __init__(self) -> None:
        self.sent: list[Envelope] = []

    async def send(self, text: str) -> None:
        self.sent.append(Envelope.parse(text))

    async def send_text(self, text: str) -> None:
        await self.send(text)

    async def close(self, code: int = 1000) -> None:
        return None

    def progress(self) -> list[dict]:
        return [
            envelope.payload
            for envelope in self.sent
            if envelope.type is EnvelopeType.OPERATION_PROGRESS
        ]


def operation_envelope(payload: dict, *, message_id: str = "msg-1") -> Envelope:
    return Envelope.model_validate(
        {
            "protocol_version": "1.0",
            "message_id": message_id,
            "type": "NODE_OPERATION",
            "node_id": NODE_ID,
            "correlation_id": payload["operation_id"],
            "sequence": 1,
            "payload": payload,
        }
    )


def build_client(
    backend: FakeBackend,
    *,
    registry: RuntimeRegistry | None = None,
    config: NodeClientConfig | None = None,
    health: RecordingHealth | None = None,
) -> tuple[NodeControlClient, RecordingHealth]:
    supervisor, checker = build_supervisor(backend, registry=registry, health=health)
    client = NodeControlClient(
        config or NodeClientConfig(node_name=NODE_ID),
        supervisor=supervisor,
        backend=backend,
        registry=registry,
    )
    client.node_id = NODE_ID
    return client, checker


async def wait_for_executed(
    client: NodeControlClient, operation_id: str, timeout: float = 5.0
) -> list[dict]:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if operation_id in client.executed:
            return client.executed[operation_id]
        await asyncio.sleep(0.01)
    raise AssertionError(f"等待 operation {operation_id} 收尾超时")


async def test_control_client_rejects_container_owned_by_other_runtime(tmp_path: Path) -> None:
    """Label 越权拒：注册表指向 fa-b，但 fa-b 属于 rt-C → 拒绝且不动容器。"""
    backend = FakeBackend()
    seed_container(backend, CONTAINER_B, RID_C)  # 不是 rt-B！
    client, _ = build_client(backend, registry=two_runtime_registry(tmp_path))
    ws = FakeWS()
    payload = {
        "operation_id": "op-label-guard",
        "operation_type": "stop",
        "runtime_id": RID_B,
    }

    await client._handle(ws, operation_envelope(payload))
    final = (await wait_for_executed(client, "op-label-guard"))[-1]

    assert final["status"] == "failed"
    assert "归属校验失败" in final["message"]
    assert calls(backend, "stop") == []
    assert CONTAINER_B in backend.running


async def test_control_client_routes_action_to_registry_container(tmp_path: Path) -> None:
    backend = FakeBackend()
    seed_container(backend, CONTAINER_A, RID_A)
    seed_container(backend, CONTAINER_B, RID_B)
    client, _ = build_client(backend, registry=two_runtime_registry(tmp_path))
    ws = FakeWS()

    await client._handle(ws, operation_envelope({
        "operation_id": "op-addr", "operation_type": "stop", "runtime_id": RID_B,
    }))
    final = (await wait_for_executed(client, "op-addr"))[-1]

    assert final["status"] == "succeeded"
    assert [c[1] for c in calls(backend, "stop")] == [CONTAINER_B]
    assert CONTAINER_A in backend.running


async def test_control_client_rejects_runtime_not_managed_by_node(tmp_path: Path) -> None:
    backend = FakeBackend()
    registry = RuntimeRegistry(tmp_path / DEFAULT_REGISTRY_FILENAME, node_id=NODE_ID)
    registry.register(RID_A, CONTAINER_A)
    supervisor, _ = build_supervisor(
        backend, registry=registry, container="", fallback=False
    )
    client = NodeControlClient(
        NodeClientConfig(node_name=NODE_ID), supervisor=supervisor, backend=backend,
        registry=registry,
    )
    client.node_id = NODE_ID
    ws = FakeWS()

    await client._handle(ws, operation_envelope({
        "operation_id": "op-not-managed", "operation_type": "stop", "runtime_id": RID_B,
    }))
    final = (await wait_for_executed(client, "op-not-managed"))[-1]

    assert final["status"] == "failed"
    assert CODE_RUNTIME_NOT_MANAGED in final["message"]
    assert backend.calls == []


async def test_precheck_allowlist_extends_with_registry(tmp_path: Path) -> None:
    """FA_NODE_ALLOWED_RUNTIMES 静态名单 ∪ 注册表；名单外且不在注册表 → 拒绝。"""
    backend = FakeBackend()
    client, _ = build_client(
        backend,
        registry=two_runtime_registry(tmp_path),
        config=NodeClientConfig(node_name=NODE_ID, allowed_runtime_ids={"rt-static"}),
    )

    assert client._precheck("stop", RID_A, {"runtime_id": RID_A}) is None
    assert client._precheck("stop", "rt-static", {"runtime_id": "rt-static"}) is None
    rejection = client._precheck("stop", "rt-unknown", {"runtime_id": "rt-unknown"})
    assert rejection is not None
    assert rejection["code"] == "UNAUTHORIZED"


# --------------------------------------------------------------------------- 5 provision 写注册表 / deprovision 清绑定


def provision_payload(runtime_id: str, container: str) -> dict:
    return {
        "container_name": container,
        "image": IMAGE,
        "network": "flash-agent_default",
        "labels": expected_labels(NODE_ID, runtime_id),
        "env": {
            "FA_RUNTIME_ID": runtime_id,
            "FA_RUNTIME_NAME": f"rt-{runtime_id[:8]}",
            "FA_CONSOLE_URL": "http://console:8000",
            "FA_ENROLLMENT_TOKEN": TOKEN_VALUE,
            "FA_RUNTIME_STATE_DIR": "/data",
            "FA_RUNTIME_WORKSPACE": "/workspace",
            "FA_PROVIDER_BASE_URL": "",
            "FA_PROVIDER_MODEL": "",
        },
        "volumes": [
            {"name": f"fa-rt-{runtime_id[:8]}-data", "target": "/data"},
            {"name": f"fa-rt-{runtime_id[:8]}-workspace", "target": "/workspace"},
        ],
        "restart_policy": "unless-stopped",
        "health": {"url": f"http://{container}:8080/health", "timeout_seconds": 1},
        "init": {"chown": "10001:10001"},
        "limits": {"memory_bytes": 0, "nano_cpus": 0},
    }


async def test_provision_registers_binding_and_runtimes_stay_independent(tmp_path: Path) -> None:
    path = tmp_path / DEFAULT_REGISTRY_FILENAME
    backend = FakeBackend()
    registry = RuntimeRegistry(path, node_id=NODE_ID)
    client, _ = build_client(backend, registry=registry)
    ws = FakeWS()

    for op, rid, container in (
        ("op-prov-a", RID_A, CONTAINER_A),
        ("op-prov-b", RID_B, CONTAINER_B),
    ):
        await client._handle(ws, operation_envelope({
            "operation_id": op, "operation_type": "provision", "runtime_id": rid,
            "provision": provision_payload(rid, container),
        }))
        final = (await wait_for_executed(client, op))[-1]
        assert final["status"] == "succeeded", final

    assert registry.count() == 2
    assert registry.container_for(RID_A) == CONTAINER_A
    assert registry.binding_for(RID_A).health_url == f"http://{CONTAINER_A}:8080/health"
    # 落盘文件不含凭据（provision payload 里的假 token 绝不入盘）
    assert TOKEN_VALUE not in path.read_text(encoding="utf-8")

    before = {call[1] for call in calls(backend, "stop")}
    await client._handle(ws, operation_envelope({
        "operation_id": "op-stop-a", "operation_type": "stop", "runtime_id": RID_A,
    }))
    final = (await wait_for_executed(client, "op-stop-a"))[-1]
    assert final["status"] == "succeeded"
    assert [c[1] for c in calls(backend, "stop")] == [*before, CONTAINER_A]
    assert CONTAINER_B in backend.running


async def test_capacity_uses_registry_not_guessing(tmp_path: Path) -> None:
    backend = FakeBackend()
    client, _ = build_client(
        backend, registry=RuntimeRegistry(tmp_path / DEFAULT_REGISTRY_FILENAME, node_id=NODE_ID)
    )
    client.provisioner.config.max_runtimes = 1
    ws = FakeWS()

    await client._handle(ws, operation_envelope({
        "operation_id": "op-cap-a", "operation_type": "provision", "runtime_id": RID_A,
        "provision": provision_payload(RID_A, CONTAINER_A),
    }))
    assert (await wait_for_executed(client, "op-cap-a"))[-1]["status"] == "succeeded"

    await client._handle(ws, operation_envelope({
        "operation_id": "op-cap-b", "operation_type": "provision", "runtime_id": RID_B,
        "provision": provision_payload(RID_B, CONTAINER_B),
    }))
    final = (await wait_for_executed(client, "op-cap-b"))[-1]

    assert final["message"] == CODE_CAPACITY_EXCEEDED
    assert CONTAINER_B not in backend.containers


async def test_registry_write_failure_is_reported_as_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """容器起来了但注册表写不进去 = 不可寻址，必须 failed，不能谎报 succeeded。"""
    backend = FakeBackend()
    registry = RuntimeRegistry(tmp_path / DEFAULT_REGISTRY_FILENAME, node_id=NODE_ID)
    client, _ = build_client(backend, registry=registry)
    ws = FakeWS()

    def boom(*_args, **_kwargs):
        raise RuntimeRegistryError("磁盘只读")

    monkeypatch.setattr(registry, "register", boom)
    await client._handle(ws, operation_envelope({
        "operation_id": "op-reg-fail", "operation_type": "provision", "runtime_id": RID_A,
        "provision": provision_payload(RID_A, CONTAINER_A),
    }))
    final = (await wait_for_executed(client, "op-reg-fail"))[-1]

    assert final["status"] == "failed"
    assert CODE_REGISTRY_FAILED in final["message"]
    assert final["details"]["requires_reconcile"] is True
    assert registry.count() == 0


async def test_deprovision_addressing_label_guard_and_unregister(tmp_path: Path) -> None:
    backend = FakeBackend()
    seed_container(backend, CONTAINER_A, RID_A)
    seed_container(backend, CONTAINER_B, RID_B)
    registry = two_runtime_registry(tmp_path)
    client, _ = build_client(backend, registry=registry)
    ws = FakeWS()

    # 5a) 下发的 container_name 与 runtime_id 寻址不一致 → 拒绝（防越权删别人的容器）
    await client._handle(ws, operation_envelope({
        "operation_id": "op-dep-mismatch",
        "operation_type": "deprovision",
        "runtime_id": RID_A,
        "deprovision": {"container_name": CONTAINER_B},
    }))
    final = (await wait_for_executed(client, "op-dep-mismatch"))[-1]
    assert final["status"] == "failed"
    assert "寻址不一致" in final["message"]
    assert backend.removed == []
    assert registry.count() == 2

    # 5b) 正确寻址 → 只删 A，B 与 B 的绑定都不受影响
    await client._handle(ws, operation_envelope({
        "operation_id": "op-dep-a",
        "operation_type": "deprovision",
        "runtime_id": RID_A,
        "deprovision": {"container_name": CONTAINER_A, "remove_volumes": False},
    }))
    final = (await wait_for_executed(client, "op-dep-a"))[-1]

    assert final["status"] == "succeeded", final
    assert [item[0] for item in backend.removed] == [CONTAINER_A]
    assert final["details"]["container_removed"] is True
    assert registry.container_for(RID_A) is None
    assert registry.container_for(RID_B) == CONTAINER_B
    assert CONTAINER_B in backend.manual  # 另一个 Runtime 的容器仍在


async def test_deprovision_missing_container_is_idempotent(tmp_path: Path) -> None:
    backend = FakeBackend()
    registry = RuntimeRegistry(tmp_path / DEFAULT_REGISTRY_FILENAME, node_id=NODE_ID)
    registry.register(RID_A, CONTAINER_A)  # 绑定存在，容器实际已被删
    client, _ = build_client(backend, registry=registry)
    ws = FakeWS()

    await client._handle(ws, operation_envelope({
        "operation_id": "op-dep-gone", "operation_type": "deprovision", "runtime_id": RID_A,
    }))
    final = (await wait_for_executed(client, "op-dep-gone"))[-1]

    assert final["status"] == "succeeded", final
    assert final["details"]["container_removed"] is False
    assert registry.container_for(RID_A) is None  # 陈旧绑定被清掉


async def test_deprovision_volume_confirmation_and_removal(tmp_path: Path) -> None:
    backend = FakeBackend()
    seed_container(backend, CONTAINER_A, RID_A)
    backend.volume_names = {"fa-rt-aaaa-data"}
    registry = RuntimeRegistry(tmp_path / DEFAULT_REGISTRY_FILENAME, node_id=NODE_ID)
    registry.register(RID_A, CONTAINER_A)
    supervisor, _ = build_supervisor(backend, registry=registry)

    with pytest.raises(CommandRejected):
        await supervisor.execute(
            "deprovision",
            params={"deprovision": {"remove_volumes": True}},  # 无 volume_names = 未二次确认
            runtime_id=RID_A,
        )
    with pytest.raises(CommandRejected):
        await supervisor.execute(
            "deprovision",
            params={"deprovision": {"command": "rm -rf /"}},
            runtime_id=RID_A,
        )

    result = await supervisor.execute(
        "deprovision",
        params={"deprovision": {"remove_volumes": True, "volume_names": ["fa-rt-aaaa-data"]}},
        runtime_id=RID_A,
    )

    assert result.ok is True
    assert backend.volume_removals == ["fa-rt-aaaa-data"]
    assert "fa-rt-aaaa-data" not in backend.volume_names
    assert backend.removed == [(CONTAINER_A, True, False)]  # 卷由 /volumes API 单独删
    assert registry.container_for(RID_A) is None


async def test_deprovision_keeps_volumes_by_default(tmp_path: Path) -> None:
    backend = FakeBackend()
    seed_container(backend, CONTAINER_A, RID_A)
    backend.volume_names = {"fa-rt-aaaa-data"}
    registry = RuntimeRegistry(tmp_path / DEFAULT_REGISTRY_FILENAME, node_id=NODE_ID)
    registry.register(RID_A, CONTAINER_A)
    supervisor, _ = build_supervisor(backend, registry=registry)

    result = await supervisor.execute("deprovision", runtime_id=RID_A)

    assert result.ok is True
    assert result.details["remove_volumes"] is False
    assert backend.volume_removals == []
    assert "fa-rt-aaaa-data" in backend.volume_names
    assert backend.removed == [(CONTAINER_A, True, False)]


def test_deprovision_is_in_action_whitelist() -> None:
    from node.supervisor import ALLOWED_ACTIONS

    assert "deprovision" in ALLOWED_ACTIONS


def test_control_client_config_derives_registry_path_from_state_dir(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FA_NODE_STATE_DIR", "/data/node")
    config = NodeClientConfig.from_env()
    assert config.registry_path == os.path.join("/data/node", DEFAULT_REGISTRY_FILENAME)
    # 直接构造（测试/单容器）默认纯内存，不写仓库目录
    assert NodeClientConfig(node_name="n").registry_path == ""


async def test_provision_via_client_writes_registry_file_with_0600(tmp_path: Path) -> None:
    path = tmp_path / DEFAULT_REGISTRY_FILENAME
    backend = FakeBackend()
    client, _ = build_client(backend, registry=RuntimeRegistry(path, node_id=NODE_ID))
    ws = FakeWS()

    await client._handle(ws, operation_envelope({
        "operation_id": "op-prov-mode", "operation_type": "provision", "runtime_id": RID_A,
        "provision": provision_payload(RID_A, CONTAINER_A),
    }))
    final = (await wait_for_executed(client, "op-prov-mode"))[-1]

    assert final["status"] == "succeeded", final
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["runtimes"][RID_A]["container"] == CONTAINER_A
