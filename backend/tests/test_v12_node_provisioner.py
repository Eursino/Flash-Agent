"""v1.2 F1 W2-3：provisioner 阶段编排 / 幂等 / 回滚 / 并发容量（证伪用例）。

覆盖设计 ``docs/design/v1.2/01_node_provisioning.md`` §5.1（阶段事件齐全）、
§5.3（幂等与对账）、§6.1（并发/容量/失败回滚）、§8.2（证伪）；D14（默认不 pull）。

证伪四组（卡完成定义）：
1. **阶段事件齐全**：成功路径阶段序列固定、每条事件有 phase/status/message/at；
2. **失败回滚无残留容器、卷保留**：create/start/health/init 失败 → ``remove_container(
   force=True, remove_volumes=False)``，``volume_names`` 仍在；建卷阶段失败只删本次新建的卷；
3. **重复 provision 幂等**：第二次返回 succeeded 且不重复 create；容器属于别的 runtime/
   镜像不符时拒绝覆盖（LABEL/IMAGE_CONFLICT）；中断后 ``reconcile_required`` 有 manual_commands；
4. **并发/容量**：单 Node 同时 1 个 provisioning（``PROVISION_IN_PROGRESS``）；受管数达
   ``FA_NODE_MAX_RUNTIMES`` → ``PROVISION_CAPACITY_EXCEEDED``（创建前拒绝，零副作用）。

另有：白名单在 provisioner 层 fail-closed（未知键/host 网络/bind mount/Label 串号）、
凭据 0（``FA_ENROLLMENT_TOKEN`` 值不进阶段消息/结果/日志）、控制面接线（Supervisor 白名单 +
ControlClient provision 路由 + 能力声明）。
"""

from __future__ import annotations

import asyncio
import json
from unittest import mock

import httpx
import pytest

import node.provisioner as provisioner_module
from node.backends import BackendUnavailable, NoopBackend
from node.container_spec import (
    CODE_IMAGE_NOT_PRESENT,
    CODE_PARAMS_INVALID,
    CODE_VOLUME_INIT_FAILED,
    CODE_VOLUME_OP_FAILED,
    PULL_POLICY_IF_NOT_PRESENT,
    ContainerSpec,
    ProvisionFailed,
    ProvisionPolicy,
)
from node.control_client import NODE_CAPABILITIES, NodeClientConfig, NodeControlClient
from node.ownership import expected_labels
from node.provisioner import (
    CODE_CAPACITY_EXCEEDED,
    CODE_HEALTH_TIMEOUT,
    CODE_IMAGE_CONFLICT,
    CODE_IN_PROGRESS,
    CODE_LABEL_CONFLICT,
    ERROR_RECONCILE_REQUIRED,
    PHASE_ACCEPTED,
    PHASE_CONTAINER_CREATING,
    PHASE_CONTAINER_STARTING,
    PHASE_FAILED,
    PHASE_HEALTH_CHECKING,
    PHASE_IMAGE_PRESENT,
    PHASE_IMAGE_PULLING,
    PHASE_ONLINE,
    PHASE_ORDER,
    PHASE_RECONCILE_REQUIRED,
    PHASE_VOLUME_INITIALIZING,
    PHASE_VOLUME_PREPARING,
    ProvisionResult,
    Provisioner,
    ProvisionerConfig,
)
from node.supervisor import ALLOWED_ACTIONS, CommandRejected, Supervisor, SupervisorConfig
from shared.protocols.envelope import Envelope, EnvelopeType

IMAGE = "flash-agent-runtime:1.2.0"
OTHER_IMAGE = "flash-agent-runtime:1.1.0"
RUNTIME_ID = "11111111-2222-3333-4444-555555555555"
OTHER_RUNTIME_ID = "99999999-8888-7777-6666-555555555555"
CONTAINER = "fa-runtime-11111111"
NODE_ID = "node-1"
#: 故意放进 payload 的假令牌值：任何输出/日志出现它都算凭据泄漏（证伪 4/凭据 0）。
TOKEN_VALUE = "enroll-token-must-never-leak-4f3c2b1a"


# --------------------------------------------------------------------------- 夹具


def policy(**overrides) -> ProvisionPolicy:
    kwargs = dict(
        allowed_image_prefixes=("flash-agent-runtime",),
        allowed_networks=("flash-agent_default",),
    )
    kwargs.update(overrides)
    return ProvisionPolicy(**kwargs)


