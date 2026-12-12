"""C-02/C-03：Node 归属白名单、命令白名单、阶段上报与不确定结果处理。"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from node.control_client import NodeClientConfig, NodeControlClient
from node.ownership import (
    LABEL_MANAGED,
    LABEL_NODE_ID,
    LABEL_RUNTIME_ID,
    expected_labels,
    parse_allowlist,
    verify_container_ownership,
)
from node.supervisor import Supervisor, SupervisorConfig
from shared.protocols.envelope import Envelope, EnvelopeType

# N-09：本模块的同步用例不需要 asyncio 标记；async 用例由 pyproject 的
# ``asyncio_mode = "auto"`` 自动收集。原先的模块级 ``pytestmark = pytest.mark.asyncio``
# 会给同步用例挂上无效标记（3 条 PytestWarning），已移除。


class FakeWS:
    def __init__(self) -> None:
        self.sent: list[Envelope] = []

    async def send(self, text: str) -> None:
        self.sent.append(Envelope.parse(text))

    async def send_text(self, text: str) -> None:
        await self.send(text)

    async def close(self, code: int = 1000) -> None:
        return None


class SimBackend:
    """模拟 Runtime 容器：stop/start 记录调用；inspect 返回归属 Labels。"""

    def __init__(self, runtime_id: str = "rt-1", node_id: str = "node-1",
                 labels: dict | None = None) -> None:
        self.calls: list[tuple[str, str]] = []
        self.runtime_id = runtime_id
        self.node_id = node_id
        self.labels = labels if labels is not None else expected_labels(node_id, runtime_id)
        self.running = True

    async def stop(self, container: str) -> None:
        self.calls.append(("stop", container))
        self.running = False

    async def start(self, container: str) -> None:
        self.calls.append(("start", container))
        self.running = True

    async def inspect(self, container: str) -> dict:
        return {"Name": container, "Config": {"Labels": dict(self.labels)}}


class UnavailableBackend(SimBackend):
    async def stop(self, container: str) -> None:
        from node.backends import BackendUnavailable

        raise BackendUnavailable("docker api 不可达")

    async def start(self, container: str) -> None:
        from node.backends import BackendUnavailable

        raise BackendUnavailable("docker api 不可达")


class HealthyChecker:
    async def check(self, url: str, *, timeout_seconds: float = 5.0) -> bool:
        return True


class UnhealthyChecker(HealthyChecker):
    async def check(self, url: str, *, timeout_seconds: float = 5.0) -> bool:
        return False


def build_client(backend, *, checker=None, allowed=("rt-1",), verify_labels=True):
    supervisor = Supervisor(
        SupervisorConfig(
            node_id="node-1", container="flash-agent-runtime", health_url="http://runtime/health",
            drain_seconds=0, stop_timeout_seconds=2, start_timeout_seconds=2,
            health_timeout_seconds=1, health_poll_interval=0.05,
        ),
        backend,
        health_checker=checker or HealthyChecker(),
        sleep=asyncio.sleep,
    )
    config = NodeClientConfig(
        node_name="node-1", allowed_runtime_ids=set(allowed), verify_labels=verify_labels
    )
    client = NodeControlClient(config, supervisor=supervisor, backend=backend)
    client.node_id = "node-1"
    return client


def operation_envelope(**payload_overrides) -> Envelope:
    payload = {
        "operation_id": "op-1",
        "operation_type": "restart",
        "runtime_id": "rt-1",
        "grace_period_seconds": 0,
    }
    payload.update(payload_overrides)
    return Envelope.model_validate(
        {
            "protocol_version": "1.0",
            "message_id": f"msg-{payload['operation_id']}",
            "type": "NODE_OPERATION",
            "node_id": "node-1",
            "correlation_id": payload["operation_id"],
            "sequence": 1,
            "payload": payload,
        }
    )


def test_label_ownership_validation() -> None:
    labels = expected_labels("node-1", "rt-1")
    assert labels == {
        LABEL_MANAGED: "true", LABEL_NODE_ID: "node-1", LABEL_RUNTIME_ID: "rt-1",
    }
    payload = {"Config": {"Labels": labels}}
    assert verify_container_ownership(payload, node_id="node-1", runtime_id="rt-1").ok

    wrong_node = {"Config": {"Labels": expected_labels("node-2", "rt-1")}}
    result = verify_container_ownership(wrong_node, node_id="node-1", runtime_id="rt-1")
    assert not result.ok
    assert any("node-2" in error for error in result.errors)

    missing = {"Config": {"Labels": {LABEL_MANAGED: "true"}}}
    result = verify_container_ownership(missing, node_id="node-1", runtime_id="rt-1")
    assert not result.ok
    assert len(result.errors) == 2

    unmanaged = {"Config": {"Labels": {**labels, LABEL_MANAGED: "false"}}}
    assert not verify_container_ownership(
        unmanaged, node_id="node-1", runtime_id="rt-1"
    ).ok


def test_allowlist_parsing_and_check() -> None:
    assert parse_allowlist("rt-1, rt-2,") == {"rt-1", "rt-2"}
    assert parse_allowlist("") == set()


def test_precheck_rejects_command_injection_and_unknown_runtime() -> None:
    client = build_client(SimBackend())
    assert client._precheck("shell", "rt-1", {})["code"] == "COMMAND_REJECTED"
    assert client._precheck("restart", "rt-1", {"command": "rm -rf /"})["code"] == (
        "COMMAND_REJECTED"
    )
    assert client._precheck("restart", "rt-1", {"compose_file": "x.yml"})["code"] == (
        "COMMAND_REJECTED"
    )
    assert client._precheck("restart", "rt-other", {})["code"] == "UNAUTHORIZED"
    assert client._precheck("restart", "rt-1", {}) is None


async def test_restart_reports_phases_and_is_idempotent() -> None:
    backend = SimBackend()
    client = build_client(backend)
    ws = FakeWS()
    await client._handle(ws, operation_envelope())
    await asyncio.sleep(0.2)

    assert [call[0] for call in backend.calls] == ["stop", "start"]
    progress = [e for e in ws.sent if e.type is EnvelopeType.OPERATION_PROGRESS]
    phases = [e.payload["phase"] for e in progress]
    for expected in ("draining", "stopping", "starting", "health_checking", "online"):
        assert expected in phases
    assert progress[-1].payload["status"] == "succeeded"
    assert client.executed_count == 1

    # 同一 operation_id 重复下发：只回放，不重复执行
    await client._handle(ws, operation_envelope())
    await asyncio.sleep(0.1)
    assert [call[0] for call in backend.calls] == ["stop", "start"]
    assert client.executed_count == 1


async def test_label_mismatch_blocks_execution() -> None:
    backend = SimBackend(labels=expected_labels("node-2", "rt-1"))
    client = build_client(backend)
    ws = FakeWS()
    await client._handle(ws, operation_envelope())
    await asyncio.sleep(0.2)
    assert backend.calls == []
    progress = [e for e in ws.sent if e.type is EnvelopeType.OPERATION_PROGRESS]
    assert progress and progress[-1].payload["status"] == "failed"
    assert "归属校验失败" in progress[-1].payload["message"]


async def test_backend_unavailable_returns_reconcile_required() -> None:
    backend = UnavailableBackend()
    client = build_client(backend)
    ws = FakeWS()
    await client._handle(ws, operation_envelope())
    await asyncio.sleep(0.2)
    progress = [e for e in ws.sent if e.type is EnvelopeType.OPERATION_PROGRESS]
    assert progress
    assert progress[-1].payload["status"] == "reconcile_required"
    assert progress[-1].payload["phase"] == "reconcile_required"


async def test_reconcile_action_when_unhealthy() -> None:
    backend = SimBackend()
    client = build_client(backend, checker=UnhealthyChecker())
    ws = FakeWS()
    await client._handle(ws, operation_envelope(operation_type="reconcile"))
    await asyncio.sleep(0.2)
    progress = [e for e in ws.sent if e.type is EnvelopeType.OPERATION_PROGRESS]
    assert progress
    assert progress[-1].payload["status"] == "reconcile_required"


# --- 错误面收敛：WSS 路径的 inspect 404 / 连接故障 ---
def _http_404(container: str = "flash-agent-runtime") -> Exception:
    """真实的 ``httpx.HTTPStatusError``（``raise_for_status`` 抛出，不是手搓）。"""
    request = httpx.Request("GET", f"https://docker:2376/containers/{container}/json")
    response = httpx.Response(404, json={"message": f"No such container: {container}"},
                              request=request)
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        return exc
    raise AssertionError("404 未抛出 HTTPStatusError")


class InspectFailingBackend(SimBackend):
    """inspect 抛指定异常：模拟目标容器名/后端配错。"""

    def __init__(self, exc: Exception) -> None:
        super().__init__()
        self.exc = exc

    async def inspect(self, container: str) -> dict:
        raise self.exc


async def test_wss_inspect_404_is_rejected_not_uncertain() -> None:
    """容器不存在 → COMMAND_REJECTED 拒绝回执（修复前会被兜底成 OPERATION_UNCERTAIN）。"""
    backend = InspectFailingBackend(_http_404())
    client = build_client(backend)
    ws = FakeWS()
    await client._handle(ws, operation_envelope())
    await asyncio.sleep(0.2)

    assert backend.calls == []  # fail-closed：没有执行任何容器动作
    progress = [e for e in ws.sent if e.type is EnvelopeType.OPERATION_PROGRESS]
    assert progress
    assert progress[-1].payload["phase"] == "rejected"
    assert progress[-1].payload["status"] == "failed"
    assert "COMMAND_REJECTED" in progress[-1].payload["message"]
    assert "目标容器不存在" in progress[-1].payload["message"]
    assert client.rejections[-1]["code"] == "COMMAND_REJECTED"


async def test_wss_inspect_transport_failure_is_backend_unavailable() -> None:
    """连接/TLS 故障 → reconcile_required + BACKEND_UNAVAILABLE（不谎报成功）。"""
    backend = InspectFailingBackend(
        httpx.ConnectError(
            "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed",
            request=httpx.Request("GET", "https://docker:2376/containers/x/json"),
        )
    )
    client = build_client(backend)
    ws = FakeWS()
    await client._handle(ws, operation_envelope())
    await asyncio.sleep(0.2)

    assert backend.calls == []
    progress = [e for e in ws.sent if e.type is EnvelopeType.OPERATION_PROGRESS]
    assert progress
    assert progress[-1].payload["status"] == "reconcile_required"
    assert "BACKEND_UNAVAILABLE" in progress[-1].payload["message"]
