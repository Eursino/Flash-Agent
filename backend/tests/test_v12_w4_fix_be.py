"""v1.2 W4-FIX（A 类后端）：P2-1 人工出口 / P2-2 容量死锁 / P3-3 错误码 证伪用例。

来源：``docs/test_report_v12_integration.md`` §P2-1（失败/被拒无人可自助出口）、
§P2-2（Exited 备份容器占用容量 + 无容器 Runtime 无法释放 = provision 死锁）、
§P3-3（``operation.error_code=COMMAND_REJECTED`` 冲掉节点侧具体码）。

设计口径：``docs/design/v1.2/01_node_provisioning.md`` §4.7（回退与人工命令）/
§5.1（失败终态附错误码）/§5.4（错误码表）/§7（旧 Node 兼容）。

每组用例都是「基线红 → 修复绿」的证伪：

1. **P2-1**：真实失败路径（镜像白名单拒绝 / 镜像不存在 / 健康检查超时 / deprovision
   归属校验失败）的 ``operation.result_json.manual_fallback`` 必须非空；基线为 ``null``；
2. **P2-2a**：Node 容量统计不再把 ``-bak16`` 这类 Exited 备份容器算成受管 Runtime；
3. **P2-2b**：没有可寻址容器的 Runtime 执行 deprovision 按幂等成功收敛（**不删任何容器**），
   有主容器时归属校验仍然 fail-closed；
4. **P3-3**：``operation.error_code`` 保留节点原始码，且原始消息不丢。

旧 Node 降级行为（NACK → ``NODE_PROVISION_UNSUPPORTED``）由
``tests/test_v12_w27_protocol_payload.py`` 继续覆盖，本卡明确不回退它。
"""

from __future__ import annotations

import json

from console.control.handlers import _handle_operation_progress
from console.control.plane import ControlPlane
from console.db.base import begin_immediate
from console.db.models import Operation
from node.control_client import NodeClientConfig, NodeControlClient
from node.runtime_registry import DEFAULT_REGISTRY_FILENAME, RuntimeRegistry
from node.supervisor import CODE_RUNTIME_NOT_MANAGED
from shared.protocols import enrollment as enrollment_protocol
from shared.protocols.envelope import EnvelopeType, make_envelope
import tests.test_v12_node_provisioner as prov_tests
import tests.test_v12_w24_runtime_registry as w24
import tests.test_v12_w25_console_provision as w25
import tests.test_v12_w27_protocol_payload as w27
from node.provisioner import CODE_CAPACITY_EXCEEDED, ProvisionerConfig


def _calls(backend, name: str) -> list[tuple]:
    return [call for call in backend.calls if call[0] == name]


NODE_ID = w24.NODE_ID
RID_A = w24.RID_A
RID_B = w24.RID_B
RID_C = w24.RID_C
CONTAINER_A = w24.CONTAINER_A
CONTAINER_LEGACY = "fa-runtime-legacy"


# ---------------------------------------------------------------------------
# P2-1 + P3-3：provision 失败（镜像白名单拒绝）→ 原始码 + 人工出口
# ---------------------------------------------------------------------------
def test_provision_image_rejected_keeps_node_code_and_manual_endpoint(app) -> None:
    node_id = w27.make_node(app)
    runtime_id = w27.make_runtime(app, node_id=node_id)
    operation_id = w27.add_operation(app, runtime_id=runtime_id, node_id=node_id)

    w27.apply_rejection(
        app, operation_id, node_id,
        error_code="COMMAND_REJECTED",
        message=(
            "PROVISION_IMAGE_REJECTED: 未配置 FA_NODE_ALLOWED_IMAGE_PREFIXES"
            "（空 = 拒绝所有 provisioning）"
        ),
    )

    operation = w27.get_operation(app, operation_id)
    assert operation.status == "failed"
    # P3-3：节点原始码不许被壳码 COMMAND_REJECTED 冲掉
    assert operation.error_code == "PROVISION_IMAGE_REJECTED"
    assert "未配置 FA_NODE_ALLOWED_IMAGE_PREFIXES" in (operation.error_message or "")

    # P2-1：失败结果必须带结构化人工出口（基线 result_json=None）
    fallback = json.loads(operation.result_json)["manual_fallback"]
    assert set(fallback) == {"code", "operation_type", "endpoint", "message", "command"}
    assert fallback["code"] == "PROVISION_IMAGE_REJECTED"
    assert fallback["operation_type"] == "provision"
    assert fallback["endpoint"] == f"/api/v1/runtimes/{runtime_id}/enrollment"
    # 部署命令需要一次性注册令牌：必须由 enrollment 端点现签，不能内联
    assert fallback["command"] == ""
    assert fallback["endpoint"] in fallback["message"]
    assert "docker run" in fallback["message"]