def provision_payload(**overrides):
    payload = {
        "container_name": CONTAINER,
        "image": IMAGE,
        "network": "flash-agent_default",
        "labels": expected_labels(NODE_ID, RUNTIME_ID),
        "env": {
            "FA_RUNTIME_ID": RUNTIME_ID,
            "FA_RUNTIME_NAME": "rt-prov",
            "FA_CONSOLE_URL": "http://console:8000",
            "FA_ENROLLMENT_TOKEN": TOKEN_VALUE,
            "FA_RUNTIME_STATE_DIR": "/data",
            "FA_RUNTIME_WORKSPACE": "/workspace",
            "FA_PROVIDER_BASE_URL": "",
            "FA_PROVIDER_MODEL": "",
        },
        "volumes": [
            {"name": "fa-rt-11111111-data", "target": "/data"},
            {"name": "fa-rt-11111111-workspace", "target": "/workspace"},
        ],
        "restart_policy": "unless-stopped",
        "health": {"url": f"http://{CONTAINER}:8080/health", "timeout_seconds": 1},
        "init": {"chown": "10001:10001"},
        "limits": {"memory_bytes": 0, "nano_cpus": 0},
    }
    payload.update(overrides)
    return payload


def _http_404(container: str) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", f"https://docker.test:2376/containers/{container}/json")
    response = httpx.Response(404, json={"message": "no such container"}, request=request)
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        return exc
    raise AssertionError("HTTP 404 未抛出 HTTPStatusError")


class ProbeBackend(NoopBackend):
    """``DockerApiBackend`` 形状的测试替身。

    ``NoopBackend``（W2-2）没有 ``inspect`` —— provisioning 的幂等对账必须能答
    「容器在不在/在跑吗」。这里补 inspect + running 状态，**白名单校验仍走 NoopBackend
    的同源实现**（不绕过 fail-closed）。
    """

    def __init__(self, *, images=None, **kwargs) -> None:
        super().__init__(images=images if images is not None else {IMAGE}, **kwargs)
        self.running: set[str] = set()
        self.removed: list[tuple[str, bool, bool]] = []
        self.init_calls: list[dict] = []
        self.inspect_calls: list[str] = []

    async def start(self, container: str) -> None:
        await super().start(container)
        self.running.add(container)

    async def stop(self, container: str) -> None:
        await super().stop(container)
        self.running.discard(container)

    async def remove_container(
        self, container: str, *, force: bool = False, remove_volumes: bool = False
    ):
        result = await super().remove_container(
            container, force=force, remove_volumes=remove_volumes
        )
        self.running.discard(container)
        self.removed.append((container, force, remove_volumes))
        return result

    async def init_owner(self, image: str, volumes, *, owner: str = "10001:10001",
                         policy=None, container_name=None):  # noqa: ANN001, ANN201
        result = await super().init_owner(
            image, volumes, owner=owner, policy=policy, container_name=container_name
        )
        self.init_calls.append(result)
        return result

    async def inspect(self, container: str) -> dict:
        self.inspect_calls.append(container)
        spec = self.containers.get(container)
        if spec is None:
            raise _http_404(container)
        return {
            "Name": f"/{container}",
            "Config": {"Labels": dict(spec.labels), "Image": spec.image},
            "State": {"Running": container in self.running},
        }


class AlwaysHealthy:
    def __init__(self, ok: bool = True) -> None:
        self.ok = ok
        self.calls: list[str] = []

    async def check(self, url: str, *, timeout_seconds: float = 5.0) -> bool:
        self.calls.append(url)
        return self.ok


class BlockingHealth:
    """第一次健康检查阻塞，用于并发闸用例。"""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def check(self, url: str, *, timeout_seconds: float = 5.0) -> bool:
        self.started.set()
        await self.release.wait()
        return True


def make_provisioner(
    backend=None,
    *,
    health=None,
    policy_=None,
    config=None,
    capacity_source=None,
    node_id=NODE_ID,
):
    backend = backend if backend is not None else ProbeBackend(policy=policy())
    return Provisioner(
        backend,
        node_id=node_id,
        config=config
        or ProvisionerConfig(max_runtimes=3, health_poll_interval=0.01, lock_wait_seconds=0.05),
        policy=policy_ or policy(),
        health_checker=health or AlwaysHealthy(),
        capacity_source=capacity_source,
        sleep=asyncio.sleep,
    )


def phase_names(result: ProvisionResult) -> list[str]:
    return [event.phase for event in result.phases]


def calls(backend, name: str) -> list[tuple]:
    return [call for call in backend.calls if call[0] == name]


# --------------------------------------------------------------------------- 1 阶段事件齐全


async def test_success_phase_sequence_is_fixed_and_complete() -> None:
    backend = ProbeBackend(policy=policy())
    result = await make_provisioner(backend).provision(provision_payload(), runtime_id=RUNTIME_ID)

    assert result.ok is True
    assert phase_names(result) == list(PHASE_ORDER)
    assert result.phases[-1].status == "succeeded"
    assert all(event.message for event in result.phases)
    assert all(event.at.endswith("Z") and "T" in event.at for event in result.phases)


async def test_success_details_report_online_awaiting_registration() -> None:
    result = await make_provisioner(ProbeBackend(policy=policy())).provision(
        provision_payload(), runtime_id=RUNTIME_ID
    )

    assert result.details["container"] == CONTAINER
    assert result.details["image"] == IMAGE
    assert result.details["runtime_id"] == RUNTIME_ID
    assert result.details["awaiting_registration"] is True
    assert result.details["volumes"] == [
        "fa-rt-11111111-data:/data",
        "fa-rt-11111111-workspace:/workspace",
    ]
    assert result.details["idempotent"] is False


