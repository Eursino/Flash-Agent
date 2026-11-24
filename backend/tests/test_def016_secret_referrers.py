"""DEF-016：密钥引用方查询端点（GET /api/v1/secrets/{id}/referrers）。

人类实测缺陷：密钥被 Channel 经 ``secret_ref_id`` 引用，但 Console 显示「无绑定，可安全
删除」。根因不是删除守卫（删除本身有 ``409 SECRET_IN_USE`` 双查），而是**没有任何查询
端点** —— ``secret_referrers()`` 只被 ``delete_secret()`` 内部调用，UI 只能看到显式
``SecretBinding``，于是把「被配置引用」误报成「无绑定」。

本文件锁定四件事：
1. 有引用：provider / mcp / channel 三类引用方全部如实返回（type/id/name），且与删除守卫
   409 的 ``details.references`` **同源一致**（查询说不可删 → 删除就真的 409）；
2. 无引用：空数组 + ``references_count=0``，删除照常成功（不误伤可删密钥）；
3. 权限：沿用目录接口的 ``secrets:read``（viewer 403，未登录 401）；
4. 404：不存在的密钥明确 ``SECRET_NOT_FOUND``，不返回空数组冒充「无引用」。

只读端点：响应不含明文/密文，且不产生副作用（不审计、不改状态）。
"""

from __future__ import annotations

import pytest

from console.security import secretbox
from tests.confirm_helpers import confirmed

MASTER_KEY = "unit-test-master-key-with-32-characters!!"

REFERRERS_PATH = "/api/v1/secrets/{secret_id}/referrers"


@pytest.fixture()
def master_key(monkeypatch):
    monkeypatch.setenv("FA_MASTER_KEY", MASTER_KEY)
    monkeypatch.delenv("FA_MASTER_KEY_PREVIOUS", raising=False)
    monkeypatch.delenv("FA_MASTER_KEY_VERSION", raising=False)
    secretbox.reset_key_cache()
    yield
    secretbox.reset_key_cache()