def test_provision_ack_rejection_without_specific_code_keeps_shell_code(app) -> None:
    """节点消息里没有更具体码时不造码：仍保留 COMMAND_REJECTED，但同样给人工出口。"""
    node_id = w27.make_node(app)
    runtime_id = w27.make_runtime(app, node_id=node_id)
    operation_id = w27.add_operation(app, runtime_id=runtime_id, node_id=node_id)

    w27.apply_rejection(app, operation_id, node_id,
                        error_code="COMMAND_REJECTED", message="Node 拒绝执行：未知原因")

    operation = w27.get_operation(app, operation_id)
    assert operation.error_code == "COMMAND_REJECTED"
    fallback = json.loads(operation.result_json)["manual_fallback"]
    assert fallback["code"] == "COMMAND_REJECTED"
    assert fallback["endpoint"].endswith(f"/{runtime_id}/enrollment")


# ---------------------------------------------------------------------------
# P2-1：deprovision 被拒 → 真实人工清理命令（与自动路径同源）
# ---------------------------------------------------------------------------
def test_deprovision_rejected_gives_real_cleanup_command(app) -> None:
    node_id = w27.make_node(app)
    runtime_id = w27.make_runtime(app, node_id=node_id, status="revoked")
    state_volume, _workspace = enrollment_protocol.runtime_volume_names(runtime_id)
    operation_id = w27.add_operation(
        app, runtime_id=runtime_id, node_id=node_id, operation_type="deprovision",
        request={"deprovision": {"remove_volumes": True, "volume_names": [state_volume]}},
    )

    w27.apply_rejection(
        app, operation_id, node_id, error_code="COMMAND_REJECTED",
        message=(
            "归属校验失败: 容器属于 Runtime c4843ff3，不是目标 " + runtime_id
        ),
    )

    operation = w27.get_operation(app, operation_id)
    assert operation.status == "failed"
    assert operation.error_code == "COMMAND_REJECTED"
    fallback = json.loads(operation.result_json)["manual_fallback"]
    assert fallback["operation_type"] == "deprovision"
    container = enrollment_protocol.runtime_container_name(runtime_id)
    assert fallback["command"].splitlines()[0] == f"docker rm -f {container}"
    assert state_volume in fallback["command"]  # 显式删卷确认必须带进人工命令
    assert "归属校验失败" in fallback["message"]