async def test_every_design_phase_is_reported_once() -> None:
    result = await make_provisioner(ProbeBackend(policy=policy())).provision(
        provision_payload(), runtime_id=RUNTIME_ID
    )
    names = phase_names(result)
    for phase in PHASE_ORDER:
        assert names.count(phase) == 1, f"{phase} 应恰好上报一次: {names}"
    assert PHASE_FAILED not in names
    assert PHASE_RECONCILE_REQUIRED not in names


async def test_default_never_policy_does_not_pull() -> None:
    backend = ProbeBackend(policy=policy())
    result = await make_provisioner(backend).provision(provision_payload(), runtime_id=RUNTIME_ID)

    pull_calls = calls(backend, "pull_image")
    assert len(pull_calls) == 1
    assert pull_calls[0][2]["policy"] == "Never"
    assert result.details["pulled"] is False
    assert PHASE_IMAGE_PULLING not in phase_names(result)


async def test_pull_is_optional_when_image_missing_and_policy_allows() -> None:
    pull_policy = policy(pull_policy=PULL_POLICY_IF_NOT_PRESENT)
    backend = ProbeBackend(policy=pull_policy, images=set())
    result = await make_provisioner(backend, policy_=pull_policy).provision(
        provision_payload(), runtime_id=RUNTIME_ID
    )

    assert result.ok is True
    assert result.details["pulled"] is True
    assert PHASE_IMAGE_PULLING in phase_names(result)
    assert phase_names(result).index(PHASE_IMAGE_PULLING) < phase_names(result).index(
        PHASE_VOLUME_PREPARING
    )


async def test_missing_local_image_fails_before_any_container_write() -> None:
    backend = ProbeBackend(policy=policy(), images=set())
    result = await make_provisioner(backend).provision(provision_payload(), runtime_id=RUNTIME_ID)

    assert result.ok is False
    assert result.error == CODE_IMAGE_NOT_PRESENT
    assert PHASE_CONTAINER_CREATING not in phase_names(result)
    assert calls(backend, "create_container") == []
    assert calls(backend, "start") == []


async def test_volume_preparing_is_idempotent_for_existing_volumes() -> None:
    backend = ProbeBackend(policy=policy())
    backend.volume_names.update({"fa-rt-11111111-data", "fa-rt-11111111-workspace"})
    result = await make_provisioner(backend).provision(provision_payload(), runtime_id=RUNTIME_ID)

    assert result.ok is True
    assert calls(backend, "remove_volume") == []
    assert {"fa-rt-11111111-data", "fa-rt-11111111-workspace"} <= backend.volume_names
    created = [call for call in calls(backend, "ensure_volume")]
    assert len(created) == 2


async def test_init_owner_runs_once_with_node_generated_command() -> None:
    backend = ProbeBackend(policy=policy())
    result = await make_provisioner(backend).provision(provision_payload(), runtime_id=RUNTIME_ID)

    assert result.ok is True
    assert len(backend.init_calls) == 1
    init_args = calls(backend, "init_owner")[0][2]
    assert init_args["cmd"] == ["chown", "-R", "10001:10001", "/data", "/workspace"]
    assert init_args["targets"] == ["/data", "/workspace"]


async def test_init_owner_cannot_smuggle_console_commands() -> None:
    backend = ProbeBackend(policy=policy())
    payload = provision_payload(init={"chown": "10001:10001", "command": "rm -rf /"})
    result = await make_provisioner(backend).provision(payload, runtime_id=RUNTIME_ID)

    assert result.ok is False
    assert result.error == CODE_PARAMS_INVALID
    assert backend.calls == []


async def test_no_volumes_skips_volume_stages() -> None:
    backend = ProbeBackend(policy=policy())
    payload = provision_payload(volumes=[], init=None)
    result = await make_provisioner(backend).provision(payload, runtime_id=RUNTIME_ID)

    assert result.ok is True
    statuses = {event.phase: event.status for event in result.phases}
    assert statuses[PHASE_VOLUME_PREPARING] == "skipped"
    assert statuses[PHASE_VOLUME_INITIALIZING] == "skipped"
    assert calls(backend, "init_owner") == []
    assert result.details["init_owner"] is None


async def test_health_checking_reported_before_online() -> None:
    result = await make_provisioner(ProbeBackend(policy=policy())).provision(
        provision_payload(), runtime_id=RUNTIME_ID
    )
    names = phase_names(result)
    assert names.index(PHASE_HEALTH_CHECKING) == names.index(PHASE_ONLINE) - 1


