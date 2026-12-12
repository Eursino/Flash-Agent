"""R6-BE 证伪用例：注册命令字段（R6-P3-2）+ 发布校验对齐 fast_tool 硬上限（R6-P3-3）。

R6-P3-2（P3，注册向导）：UI 文案承诺「复制后在目标 Node 执行部署命令」，后端
``POST /runtimes/{id}/enrollment`` / ``POST /nodes/{id}/enrollment`` 却只回令牌、
不回命令，UI 只能降级成硬编码提示。修复后响应多一个 ``deployment`` 段，命令由
**服务端**按部署契约（``docs/deployment/05_runtime.md`` §3.3 / ``04_node_supervisor.md``
§3.3）构造，前端只展示/复制。

R6-P3-3（P3，Runner 策略）：``runtime/modes.py`` 会在运行期把 ``fast_tool`` 夹到
``max_model_calls=2 / max_tool_rounds=1``，但发布校验放行 4/3 —— UI 显示与实际执行
不一致（「假装生效」）。修复后发布校验与运行期同源：越界即拒绝（``MODE_CEILING_EXCEEDED``）。
"""

from __future__ import annotations

import json
import shlex
import uuid
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from console.db.base import begin_immediate
from console.db.models import AuditEvent, ConfigVersion, Runtime
from console.services import config_service
from shared.protocols.config_schema import default_runtime_config
from shared.protocols.runner_policy import MODE_LIMITS


@pytest.fixture()
def app(settings):
    from console.main import create_app

    settings.control_enabled = False
    return create_app(settings)


@pytest.fixture()
def client(seeded):
    with TestClient(seeded, base_url="http://testserver") as test_client:
        yield test_client


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def make_runtime(app, name: str, *, node_id: str | None = None) -> str:
    runtime_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        begin_immediate(db)
        db.add(Runtime(
            id=runtime_id, node_id=node_id, name=name, status="pending",
            runtime_version="0.1.0", protocol_version="1.0",
            capabilities_json='["fast_runner"]',
            created_at=_now(), updated_at=_now(),
        ))
        db.commit()
    return runtime_id