# ---------------------------------------------------------------------------
# P2-1 + P3-3：进度路径失败（Node 先 ACK 后回 failed）同样要有原始码 + 人工出口
# ---------------------------------------------------------------------------
def test_provision_progress_failure_writes_manual_fallback(app) -> None:
    node_id = w27.make_node(app)
    runtime_id = w27.make_runtime(app, node_id=node_id)
    operation_id = w27.add_operation(
        app, runtime_id=runtime_id, node_id=node_id, status="accepted",
    )
    container = enrollment_protocol.runtime_container_name(runtime_id)
    envelope = make_envelope(
        EnvelopeType.OPERATION_PROGRESS,
        payload={
            "operation_id": operation_id,
            "runtime_id": runtime_id,
            "phase": "health_checking",
            "status": "failed",
            "message": "PROVISION_HEALTH_TIMEOUT: 120s 未通过健康检查",
            "details": {
                "runtime_id": runtime_id,
                "container": container,
                "stage": "health_checking",
                "error_code": "PROVISION_HEALTH_TIMEOUT",
            },
        },
        node_id=node_id, correlation_id=operation_id,
    )
    with app.state.session_factory() as db:
        begin_immediate(db)
        _handle_operation_progress(
            db, device_type="node", device_id=node_id, envelope=envelope,
            settings=app.state.settings,
        )
        db.commit()

    operation = w27.get_operation(app, operation_id)
    assert operation.status == "failed"
    assert operation.error_code == "PROVISION_HEALTH_TIMEOUT"
    result = json.loads(operation.result_json)
    assert result["container"] == container  # Node 的对账信息不被人工出口覆盖
    fallback = result["manual_fallback"]
    assert fallback["code"] == "PROVISION_HEALTH_TIMEOUT"
    assert fallback["endpoint"] == f"/api/v1/runtimes/{runtime_id}/enrollment"


# ---------------------------------------------------------------------------
# P2-1：控制面拒绝下发脏段（params_rejected）同样落人工出口
# ---------------------------------------------------------------------------
def test_params_rejected_operation_has_manual_fallback(app, client, admin_headers, monkeypatch) -> None:
    monkeypatch.setattr(app.state.hub, "is_online", lambda kind, device_id: True)
    _, operation_id = w27.ok_provision(app, client, admin_headers)
    with app.state.session_factory() as db:
        operation = db.get(Operation, operation_id)
        params = json.loads(operation.request_json)
        params["provision"]["env"]["FA_UNKNOWN"] = "1"
        operation.request_json = json.dumps(params)
        db.commit()

    specs = w27.collect(app, operation_id)
    assert specs == []
    operation = w27.get_operation(app, operation_id)
    assert operation.status == "failed"
    assert operation.error_code == "PROVISION_PARAMS_INVALID"
    fallback = json.loads(operation.result_json)["manual_fallback"]
    assert fallback["code"] == "PROVISION_PARAMS_INVALID"
    assert fallback["endpoint"].endswith(f"/{operation.runtime_id}/enrollment")


# ---------------------------------------------------------------------------
# P2-1：Console 侧容量预检 409 也带人工出口（无 Operation 可看的失败面）
# ---------------------------------------------------------------------------
def test_console_capacity_rejection_carries_manual_fallback(
    app, client, admin_headers, monkeypatch
) -> None:
    w25.hub_online(monkeypatch, app)
    node_id = w25.make_node(app)
    for index in range(app.state.settings.node_default_capacity):
        w25.make_runtime(app, node_id=node_id, name=f"occupied-{index}")
    runtime_id = w25.make_runtime(app, node_id=node_id, name="the-new-one")
    gate = w25.gate_for(client, admin_headers, runtime_id)

    response = w25.provision(client, admin_headers, runtime_id, gate=gate)

    assert response.status_code == 409, response.text
    details = response.json()["error"]["details"]
    fallback = details["manual_fallback"]
    assert fallback["code"] == "PROVISION_CAPACITY_EXCEEDED"
    assert fallback["endpoint"] == f"/api/v1/runtimes/{runtime_id}/enrollment"
    assert "docker run" in fallback["message"]


# ---------------------------------------------------------------------------
# P2-2a：容量统计排除 Exited 备份容器（-bak16）
# ---------------------------------------------------------------------------
class _ListBackend(prov_tests.ProbeBackend):
    """``list_managed_containers`` 返回任意列表（模拟 ``/containers/json?all=1``）。"""

    def __init__(self, items: list[dict], **kwargs) -> None:  # noqa: ANN003
        super().__init__(**kwargs)
        self.items = items

    async def list_managed_containers(self) -> list[dict]:
        return list(self.items)