async def test_stage_messages_and_result_never_leak_enrollment_token() -> None:
    backend = ProbeBackend(policy=policy())
    with mock.patch.object(provisioner_module.logger, "info") as info:
        result = await make_provisioner(backend).provision(
            provision_payload(), runtime_id=RUNTIME_ID
        )

    rendered = json.dumps(result.as_dict(), ensure_ascii=False)
    assert TOKEN_VALUE not in rendered
    assert "FA_ENROLLMENT_TOKEN=" not in rendered
    logged = " ".join(str(call) for call in info.call_args_list)
    assert TOKEN_VALUE not in logged
    # 阶段消息只允许出现「env 键名」这类公开配置名，绝不允许出现键值对形态
    messages = " ".join(e.message for e in result.phases)
    assert TOKEN_VALUE not in messages
    assert "FA_ENROLLMENT_TOKEN=" not in messages


# --------------------------------------------------------------------------- 2 幂等对账


async def test_repeat_provision_is_idempotent_success() -> None:
    backend = ProbeBackend(policy=policy())
    provisioner = make_provisioner(backend)

    first = await provisioner.provision(provision_payload(), runtime_id=RUNTIME_ID)
    second = await provisioner.provision(provision_payload(), runtime_id=RUNTIME_ID)

    assert first.ok and second.ok
    assert second.details["idempotent"] is True
    assert second.details["replayed"] is True
    assert len(calls(backend, "create_container")) == 1
    assert calls(backend, "remove_container") == []
    assert phase_names(second) == list(PHASE_ORDER)
    assert second.phases[-1].status == "succeeded"


async def test_idempotent_replay_marks_intermediate_stages_skipped() -> None:
    backend = ProbeBackend(policy=policy())
    provisioner = make_provisioner(backend)
    await provisioner.provision(provision_payload(), runtime_id=RUNTIME_ID)

    second = await provisioner.provision(provision_payload(), runtime_id=RUNTIME_ID)
    statuses = {event.phase: event.status for event in second.phases}
    for skipped in (
        PHASE_IMAGE_PRESENT,
        PHASE_VOLUME_PREPARING,
        PHASE_VOLUME_INITIALIZING,
        PHASE_CONTAINER_CREATING,
        PHASE_CONTAINER_STARTING,
        PHASE_HEALTH_CHECKING,
    ):
        assert statuses[skipped] == "skipped"


async def test_existing_stopped_container_takes_recovery_path() -> None:
    backend = ProbeBackend(policy=policy())
    provisioner = make_provisioner(backend)
    await provisioner.provision(provision_payload(), runtime_id=RUNTIME_ID)
    await backend.stop(CONTAINER)  # 模拟中断后容器已停

    recovered = await provisioner.provision(provision_payload(), runtime_id=RUNTIME_ID)

    assert recovered.ok is True
    assert recovered.details["recovered"] is True
    assert len(calls(backend, "create_container")) == 1  # 不重建
    assert len(calls(backend, "start")) == 2  # 首次 + 恢复
    assert CONTAINER in backend.running


async def test_label_conflict_is_rejected_without_mutating_container() -> None:
    backend = ProbeBackend(policy=policy())
    backend.containers[CONTAINER] = ContainerSpec(
        container_name=CONTAINER,
        image=IMAGE,
        network="flash-agent_default",
        labels=expected_labels(NODE_ID, OTHER_RUNTIME_ID),
        env={},
        volumes=(),
    )
    result = await make_provisioner(backend).provision(provision_payload(), runtime_id=RUNTIME_ID)

    assert result.ok is False
    assert result.error == CODE_LABEL_CONFLICT
    assert result.details.get("requires_reconcile") is not True
    assert backend.containers[CONTAINER].labels["com.flashagent.runtime_id"] == OTHER_RUNTIME_ID
    assert calls(backend, "remove_container") == []
    assert calls(backend, "start") == []


async def test_image_conflict_is_rejected_without_replacing_container() -> None:
    backend = ProbeBackend(policy=policy(), images={IMAGE, OTHER_IMAGE})
    backend.containers[CONTAINER] = ContainerSpec(
        container_name=CONTAINER,
        image=OTHER_IMAGE,
        network="flash-agent_default",
        labels=expected_labels(NODE_ID, RUNTIME_ID),
        env={},
        volumes=(),
    )
    result = await make_provisioner(backend).provision(provision_payload(), runtime_id=RUNTIME_ID)

    assert result.ok is False
    assert result.error == CODE_IMAGE_CONFLICT
    assert backend.containers[CONTAINER].image == OTHER_IMAGE
    assert calls(backend, "remove_container") == []


async def test_interrupted_state_has_explicit_reconcile_manual_exit() -> None:
    class UnreachableInspect(ProbeBackend):
        async def inspect(self, container: str):  # noqa: ANN201
            raise BackendUnavailable("docker api 不可达")

    result = await make_provisioner(UnreachableInspect(policy=policy())).provision(
        provision_payload(), runtime_id=RUNTIME_ID
    )

    assert result.ok is False
    assert result.error == ERROR_RECONCILE_REQUIRED
    assert result.details["requires_reconcile"] is True
    assert result.details["container"] == CONTAINER
    assert result.details["manual_commands"]
    assert any(f"docker inspect {CONTAINER}" in cmd for cmd in result.details["manual_commands"])
    assert phase_names(result)[-1] == PHASE_RECONCILE_REQUIRED


