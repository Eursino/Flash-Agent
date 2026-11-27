"""``GET /api/v1/nodes`` 透出 node 的 ``docker_tls/degraded/error``（v1.2 OBS N1）。

缺陷来源：B2 闭环复验 N1（``docs/evidence/v12_f1_env/b2_reverify.md`` §3）——
部署构建 ``d13db76b`` 的 ``/api/v1/nodes`` 出参里没有 ``docker_tls``/``degraded``
（``NodeOut`` 未定义、契约 properties 也没有），node 的 TLS 后端状态只能在 node 容器内
``/ready`` 看到；同时注册/心跳上报的 ``capabilities`` 是硬编码值，不能作为 Docker 后端
就绪的证据。

本文件覆盖 Console 侧（采集 → 收敛落库 → 出参）：

1. 注册携带 ``docker_tls`` → 落库 + ``GET /api/v1/nodes`` 可读
   （验收口径：``docker_tls.state="ok"``、``degraded=false``、``error=null``）；
2. 心跳能改写状态，且 ``degraded`` 由服务端复算（``missing``/``error`` 不因设备自报
   ``degraded=false`` 被洗成健康）；
3. 心跳/HELLO 缺字段不覆盖已知状态；非法 state 不落库（不盲信设备上报）；
4. HELLO 同样采集（重连即刷新，不必等首个心跳）；
5. OpenAPI 契约里 ``NodeOut`` 有这三个字段、``docker_tls.state`` 是四值枚举。
"""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from console.control.handlers import handle_inbound
from console.db.models import Node
from console.services import runtime_service
from shared.protocols.envelope import EnvelopeType, make_envelope

OK_SUMMARY = {
    "state": "ok",
    "enabled": True,
    "error": None,
    "degraded": False,
    "detail": "客户端 TLS 材料已加载（CA + 客户端证书/私钥）",
}


def _pre_register(client: TestClient, admin_headers: dict[str, str], name: str) -> tuple[str, str]:
    """预登记 Node 并签发一次性注册令牌（返回 node_id / token）。"""
    created = client.post(
        "/api/v1/nodes", json={"name": name, "host_label": "vm-n1"}, headers=admin_headers
    )
    assert created.status_code == 201, created.text
    node_id = created.json()["data"]["id"]
    issued = client.post(f"/api/v1/nodes/{node_id}/enrollment", headers=admin_headers)
    assert issued.status_code == 201, issued.text
    return node_id, issued.json()["data"]["enrollment_token"]


def _enroll(
    client: TestClient,
    node_id: str,
    token: str,
    *,
    name: str = "node-n1",
    capabilities: list[str] | None = None,
    docker_tls: dict | None = None,
) -> dict:
    body = {
        "enrollment_token": token,
        "name": name,
        "host_label": "vm-n1",
        "version": "0.1.0",
        "protocol_version": "1.0",
        "capabilities": capabilities
        if capabilities is not None
        else ["docker_api", "supervisor", "labels"],
    }
    if docker_tls is not None:
        body["docker_tls"] = docker_tls
    response = client.post("/api/v1/enroll/node", json=body)
    assert response.status_code == 201, response.text
    return response.json()["data"]["node"]


def _node_from_list(client: TestClient, admin_headers: dict[str, str], node_id: str) -> dict:
    listed = client.get("/api/v1/nodes?page_size=100", headers=admin_headers)
    assert listed.status_code == 200, listed.text
    for item in listed.json()["items"]:
        if item["id"] == node_id:
            return item
    raise AssertionError(f"nodes 列表里没有 {node_id}")


def _heartbeat(app, node_id: str, payload: dict) -> None:
    with app.state.session_factory() as db:
        runtime_service.record_heartbeat(
            db, device_type="node", device_id=node_id, payload={"status": "online", **payload}
        )
        db.commit()


# ------------------------------------------------------------------ 1. 注册采集


def test_enroll_persists_docker_tls_and_nodes_endpoint_exposes_it(
    client: TestClient, admin_headers: dict[str, str], app
) -> None:
    """验收：``GET /api/v1/nodes`` 能读到 docker_tls.state=ok / degraded=false / error=null。"""
    node_id, token = _pre_register(client, admin_headers, "node-a-n1")

    enrolled = _enroll(client, node_id, token, docker_tls=OK_SUMMARY)
    assert enrolled["docker_tls"]["state"] == "ok"
    assert enrolled["degraded"] is False
    assert enrolled["error"] is None
    assert enrolled["capabilities"] == ["docker_api", "supervisor", "labels"]

    item = _node_from_list(client, admin_headers, node_id)
    assert item["docker_tls"] == OK_SUMMARY
    assert item["degraded"] is False
    assert item["error"] is None

    # 落库形态：可解析的 JSON 对象（不是设备原样转发）
    with app.state.session_factory() as db:
        stored = db.get(Node, node_id).docker_tls_json
    assert json.loads(stored)["state"] == "ok"


def test_node_never_reported_docker_tls_is_null_not_false(
    client: TestClient, admin_headers: dict[str, str]
) -> None:
    """历史 Node（没有该上报）：``docker_tls=null``、``degraded=false``、``error=null``。"""
    node_id, _token = _pre_register(client, admin_headers, "node-legacy-n1")
    item = _node_from_list(client, admin_headers, node_id)
    assert item["docker_tls"] is None
    assert item["degraded"] is False
    assert item["error"] is None