def make_node(client, headers, name: str) -> str:
    response = client.post("/api/v1/nodes", json={"name": name, "host_label": name},
                           headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["data"]["id"]


# ---------------------------------------------------------------------------
# 1) R6-P3-2：注册命令字段
# ---------------------------------------------------------------------------
def test_runtime_enrollment_returns_executable_deployment_command(client, admin_headers):
    app = client.app
    node_id = make_node(client, admin_headers, "r6-p32-node")
    runtime_id = make_runtime(app, "r6-p32-rt", node_id=node_id)

    response = client.post(f"/api/v1/runtimes/{runtime_id}/enrollment", headers=admin_headers)
    assert response.status_code == 201, response.text
    data = response.json()["data"]
    token = data["enrollment_token"]
    deployment = data["deployment"]
    assert deployment is not None, data
    command = deployment["command"]

    # 命令 = 在目标主机可执行的 docker run：令牌、Runtime id/name、Console 地址、Label、卷
    assert token in command
    assert f"FA_RUNTIME_ID={runtime_id}" in command
    assert "FA_RUNTIME_NAME=r6-p32-rt" in command
    assert "FA_CONSOLE_URL=" in command
    assert "FA_RUNTIME_STATE_DIR=/data" in command
    assert "--label com.flashagent.managed=true" in command
    assert f"--label com.flashagent.runtime_id={runtime_id}" in command
    assert f"--label com.flashagent.node_id={node_id}" in command
    assert deployment["image"] in command
    assert deployment["token_env"] == "FA_ENROLLMENT_TOKEN"
    assert deployment["device_type"] == "runtime"
    assert deployment["expires_at"] == data["expires_at"]
    assert deployment["notes"], "命令必须带「容器名/令牌只显示一次」等须知"
    # 卷与属主修正步骤（uid 10001 写不了 root:root 的新卷）
    assert "chown -R 10001:10001 /data" in command
    # 管理口口令在目标主机现场生成，Console 不下发设备口令
    assert "FA_RUNTIME_INTERNAL_TOKEN=$(openssl rand -hex 32)" in command


def test_node_enrollment_returns_executable_deployment_command(client, admin_headers):
    node_id = make_node(client, admin_headers, "r6-p32-node2")
    response = client.post(f"/api/v1/nodes/{node_id}/enrollment", headers=admin_headers)
    assert response.status_code == 201, response.text
    data = response.json()["data"]
    deployment = data["deployment"]
    command = deployment["command"]
    assert data["enrollment_token"] in command
    assert f"FA_NODE_ID={node_id}" in command
    assert "FA_NODE_STATE_DIR=/data" in command
    assert "FA_NODE_ACTION_TOKEN=$(openssl rand -hex 32)" in command
    assert "FA_NODE_RUNTIME_CONTAINER=" in command
    assert "uvicorn node.service:app" in command
    assert deployment["token_env"] == "FA_NODE_ENROLLMENT_TOKEN"


def test_deployment_command_quotes_user_controlled_name(client, admin_headers):
    """注册名是用户可控值：必须转义，不能变成 shell 注入。"""
    app = client.app
    evil = "rt; $(touch /tmp/r6_pwned) \"quoted\""
    runtime_id = make_runtime(app, evil)
    data = client.post(f"/api/v1/runtimes/{runtime_id}/enrollment",
                       headers=admin_headers).json()["data"]
    command = data["deployment"]["command"]
    assert "FA_RUNTIME_NAME=" + shlex.quote(evil) in command
    # 未转义的形态绝不出现（否则 $(...) 会在复制粘贴时被执行）
    assert f"FA_RUNTIME_NAME={evil}" not in command


def test_enrollment_deployment_never_leaks_into_audit(client, admin_headers):
    """令牌/命令只在本响应出现一次：审计只记 token_id，不落明文令牌。"""
    app = client.app
    runtime_id = make_runtime(app, "r6-p32-audit")
    data = client.post(f"/api/v1/runtimes/{runtime_id}/enrollment",
                       headers=admin_headers).json()["data"]
    token = data["enrollment_token"]
    with app.state.session_factory() as db:
        rows = (
            db.query(AuditEvent)
            .filter(AuditEvent.action == "runtime.enrollment.issue",
                    AuditEvent.target_id == runtime_id)
            .all()
        )
        assert rows, "签发注册令牌必须有审计行"
        blob = json.dumps([row.detail_json for row in rows], ensure_ascii=False)
        assert token not in blob
        assert "docker run" not in blob
        assert data["token_id"] in blob


def test_enrollment_contract_field_present_in_openapi(client):
    """契约同步：``EnrollmentOut`` 在 OpenAPI 里带 ``deployment``（前端据此生成类型）。"""
    spec = client.get("/openapi.json").json()
    schema = spec["components"]["schemas"]["EnrollmentOut"]
    assert "deployment" in schema["properties"]
    deploy_schema = spec["components"]["schemas"]["DeploymentCommandOut"]
    for field in ("command", "shell", "image", "console_url", "token_env", "notes"):
        assert field in deploy_schema["properties"]


# ---------------------------------------------------------------------------
# 2) R6-P3-3：发布校验对齐 fast_tool 硬上限
# ---------------------------------------------------------------------------
def _template(client, headers, name: str) -> str:
    body = default_runtime_config()
    response = client.post("/api/v1/config-templates", json={
        "name": name, "scope_type": "global", "scope_id": "", "body": body,
    }, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["data"]["id"]


def _version(client, headers, template_id: str, body: dict) -> str:
    created = client.post("/api/v1/config-versions", json={
        "template_id": template_id, "body": body, "change_summary": "r6-p33",
    }, headers=headers)
    assert created.status_code == 201, created.text
    return created.json()["data"]["id"]


def test_validate_rejects_fast_tool_above_runtime_hard_limits(client, admin_headers):
    template_id = _template(client, admin_headers, "r6-p33-ceiling")
    body = default_runtime_config()
    body["runner"]["mode"] = "fast_tool"
    body["runner"]["max_model_calls"] = 4
    body["runner"]["max_tool_rounds"] = 3
    version_id = _version(client, admin_headers, template_id, body)

    validated = client.post(f"/api/v1/config-versions/{version_id}/validate",
                            headers=admin_headers)
    assert validated.status_code == 200, validated.text
    data = validated.json()["data"]
    assert data["valid"] is False, data
    codes = [issue["code"] for issue in data["issues"]]
    assert codes.count("MODE_CEILING_EXCEEDED") == 2, data["issues"]
    fields = {issue["details"]["field"] for issue in data["issues"]
              if issue["code"] == "MODE_CEILING_EXCEEDED"}
    assert fields == {"max_model_calls", "max_tool_rounds"}
    # 与运行期同一份上限（fast_tool 2/1）—— 拒绝的值正是 clamp() 会改写的值
    assert MODE_LIMITS["fast_tool"]["max_model_calls"] == 2
    assert MODE_LIMITS["fast_tool"]["max_tool_rounds"] == 1

    # 未通过校验 → 不可发布
    published = client.post(f"/api/v1/config-versions/{version_id}/publish", headers=admin_headers)
    assert published.status_code == 409, published.text
    assert published.json()["error"]["code"] == "VERSION_NOT_VALIDATED"


def test_publish_second_gate_rejects_preexisting_validated_overflow(client, admin_headers):
    """存量版本（旧校验放行、已 validated）发布时第二道门仍拒绝，且无写副作用。"""
    app = client.app
    template_id = _template(client, admin_headers, "r6-p33-legacy")
    body = default_runtime_config()
    body["runner"]["mode"] = "fast_tool"
    body["runner"]["max_model_calls"] = 4
    body["runner"]["max_tool_rounds"] = 3
    version_id = _version(client, admin_headers, template_id, body)
    with app.state.session_factory() as db:
        begin_immediate(db)
        version = db.get(ConfigVersion, version_id)
        version.status = "validated"  # 模拟升级前通过旧校验的存量版本
        db.add(version)
        db.commit()

    published = client.post(f"/api/v1/config-versions/{version_id}/publish", headers=admin_headers)
    assert published.status_code == 409, published.text
    error = published.json()["error"]
    assert error["code"] == "MODE_CEILING_EXCEEDED"
    assert error["details"]["version_id"] == version_id
    with app.state.session_factory() as db:
        assert db.get(ConfigVersion, version_id).status == "validated"  # 未被改成 published


@pytest.mark.parametrize("mode,model_calls,tool_rounds", [
    ("fast_tool", 2, 1),
    ("direct", 1, 0),
    ("complex", 6, 4),
])
def test_publish_allows_values_within_runtime_hard_limits(
    client, admin_headers, mode, model_calls, tool_rounds
):
    template_id = _template(client, admin_headers, f"r6-p33-ok-{mode}")
    body = default_runtime_config()
    body["runner"]["mode"] = mode
    body["runner"]["max_model_calls"] = model_calls
    body["runner"]["max_tool_rounds"] = tool_rounds
    version_id = _version(client, admin_headers, template_id, body)
    validated = client.post(f"/api/v1/config-versions/{version_id}/validate",
                            headers=admin_headers).json()["data"]
    assert validated["valid"] is True, validated
    published = client.post(f"/api/v1/config-versions/{version_id}/publish", headers=admin_headers)
    assert published.status_code == 200, published.text


def test_mode_ceiling_issues_ignores_layers_without_mode():
    """单层只写预算、模式来自继承层时不在单层误判（运行期 clamp 兜底）。"""
    assert config_service.mode_ceiling_issues({"runner": {"max_model_calls": 9}}) == []
    assert config_service.mode_ceiling_issues({"runner": {"mode": "turbo",
                                                          "max_model_calls": 9}}) == []
    issues = config_service.mode_ceiling_issues(
        {"runner": {"mode": "fast_tool", "max_model_calls": 3}}
    )
    assert [issue.code for issue in issues] == ["MODE_CEILING_EXCEEDED"]