async def test_reconcile_required_does_not_create_anything() -> None:
    class UnreachableInspect(ProbeBackend):
        async def inspect(self, container: str):  # noqa: ANN201
            raise BackendUnavailable("docker api 不可达")

    backend = UnreachableInspect(policy=policy())
    result = await make_provisioner(backend).provision(provision_payload(), runtime_id=RUNTIME_ID)

    assert result.error == ERROR_RECONCILE_REQUIRED
    assert backend.containers == {}
    assert calls(backend, "create_container") == []
    assert calls(backend, "ensure_volume") == []


# --------------------------------------------------------------------------- 3 失败回滚


async def test_create_failure_leaves_no_container_and_keeps_volumes() -> None:
    backend = ProbeBackend(policy=policy(), fail_create=True)
    result = await make_provisioner(backend).provision(provision_payload(), runtime_id=RUNTIME_ID)

    assert result.ok is False
    assert result.error == "PROVISION_CREATE_FAILED"
    assert backend.containers == {}
    assert {"fa-rt-11111111-data", "fa-rt-11111111-workspace"} <= backend.volume_names
    assert result.details["volumes_retained"] is True
    assert result.details["stage"] == PHASE_CONTAINER_CREATING


async def test_health_timeout_removes_container_and_keeps_volumes() -> None:
    backend = ProbeBackend(policy=policy())
    result = await make_provisioner(backend, health=AlwaysHealthy(ok=False)).provision(
        provision_payload(), runtime_id=RUNTIME_ID
    )

    assert result.ok is False
    assert result.error == CODE_HEALTH_TIMEOUT
    assert backend.containers == {}
    assert backend.removed == [(CONTAINER, True, False)]  # force=True, remove_volumes=False
    assert {"fa-rt-11111111-data", "fa-rt-11111111-workspace"} <= backend.volume_names
    assert result.details["rolled_back"] is True
    assert result.details["container_removed"] is True
    assert PHASE_FAILED in phase_names(result)


async def test_health_failure_then_retry_succeeds() -> None:
    backend = ProbeBackend(policy=policy())
    failed = await make_provisioner(backend, health=AlwaysHealthy(ok=False)).provision(
        provision_payload(), runtime_id=RUNTIME_ID
    )
    assert failed.ok is False

    retried = await make_provisioner(backend, health=AlwaysHealthy()).provision(
        provision_payload(), runtime_id=RUNTIME_ID
    )
    assert retried.ok is True
    assert retried.details["idempotent"] is False
    assert len(calls(backend, "create_container")) == 2  # 第一次被回滚后重建


async def test_init_owner_failure_keeps_volumes_without_container() -> None:
    backend = ProbeBackend(policy=policy(), fail_init_owner=True)
    result = await make_provisioner(backend).provision(provision_payload(), runtime_id=RUNTIME_ID)

    assert result.ok is False
    assert result.error == CODE_VOLUME_INIT_FAILED
    assert result.details["stage"] == PHASE_VOLUME_INITIALIZING
    assert backend.containers == {}
    assert {"fa-rt-11111111-data", "fa-rt-11111111-workspace"} <= backend.volume_names
    assert calls(backend, "create_container") == []


async def test_volume_stage_failure_removes_only_volumes_created_in_this_run() -> None:
    class FailSecondVolume(ProbeBackend):
        async def ensure_volume(self, name: str, *, policy=None):  # noqa: ANN001, ANN201
            if name.endswith("-workspace"):
                raise ProvisionFailed(CODE_VOLUME_OP_FAILED, "模拟建卷失败")
            return await super().ensure_volume(name, policy=policy)

    backend = FailSecondVolume(policy=policy())
    result = await make_provisioner(backend).provision(provision_payload(), runtime_id=RUNTIME_ID)

    assert result.ok is False
    assert result.error == CODE_VOLUME_OP_FAILED
    assert result.details["stage"] == PHASE_VOLUME_PREPARING
    assert result.details["volumes_retained"] is False
    assert "fa-rt-11111111-data" not in backend.volume_names  # 本次新建的卷已删
    assert backend.containers == {}


async def test_start_failure_rolls_back_created_container() -> None:
    backend = ProbeBackend(policy=policy(), fail_restart=True)
    result = await make_provisioner(backend).provision(provision_payload(), runtime_id=RUNTIME_ID)

    assert result.ok is False
    assert backend.containers == {}
    assert backend.removed == [(CONTAINER, True, False)]
    assert result.details["rolled_back"] is True
    assert {"fa-rt-11111111-data", "fa-rt-11111111-workspace"} <= backend.volume_names