# ------------------------------------------------------------------ 2. 心跳刷新


def test_heartbeat_updates_state_and_recomputes_degraded(
    client: TestClient, admin_headers: dict[str, str], app
) -> None:
    """设备自报 degraded=false 也不能把 error 洗成健康（服务端复算）。"""
    node_id, token = _pre_register(client, admin_headers, "node-b-n1")
    _enroll(client, node_id, token, docker_tls=OK_SUMMARY)

    _heartbeat(
        app,
        node_id,
        {
            "docker_tls": {
                "state": "error",
                "enabled": True,
                "error": "Docker API 客户端 TLS 材料不可用（私钥不可读）",
                "degraded": False,  # 谎报：服务端必须复算成 true
                "detail": "fail-closed",
            }
        },
    )
    item = _node_from_list(client, admin_headers, node_id)
    assert item["docker_tls"]["state"] == "error"
    assert item["degraded"] is True
    assert "私钥不可读" in item["error"]

    # 运维就地修好证书：下一次心跳恢复 ok
    _heartbeat(app, node_id, {"docker_tls": OK_SUMMARY})
    item = _node_from_list(client, admin_headers, node_id)
    assert item["docker_tls"]["state"] == "ok"
    assert item["degraded"] is False
    assert item["error"] is None


def test_heartbeat_without_field_keeps_last_known_state(
    client: TestClient, admin_headers: dict[str, str], app
) -> None:
    """老版本 Node 的心跳没有该字段：不得清掉已知状态。"""
    node_id, token = _pre_register(client, admin_headers, "node-c-n1")
    _enroll(client, node_id, token, docker_tls=OK_SUMMARY)

    _heartbeat(app, node_id, {"components": {"supervisor": "ok"}})
    item = _node_from_list(client, admin_headers, node_id)
    assert item["docker_tls"]["state"] == "ok"


def test_invalid_state_is_not_persisted(
    client: TestClient, admin_headers: dict[str, str], app
) -> None:
    """非法 state（不在 ok/not_configured/missing/error 内）按未上报处理，不臆造状态。"""
    node_id, token = _pre_register(client, admin_headers, "node-d-n1")
    _enroll(client, node_id, token, docker_tls=None)

    _heartbeat(app, node_id, {"docker_tls": {"state": "bogus", "degraded": True}})
    item = _node_from_list(client, admin_headers, node_id)
    assert item["docker_tls"] is None
    assert item["degraded"] is False
    assert item["error"] is None


def test_missing_state_detail_is_truncated(
    client: TestClient, admin_headers: dict[str, str], app
) -> None:
    """超长 detail/error 截断，避免设备端异常文本把出参撑爆。"""
    node_id, token = _pre_register(client, admin_headers, "node-e-n1")
    _enroll(client, node_id, token, docker_tls=OK_SUMMARY)

    _heartbeat(
        app,
        node_id,
        {"docker_tls": {"state": "missing", "detail": "x" * 4000, "error": "e" * 2000}},
    )
    item = _node_from_list(client, admin_headers, node_id)
    assert len(item["docker_tls"]["detail"]) == 1000
    assert len(item["error"]) == 500


# ------------------------------------------------------------------ 3. HELLO 采集


def test_hello_collects_docker_tls(app, client: TestClient, admin_headers: dict[str, str]) -> None:
    """HELLO 也上报 docker_tls：重连即刷新，不必等首个心跳。"""
    node_id, token = _pre_register(client, admin_headers, "node-f-n1")
    _enroll(client, node_id, token, docker_tls=None)
    assert _node_from_list(client, admin_headers, node_id)["docker_tls"] is None

    envelope = make_envelope(
        EnvelopeType.HELLO,
        payload={
            "device_id": node_id,
            "node_id": node_id,
            "device_type": "node",
            "version": "0.1.0",
            "protocol_version": "1.0",
            "capabilities": ["supervisor", "labels"],
            "docker_tls": OK_SUMMARY,
        },
        node_id=node_id,
        sequence=1,
    )
    with app.state.session_factory() as db:
        welcome = handle_inbound(
            db,
            device_type="node",
            device_id=node_id,
            envelope=envelope,
            settings=app.state.settings,
        )
        db.commit()
    assert welcome.type is EnvelopeType.WELCOME

    item = _node_from_list(client, admin_headers, node_id)
    assert item["docker_tls"]["state"] == "ok"
    assert item["degraded"] is False
    assert item["capabilities"] == ["supervisor", "labels"]


# ------------------------------------------------------------------ 4. 契约


def test_openapi_exposes_node_docker_tls_fields(app) -> None:
    spec = app.openapi()
    schemas = spec["components"]["schemas"]
    node_out = schemas["NodeOut"]["properties"]
    assert "docker_tls" in node_out
    assert "degraded" in node_out
    assert "error" in node_out

    docker_tls = schemas["NodeDockerTlsOut"]
    assert docker_tls["required"] == ["state"]
    assert set(docker_tls["properties"]) == {"state", "enabled", "error", "degraded", "detail"}
    assert docker_tls["properties"]["state"]["enum"] == [
        "ok",
        "not_configured",
        "missing",
        "error",
    ]