def _managed_item(runtime_id: str, *, state: str, name: str) -> dict:
    return {
        "Names": [f"/{name}"],
        "Image": prov_tests.IMAGE,
        "Labels": {"com.flashagent.managed": "true", "com.flashagent.runtime_id": runtime_id},
        "State": state,
        "Status": "Exited (0) 2 days ago" if state == "exited" else "Up 3 hours",
    }


async def test_capacity_ignores_exited_backup_containers() -> None:
    """3 个 ``-bak16`` Exited 备份 + 容量上限 1 → 基线误判「容量已满」，修复后正常供给。"""
    items = [
        _managed_item(f"rt-backup-{index}", state="exited", name=f"fa-runtime-bak{index}6")
        for index in range(3)
    ]
    backend = _ListBackend(items, policy=prov_tests.policy())
    provisioner = prov_tests.make_provisioner(
        backend,
        config=ProvisionerConfig(max_runtimes=1, health_poll_interval=0.01, lock_wait_seconds=0.05),
    )

    result = await provisioner.provision(prov_tests.provision_payload(), runtime_id=prov_tests.RUNTIME_ID)

    assert result.ok is True, result.details
    assert result.error is None
    assert w24.calls(backend, "create_container")  # 真的走到了创建阶段


async def test_capacity_still_counts_running_containers() -> None:
    """fail-closed 不放松：活跃受管容器照旧占容量（1 活跃 + 2 备份，上限 1 → 拒绝）。"""
    items = [
        _managed_item("rt-live", state="running", name="fa-runtime-live"),
        _managed_item("rt-backup-1", state="exited", name="fa-runtime-bak16"),
        _managed_item("rt-backup-2", state="exited", name="fa-runtime-bak26"),
    ]
    backend = _ListBackend(items, policy=prov_tests.policy())
    provisioner = prov_tests.make_provisioner(
        backend,
        config=ProvisionerConfig(max_runtimes=1, health_poll_interval=0.01, lock_wait_seconds=0.05),
    )

    result = await provisioner.provision(prov_tests.provision_payload(), runtime_id=prov_tests.RUNTIME_ID)

    assert result.ok is False
    assert result.error == CODE_CAPACITY_EXCEEDED
    assert result.details["managed_runtimes"] == 1
    assert result.details["inactive_excluded"] == 2
    assert w24.calls(backend, "create_container") == []


# ---------------------------------------------------------------------------
# P2-2b：无容器 Runtime 的释放路径（fail-closed 前提下不死锁）
# ---------------------------------------------------------------------------
def _build_client(backend, *, registry: RuntimeRegistry, container: str, fallback: bool) -> NodeControlClient:
    supervisor, _checker = w24.build_supervisor(
        backend, registry=registry, container=container, fallback=fallback
    )
    client = NodeControlClient(
        NodeClientConfig(node_name=NODE_ID), supervisor=supervisor, backend=backend,
        registry=registry,
    )
    client.node_id = NODE_ID
    return client


async def test_deprovision_fallback_container_of_other_runtime_converges_success(tmp_path) -> None:
    """回落容器属于**别的** Runtime：绝不删它，但 deprovision 按幂等成功收敛（不再 409/拒绝）。"""
    backend = w24.FakeBackend()
    w24.seed_container(backend, CONTAINER_LEGACY, RID_C)
    registry = RuntimeRegistry(tmp_path / DEFAULT_REGISTRY_FILENAME, node_id=NODE_ID)
    client = _build_client(backend, registry=registry, container=CONTAINER_LEGACY, fallback=True)
    ws = w24.FakeWS()

    await client._handle(ws, w24.operation_envelope({
        "operation_id": "op-dep-foreign",
        "operation_type": "deprovision",
        "runtime_id": RID_B,
        "deprovision": {"remove_volumes": False},
    }))
    final = (await w24.wait_for_executed(client, "op-dep-foreign"))[-1]

    assert final["status"] == "succeeded", final
    assert final["details"]["container_absent"] is True
    assert final["details"]["found"] is False
    assert final["details"]["foreign_runtime_id"] == RID_C
    assert final["details"]["manual_command"].startswith("docker rm -f fa-runtime-")
    # 关键安全断言：别的 Runtime 的容器毫发无损
    assert backend.removed == []
    assert CONTAINER_LEGACY in backend.manual
    assert CONTAINER_LEGACY in backend.running