async def test_rollback_failure_escalates_to_reconcile_required() -> None:
    class RemoveBroken(ProbeBackend):
        async def remove_container(self, container: str, *, force: bool = False,
                                   remove_volumes: bool = False):  # noqa: ANN201
            raise ProvisionFailed("CONTAINER_REMOVE_FAILED", "模拟删容器失败")

    backend = RemoveBroken(policy=policy(), fail_restart=True)
    result = await make_provisioner(backend).provision(provision_payload(), runtime_id=RUNTIME_ID)

    assert result.ok is False
    assert result.error == ERROR_RECONCILE_REQUIRED
    assert result.details["requires_reconcile"] is True
    assert any("docker rm -f" in cmd for cmd in result.details["manual_commands"])
    assert phase_names(result)[-1] == PHASE_RECONCILE_REQUIRED


async def test_failed_result_never_reports_success_phase() -> None:
    backend = ProbeBackend(policy=policy(), fail_create=True)
    result = await make_provisioner(backend).provision(provision_payload(), runtime_id=RUNTIME_ID)

    assert result.ok is False
    assert PHASE_ONLINE not in phase_names(result)
    assert result.phases[-1].status == "failed"


# --------------------------------------------------------------------------- 4 并发 / 容量


async def test_capacity_exceeded_rejects_before_creating_anything() -> None:
    backend = ProbeBackend(policy=policy())
    provisioner = make_provisioner(
        backend,
        config=ProvisionerConfig(max_runtimes=2, health_poll_interval=0.01, lock_wait_seconds=0.05),
        capacity_source=lambda: 2,
    )
    result = await provisioner.provision(provision_payload(), runtime_id=RUNTIME_ID)

    assert result.ok is False
    assert result.error == CODE_CAPACITY_EXCEEDED
    assert result.details["managed_runtimes"] == 2
    assert result.details["max_runtimes"] == 2
    assert calls(backend, "ensure_volume") == []
    assert calls(backend, "create_container") == []
    assert phase_names(result) == [PHASE_ACCEPTED, PHASE_FAILED]


async def test_capacity_counts_managed_containers_from_backend() -> None:
    backend = ProbeBackend(policy=policy())
    for index in range(3):
        name = f"fa-runtime-0000000{index}"
        backend.containers[name] = ContainerSpec(
            container_name=name,
            image=IMAGE,
            network="flash-agent_default",
            labels=expected_labels(NODE_ID, f"rt-{index}"),
            env={},
            volumes=(),
        )
    result = await make_provisioner(backend).provision(provision_payload(), runtime_id=RUNTIME_ID)

    assert result.error == CODE_CAPACITY_EXCEEDED
    assert calls(backend, "list_managed_containers")
    assert calls(backend, "create_container") == []


async def test_capacity_ignores_container_of_same_runtime() -> None:
    backend = ProbeBackend(policy=policy())
    for index, runtime in enumerate((f"rt-{0}", f"rt-{1}", RUNTIME_ID)):
        name = f"fa-runtime-0000000{index}"
        backend.containers[name] = ContainerSpec(
            container_name=name,
            image=IMAGE,
            network="flash-agent_default",
            labels=expected_labels(NODE_ID, runtime),
            env={},
            volumes=(),
        )
    result = await make_provisioner(backend).provision(provision_payload(), runtime_id=RUNTIME_ID)

    assert result.ok is True  # 同 runtime 的既有容器不占新容量


async def test_concurrent_provision_is_rejected_with_in_progress() -> None:
    backend = ProbeBackend(policy=policy())
    health = BlockingHealth()
    provisioner = make_provisioner(backend, health=health)

    first = asyncio.create_task(provisioner.provision(provision_payload(), runtime_id=RUNTIME_ID))
    await asyncio.wait_for(health.started.wait(), timeout=5)
    assert provisioner.busy is True
    created_before = len(calls(backend, "create_container"))

    second = await provisioner.provision(provision_payload(), runtime_id=RUNTIME_ID)
    assert second.ok is False
    assert second.error == CODE_IN_PROGRESS
    assert len(calls(backend, "create_container")) == created_before  # 第二个请求零副作用

    health.release.set()
    assert (await first).ok is True
    assert provisioner.busy is False


async def test_lock_is_released_after_failure() -> None:
    backend = ProbeBackend(policy=policy(), fail_create=True)
    provisioner = make_provisioner(backend)
    first = await provisioner.provision(provision_payload(), runtime_id=RUNTIME_ID)
    assert first.ok is False
    assert provisioner.busy is False

    backend.fail_create = False
    second = await provisioner.provision(provision_payload(), runtime_id=RUNTIME_ID)
    assert second.ok is True


def test_max_runtimes_config_from_env() -> None:
    assert ProvisionerConfig.from_env({}).max_runtimes == 3
    assert ProvisionerConfig.from_env({"FA_NODE_MAX_RUNTIMES": "5"}).max_runtimes == 5
    assert ProvisionerConfig.from_env({"FA_NODE_MAX_RUNTIMES": "0"}).max_runtimes == 0
    with pytest.raises(ValueError):
        ProvisionerConfig.from_env({"FA_NODE_MAX_RUNTIMES": "many"})


# --------------------------------------------------------------------------- 5 白名单 fail-closed