def _create_secret(client, headers, name="provider.key", value="sk-live-abc123"):
    response = client.post("/api/v1/secrets", json={"name": name, "value": value},
                           headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["data"]


def _add_direct_references(client, secret_id: str, *, names: dict[str, str]) -> None:
    """直接写库造「配置引用」：provider/mcp/channel 三种 ``secret_ref_id``。

    走 DB 而不是 API，避免本用例被资源创建接口的校验/字段演进牵连；这三条路径正是
    ``secret_referrers()`` 扫描的三张表。
    """
    from console.db.models import Channel, McpServer, ProviderPreset

    now = "2026-01-01T00:00:00Z"
    factory = client.app.state.session_factory
    with factory() as session:
        session.add(ProviderPreset(
            id="pp-def016", name=names["provider"], base_url="http://mock-llm:8090/v1",
            model_id="mock-small", provider_kind="openai_compatible", options_json="{}",
            secret_ref_id=secret_id, created_at=now, updated_at=now,
        ))
        session.add(McpServer(
            id="mcp-def016", name=names["mcp"], transport="http",
            endpoint="http://mock-mcp:8091", settings_json="{}", risk_level="read_only",
            secret_ref_id=secret_id, created_at=now, updated_at=now,
        ))
        session.add(Channel(
            id="ch-def016", name=names["channel"], channel_type="wecom",
            settings_json="{}", secret_ref_id=secret_id, created_at=now, updated_at=now,
        ))
        session.commit()


def test_referrers_lists_provider_mcp_channel_and_matches_delete_guard(
    client, admin_headers, master_key
):
    secret = _create_secret(client, admin_headers)
    _add_direct_references(client, secret["id"], names={
        "provider": "openai-prod", "mcp": "crm-mcp", "channel": "wecom-bot",
    })

    response = client.get(REFERRERS_PATH.format(secret_id=secret["id"]),
                          headers=admin_headers)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["secret_id"] == secret["id"]
    assert data["references_count"] == 3
    # 稳定排序：provider → mcp → channel，各自按 name
    assert data["references"] == [
        {"resource_type": "provider", "resource_id": "pp-def016", "name": "openai-prod"},
        {"resource_type": "mcp", "resource_id": "mcp-def016", "name": "crm-mcp"},
        {"resource_type": "channel", "resource_id": "ch-def016", "name": "wecom-bot"},
    ]
    # 只读脱敏：不出现明文
    assert "sk-live-abc123" not in response.text

    # 同源断言：查询说「被引用」⇒ 删除必须被守卫拦下（409）。
    # SEC-007 之后删除还要带二次确认凭据，这里一并给出，确保 409 来自引用守卫而非闸门。
    gate = confirmed(client, admin_headers, action="secret.delete", target_type="secret",
                     target_id=secret["id"])
    denied = client.delete(f"/api/v1/secrets/{secret['id']}",
                           headers={**admin_headers, **gate})
    assert denied.status_code == 409
    error = denied.json()["error"]
    assert error["code"] == "SECRET_IN_USE"
    assert error["details"]["references_count"] == data["references_count"]
    assert {(r["resource_type"], r["resource_id"], r["name"])
            for r in error["details"]["references"]} == {
        (r["resource_type"], r["resource_id"], r["name"]) for r in data["references"]
    }


def test_referrers_only_reports_the_requested_secret(client, admin_headers, master_key):
    """另一个密钥的引用方不得混进来（查询按 secret_id 精确过滤）。"""
    target = _create_secret(client, admin_headers, name="target.key")
    other = _create_secret(client, admin_headers, name="other.key", value="sk-other-999")

    from console.db.models import ProviderPreset

    factory = client.app.state.session_factory
    with factory() as session:
        session.add(ProviderPreset(
            id="pp-other", name="other-provider", base_url="http://mock-llm:8090/v1",
            model_id="mock-small", provider_kind="openai_compatible", options_json="{}",
            secret_ref_id=other["id"], created_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z",
        ))
        session.commit()

    data = client.get(REFERRERS_PATH.format(secret_id=target["id"]),
                      headers=admin_headers).json()["data"]
    assert data["references"] == [] and data["references_count"] == 0


def test_referrers_empty_means_safe_to_delete(client, admin_headers, master_key):
    secret = _create_secret(client, admin_headers)

    response = client.get(REFERRERS_PATH.format(secret_id=secret["id"]),
                          headers=admin_headers)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data == {"secret_id": secret["id"], "references": [], "references_count": 0}, \
        "无引用必须是空清单（UI 据此显示「无引用，可安全删除」）"

    # 反向断言：显示可删 ⇒ 真的能删（不误伤）；SEC-007 要求带二次确认凭据
    gate = confirmed(client, admin_headers, action="secret.delete", target_type="secret",
                     target_id=secret["id"])
    assert client.delete(f"/api/v1/secrets/{secret['id']}",
                         headers={**admin_headers, **gate}).status_code == 204


def test_referrers_requires_secrets_read(client, admin_headers, master_key):
    secret = _create_secret(client, admin_headers)

    # 同一 client 只有一份会话：先以 admin 造数据，再登录 viewer（后登录覆盖 cookie）。
    from tests.conftest import VIEWER_PASSWORD, auth_headers, login

    viewer_headers = auth_headers(login(client, "viewer", VIEWER_PASSWORD))
    forbidden = client.get(REFERRERS_PATH.format(secret_id=secret["id"]),
                           headers=viewer_headers)
    assert forbidden.status_code == 403, forbidden.text
    assert forbidden.json()["error"]["code"] == "FORBIDDEN"
    # 与明文读取同待遇：viewer 连「密钥被谁引用」这类配置视图也拿不到
    assert client.get("/api/v1/secrets", headers=viewer_headers).status_code == 403

    client.cookies.clear()
    anonymous = client.get(REFERRERS_PATH.format(secret_id=secret["id"]))
    assert anonymous.status_code == 401, anonymous.text


def test_referrers_unknown_secret_is_404(client, admin_headers, master_key):
    response = client.get(REFERRERS_PATH.format(secret_id="does-not-exist"),
                          headers=admin_headers)
    assert response.status_code == 404, response.text
    assert response.json()["error"]["code"] == "SECRET_NOT_FOUND"