async def test_deprovision_runtime_not_managed_converges_success(tmp_path) -> None:
    """无注册表命中且未配置单容器回落：deprovision 视为「无容器可删」成功；其它动作仍拒绝。"""
    backend = w24.FakeBackend()
    registry = RuntimeRegistry(tmp_path / DEFAULT_REGISTRY_FILENAME, node_id=NODE_ID)
    registry.register(RID_A, CONTAINER_A)
    client = _build_client(backend, registry=registry, container="", fallback=False)
    ws = w24.FakeWS()

    await client._handle(ws, w24.operation_envelope({
        "operation_id": "op-dep-absent", "operation_type": "deprovision", "runtime_id": RID_B,
    }))
    final = (await w24.wait_for_executed(client, "op-dep-absent"))[-1]

    assert final["status"] == "succeeded", final
    assert final["details"]["container_absent"] is True
    assert CODE_RUNTIME_NOT_MANAGED in final["details"]["reason"]
    assert backend.calls == []
    assert registry.container_for(RID_A) == CONTAINER_A  # 其它 Runtime 绑定不受影响

    # 非 deprovision 动作仍然 fail-closed（绝不把「找不到」当成成功）
    await client._handle(ws, w24.operation_envelope({
        "operation_id": "op-stop-absent", "operation_type": "stop", "runtime_id": RID_B,
    }))
    stop_final = (await w24.wait_for_executed(client, "op-stop-absent"))[-1]
    assert stop_final["status"] == "failed"
    assert CODE_RUNTIME_NOT_MANAGED in stop_final["message"]
    assert backend.calls == []


async def test_other_actions_on_foreign_fallback_container_still_rejected(tmp_path) -> None:
    """回落容器属于别的 Runtime 时，restart/stop 等动作仍是归属校验拒绝（不因新逻辑放宽）。"""
    backend = w24.FakeBackend()
    w24.seed_container(backend, CONTAINER_LEGACY, RID_C)
    registry = RuntimeRegistry(tmp_path / DEFAULT_REGISTRY_FILENAME, node_id=NODE_ID)
    client = _build_client(backend, registry=registry, container=CONTAINER_LEGACY, fallback=True)
    ws = w24.FakeWS()

    await client._handle(ws, w24.operation_envelope({
        "operation_id": "op-restart-foreign", "operation_type": "restart", "runtime_id": RID_B,
    }))
    final = (await w24.wait_for_executed(client, "op-restart-foreign"))[-1]

    assert final["status"] == "failed"
    assert "归属校验失败" in final["message"]
    assert w24.calls(backend, "restart") == []
    assert CONTAINER_LEGACY in backend.running


async def test_deprovision_owned_container_still_deletes(tmp_path) -> None:
    """回归：容器确实属于目标 Runtime 时照旧删除并清注册表（新逻辑不影响正常路径）。"""
    backend = w24.FakeBackend()
    w24.seed_container(backend, CONTAINER_A, RID_A)
    registry = RuntimeRegistry(tmp_path / DEFAULT_REGISTRY_FILENAME, node_id=NODE_ID)
    registry.register(RID_A, CONTAINER_A)
    client = _build_client(backend, registry=registry, container=CONTAINER_LEGACY, fallback=True)
    ws = w24.FakeWS()

    await client._handle(ws, w24.operation_envelope({
        "operation_id": "op-dep-owned", "operation_type": "deprovision", "runtime_id": RID_A,
    }))
    final = (await w24.wait_for_executed(client, "op-dep-owned"))[-1]

    assert final["status"] == "succeeded", final
    assert final["details"]["container_removed"] is True
    assert [item[0] for item in backend.removed] == [CONTAINER_A]
    assert registry.container_for(RID_A) is None