async def test_unknown_provision_key_is_rejected_with_zero_backend_calls() -> None:
    backend = ProbeBackend(policy=policy())
    payload = provision_payload(privileged=True)
    result = await make_provisioner(backend).provision(payload, runtime_id=RUNTIME_ID)

    assert result.ok is False
    assert result.error == CODE_PARAMS_INVALID
    assert backend.calls == []


async def test_host_network_is_rejected_before_backend() -> None:
    backend = ProbeBackend(policy=policy())
    result = await make_provisioner(backend).provision(
        provision_payload(network="host"), runtime_id=RUNTIME_ID
    )
    assert result.error == "PROVISION_NETWORK_NOT_ALLOWED"
    assert backend.calls == []


async def test_labels_for_other_runtime_are_rejected_before_backend() -> None:
    backend = ProbeBackend(policy=policy())
    payload = provision_payload(labels=expected_labels(NODE_ID, OTHER_RUNTIME_ID))
    result = await make_provisioner(backend).provision(payload, runtime_id=RUNTIME_ID)
    assert result.error == CODE_PARAMS_INVALID
    assert backend.calls == []


async def test_bind_mount_is_rejected() -> None:
    backend = ProbeBackend(policy=policy())
    payload = provision_payload(volumes=[{"name": "/host/data", "target": "/data"}])
    result = await make_provisioner(backend).provision(payload, runtime_id=RUNTIME_ID)
    assert result.error == CODE_PARAMS_INVALID
    assert backend.calls == []


async def test_runtime_id_is_required() -> None:
    backend = ProbeBackend(policy=policy())
    result = await make_provisioner(backend).provision(provision_payload(), runtime_id="")
    assert result.error == CODE_PARAMS_INVALID
    assert backend.calls == []


async def test_health_url_scheme_is_validated() -> None:
    backend = ProbeBackend(policy=policy())
    payload = provision_payload(health={"url": "file:///etc/passwd", "timeout_seconds": 2})
    result = await make_provisioner(backend).provision(payload, runtime_id=RUNTIME_ID)
    assert result.error == CODE_PARAMS_INVALID
    assert backend.calls == []


async def test_health_timeout_bounds_are_enforced() -> None:
    backend = ProbeBackend(policy=policy())
    payload = provision_payload(health={"url": f"http://{CONTAINER}:8080/health",
                                       "timeout_seconds": 9999})
    result = await make_provisioner(backend).provision(payload, runtime_id=RUNTIME_ID)
    assert result.error == CODE_PARAMS_INVALID


async def test_health_url_defaults_to_container_dns() -> None:
    backend = ProbeBackend(policy=policy())
    payload = provision_payload()
    payload.pop("health")
    result = await make_provisioner(backend).provision(payload, runtime_id=RUNTIME_ID)

    assert result.ok is True
    assert result.details["health_url"] == f"http://{CONTAINER}:8080/health"


# --------------------------------------------------------------------------- 6 控制面接线


def build_supervisor(backend) -> Supervisor:
    return Supervisor(
        SupervisorConfig(
            node_id=NODE_ID,
            container="flash-agent-runtime",
            health_url="http://runtime/health",
            drain_seconds=0,
            health_poll_interval=0.01,
        ),
        backend,
        health_checker=AlwaysHealthy(),
    )


async def test_supervisor_whitelists_provision_but_does_not_execute_it() -> None:
    supervisor = build_supervisor(ProbeBackend(policy=policy()))
    assert "provision" in ALLOWED_ACTIONS
    supervisor._validate("provision", {"provision": provision_payload(), "runtime_id": RUNTIME_ID})
    with pytest.raises(CommandRejected):
        supervisor._validate("provision", {"runtime_id": RUNTIME_ID})
    with pytest.raises(CommandRejected):
        await supervisor.execute(
            "provision", params={"provision": provision_payload(), "runtime_id": RUNTIME_ID}
        )


def test_supervisor_rejects_top_level_image_for_provision() -> None:
    supervisor = build_supervisor(ProbeBackend(policy=policy()))
    with pytest.raises(CommandRejected):
        supervisor._validate(
            "provision", {"provision": provision_payload(), "runtime_id": RUNTIME_ID,
                          "image": IMAGE}
        )


def test_node_declares_container_provision_capability() -> None:
    assert "container_provision" in NODE_CAPABILITIES
    assert "docker_api" in NODE_CAPABILITIES


def build_client(backend, *, health=None):
    supervisor = build_supervisor(backend)
    if health is not None:
        supervisor.health_checker = health
    client = NodeControlClient(
        NodeClientConfig(node_name=NODE_ID, allowed_runtime_ids={RUNTIME_ID}),
        supervisor=supervisor,
        backend=backend,
    )
    client.node_id = NODE_ID
    return client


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


async def wait_for_progress(ws: FakeWS, phase: str, timeout: float = 5.0) -> dict:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        for payload in ws.progress():
            if payload.get("phase") == phase:
                return payload
        await asyncio.sleep(0.01)
    raise AssertionError(f"等待阶段 {phase} 超时，已收到: {[p.get('phase') for p in ws.progress()]}")


async def wait_for_executed(client: NodeControlClient, operation_id: str,
                            timeout: float = 5.0) -> list[dict]:
    """等 ``_execute`` 收尾（``executed`` 在最终事件发送后才落盘）。"""
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if operation_id in client.executed:
            return client.executed[operation_id]
        await asyncio.sleep(0.01)
    raise AssertionError(f"等待 operation {operation_id} 收尾超时")


async def test_control_client_routes_provision_and_reports_every_phase() -> None:
    backend = ProbeBackend(policy=policy())
    client = build_client(backend)
    ws = FakeWS()
    payload = {
        "operation_id": "op-prov-1",
        "operation_type": "provision",
        "runtime_id": RUNTIME_ID,
        "reason": "provision via console",
        "provision": provision_payload(),
    }

    await client._handle(ws, operation_envelope(payload))
    final = await wait_for_progress(ws, "completed")

    assert final["status"] == "succeeded"
    phases = [p["phase"] for p in ws.progress()]
    for phase in PHASE_ORDER:
        assert phase in phases, f"缺少阶段事件 {phase}: {phases}"
    assert phases[-1] == "completed"
    assert client.executed_count == 1
    # 幂等重放：同一 operation_id 再下发 → 不重复执行，只回放既有阶段
    await asyncio.sleep(0.05)
    created_before = len(calls(backend, "create_container"))
    await client._handle(ws, operation_envelope(payload, message_id="msg-2"))
    await asyncio.sleep(0.05)
    assert len(calls(backend, "create_container")) == created_before
    assert client.executed_count == 1


async def test_control_client_precheck_rejects_invalid_provision_payload() -> None:
    client = build_client(ProbeBackend(policy=policy()))
    good = client._precheck(
        "provision", RUNTIME_ID, {"provision": provision_payload(), "runtime_id": RUNTIME_ID}
    )
    assert good is None

    bad = client._precheck(
        "provision",
        RUNTIME_ID,
        {"provision": provision_payload(privileged=True), "runtime_id": RUNTIME_ID},
    )
    assert bad is not None
    assert bad["code"] == "COMMAND_REJECTED"
    assert "PROVISION_PARAMS_INVALID" in bad["message"]


async def test_control_client_provision_failure_reports_failed_terminal_event() -> None:
    backend = ProbeBackend(policy=policy(), fail_create=True)
    client = build_client(backend)
    ws = FakeWS()
    payload = {
        "operation_id": "op-prov-fail",
        "operation_type": "provision",
        "runtime_id": RUNTIME_ID,
        "provision": provision_payload(),
    }

    await client._handle(ws, operation_envelope(payload))
    entries = await wait_for_executed(client, "op-prov-fail")
    final = entries[-1]

    assert final["phase"] == "failed"
    assert final["status"] == "failed"
    assert final["message"] == "PROVISION_CREATE_FAILED"
    assert backend.containers == {}


async def test_control_client_progress_never_contains_enrollment_token() -> None:
    backend = ProbeBackend(policy=policy())
    client = build_client(backend)
    ws = FakeWS()
    payload = {
        "operation_id": "op-prov-secret",
        "operation_type": "provision",
        "runtime_id": RUNTIME_ID,
        "provision": provision_payload(),
    }

    await client._handle(ws, operation_envelope(payload))
    await wait_for_progress(ws, "completed")
    wire = json.dumps([envelope.model_dump(mode="json") for envelope in ws.sent], ensure_ascii=False)
    assert TOKEN_VALUE not in wire


async def test_control_client_provision_capacity_exceeded_terminal_event() -> None:
    backend = ProbeBackend(policy=policy())
    client = build_client(backend)
    client.provisioner.config.max_runtimes = 0
    ws = FakeWS()
    payload = {
        "operation_id": "op-prov-cap",
        "operation_type": "provision",
        "runtime_id": RUNTIME_ID,
        "provision": provision_payload(),
    }

    await client._handle(ws, operation_envelope(payload))
    final = (await wait_for_executed(client, "op-prov-cap"))[-1]

    assert final["message"] == CODE_CAPACITY_EXCEEDED
    assert calls(backend, "create_container") == []


async def test_control_client_reconcile_required_is_not_reported_as_failed() -> None:
    class Unreachable(ProbeBackend):
        async def inspect(self, container: str):  # noqa: ANN201
            raise BackendUnavailable("docker api 不可达")

    client = build_client(Unreachable(policy=policy()))
    ws = FakeWS()
    payload = {
        "operation_id": "op-prov-unknown",
        "operation_type": "provision",
        "runtime_id": RUNTIME_ID,
        "provision": provision_payload(),
    }

    await client._handle(ws, operation_envelope(payload))
    final = (await wait_for_executed(client, "op-prov-unknown"))[-1]
    assert final["phase"] == "reconcile_required"
    assert final["status"] == "reconcile_required"
    reported = [p["phase"] for p in client.executed["op-prov-unknown"]]
    assert reported.count("reconcile_required") >= 1
