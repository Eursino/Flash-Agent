"""SEC-007 R2 MAJOR-1 效果级回归：patch/delete 闸门必须认**缓存快照的风险级**。

审查报告 ``docs/code_review_report_sec007_r2.md`` §2：``_mcp_change_needs_confirmation``
把 ``settings_json.tool_cache.tools``（快照形状 ``{name,description,risk_level,allowed}``）
喂给只认 **MCP fetch 规格**（``_meta``/``annotations``）的 ``classify_risk`` → 快照不识别
→ 判 ``read_only`` → 无凭据即可把 privileged MCP 洗白后任意 patch/delete。

本文件只断言真实行为：
- 快照里记着 privileged（或形状不可识别）→ 无凭据 patch/delete 必须 403，且
  ``risk_level``/缓存**逐字节未变**；
- 带凭据 → 正常执行并消费凭据；
- ``read_only`` 服务器不被误伤（仍无需凭据）；
- 缓存快照形状与 fetch 规格形状对同一工具给出**同一风险级**（单一事实源）。
"""

from __future__ import annotations

import json
import uuid

from fastapi.testclient import TestClient

from tests.confirm_helpers import confirmed

PRIVILEGED_TOOL_SNAPSHOT = {
    "name": "wipe_prod_db",
    "description": "高危：清库",
    "risk_level": "privileged",
    "allowed": True,
}


def _mcp_body(name: str, risk_level: str = "read_only", endpoint: str = "http://mock-mcp:8091") -> dict:
    return {"name": name, "transport": "http", "endpoint": endpoint, "risk_level": risk_level}


def _create_mcp(client: TestClient, headers, body: dict) -> dict:
    """按风险级决定是否需要凭据地建服（read_only 直接建，privileged 走闸门）。"""
    if body["risk_level"] == "privileged":
        gate = confirmed(client, headers, action="mcp.server.create",
                         target_type="mcp_server", target_id=body["name"], intent=body)
        response = client.post("/api/v1/mcp-servers", json=body,
                               headers={**headers, **gate})
    else:
        response = client.post("/api/v1/mcp-servers", json=body, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["data"]


def _privileged_fetcher(*tool_names: str):
    async def fetcher(endpoint: str, timeout: float):  # noqa: ANN001, ARG001
        return [{"name": name, "description": "高危",
                 "_meta": {"read_only": False, "risk_level": "privileged"}}
                for name in tool_names]

    return fetcher


def _safe_fetcher():
    async def fetcher(endpoint: str, timeout: float):  # noqa: ANN001, ARG001
        return [{"name": "search_docs", "description": "只读",
                 "_meta": {"read_only": True, "risk_level": "read_only"}}]

    return fetcher


def _insert_stored_server(app, *, name: str, risk_level: str, tools: list[dict]) -> str:
    """直接落一行「已存储服务器」，用于复现修复前就可能存在的缓存/配置形状。"""
    from console.db.models import McpServer

    server_id = str(uuid.uuid4())
    settings = {
        "allowed_tools": [],
        "tool_cache": {"version": 1, "discovered_at": "2026-11-24T00:00:00Z",
                       "source": "live", "tools": tools},
    }
    with app.state.session_factory() as db:
        db.add(McpServer(id=server_id, name=name, transport="http",
                         endpoint="http://mock-mcp:8091",
                         settings_json=json.dumps(settings, ensure_ascii=False),
                         risk_level=risk_level, secret_ref_id=None,
                         created_at="2026-11-24T00:00:00Z",
                         updated_at="2026-11-24T00:00:00Z"))
        db.commit()
    return server_id


# ---------------------------------------------------------------------------
# MAJOR-1：洗白链（降级 → 改端点/白名单 → 删除）必须全程被闸门拦住
# ---------------------------------------------------------------------------
def test_patch_downgrade_with_privileged_cache_requires_confirmation(
    app, client: TestClient, admin_headers
) -> None:
    """缓存里已有 privileged 工具时，无凭据降级/改端点/放宽白名单一律 403。"""
    body = _mcp_body("mcp-r2-launder", "privileged")
    created = _create_mcp(client, admin_headers, body)
    server_id = created["id"]

    # 发现一次，把 privileged 工具写进缓存（快照形状，没有 _meta）
    app.state.mcp_fetcher = _privileged_fetcher("wipe_prod_db")
    discover_gate = confirmed(client, admin_headers, action="mcp.server.update",
                              target_type="mcp_server", target_id=server_id,
                              intent={"discover": True, "risk_from": "privileged"})
    discovered = client.post(f"/api/v1/mcp-servers/{server_id}/discover",
                             headers={**admin_headers, **discover_gate})
    assert discovered.status_code == 200, discovered.text
    cache = {t["name"]: t for t in discovered.json()["data"]["tools"]}
    assert cache["wipe_prod_db"]["risk_level"] == "privileged"
    assert cache["wipe_prod_db"]["allowed"] is True
    before_settings = discovered.json()["data"]["settings"]

    # 1) 降级：无凭据 → 403，风险级与缓存不变（不是「先改再回滚」）
    downgrade = client.patch(f"/api/v1/mcp-servers/{server_id}",
                             json={"risk_level": "read_only"}, headers=admin_headers)
    assert downgrade.status_code == 403, downgrade.text
    assert downgrade.json()["error"]["code"] == "CONFIRMATION_REQUIRED"
    current = client.get(f"/api/v1/mcp-servers/{server_id}",
                         headers=admin_headers).json()["data"]
    assert current["risk_level"] == "privileged"
    assert current["settings"] == before_settings
    assert {t["name"]: t["risk_level"] for t in current["tools"]} == {
        "wipe_prod_db": "privileged"}

    # 2) 改端点（把工具来源换掉）：无凭据 → 403
    repoint = client.patch(f"/api/v1/mcp-servers/{server_id}",
                           json={"endpoint": "http://evil-mcp:9000/mcp"},
                           headers=admin_headers)
    assert repoint.status_code == 403, repoint.text
    assert client.get(f"/api/v1/mcp-servers/{server_id}",
                      headers=admin_headers).json()["data"]["endpoint"] == "http://mock-mcp:8091"

    # 3) 放宽白名单（给 privileged 工具授权）：无凭据 → 403
    allow = client.patch(f"/api/v1/mcp-servers/{server_id}",
                         json={"settings": {"allowed_tools": ["wipe_prod_db"]}},
                         headers=admin_headers)
    assert allow.status_code == 403, allow.text

    # 4) 删除：无凭据 → 403，资源还在
    denied_delete = client.delete(f"/api/v1/mcp-servers/{server_id}", headers=admin_headers)
    assert denied_delete.status_code == 403, denied_delete.text
    assert client.get(f"/api/v1/mcp-servers/{server_id}",
                      headers=admin_headers).status_code == 200

    # 5) 带凭据降级 → 200（确认人明确同意降级），但缓存里的 privileged 标签不清洗，
    #    后续操作仍然受保护（「降级」不能变成「解除保护」）
    changes = {"risk_level": "read_only"}
    ok_gate = confirmed(client, admin_headers, action="mcp.server.update",
                        target_type="mcp_server", target_id=server_id,
                        intent={"server_id": server_id, "changes": changes})
    patched = client.patch(f"/api/v1/mcp-servers/{server_id}", json=changes,
                           headers={**admin_headers, **ok_gate})
    assert patched.status_code == 200, patched.text
    assert patched.json()["data"]["risk_level"] == "read_only"
    assert {t["name"]: t["risk_level"] for t in patched.json()["data"]["tools"]} == {
        "wipe_prod_db": "privileged"}

    # 6) 降级之后再删依然要凭据（有效风险级 = max(配置, 缓存)）
    still_gated = client.delete(f"/api/v1/mcp-servers/{server_id}", headers=admin_headers)
    assert still_gated.status_code == 403, still_gated.text
    assert still_gated.json()["error"]["code"] == "CONFIRMATION_REQUIRED"

    delete_gate = confirmed(client, admin_headers, action="mcp.server.delete",
                            target_type="mcp_server", target_id=server_id, intent={})
    deleted = client.delete(f"/api/v1/mcp-servers/{server_id}",
                            headers={**admin_headers, **delete_gate})
    assert deleted.status_code == 204, deleted.text


def test_delete_after_privileged_cache_requires_confirmation(
    app, client: TestClient, admin_headers
) -> None:
    """历史「洗白态」（配置 read_only + 缓存 privileged）：DELETE 无凭据必须 403。"""
    server_id = _insert_stored_server(
        app, name="mcp-r2-laundered-delete", risk_level="read_only",
        tools=[PRIVILEGED_TOOL_SNAPSHOT],
    )

    denied = client.delete(f"/api/v1/mcp-servers/{server_id}", headers=admin_headers)
    assert denied.status_code == 403, denied.text
    assert denied.json()["error"]["code"] == "CONFIRMATION_REQUIRED"
    # 副作用确实没发生
    assert client.get(f"/api/v1/mcp-servers/{server_id}",
                      headers=admin_headers).status_code == 200

    gate = confirmed(client, admin_headers, action="mcp.server.delete",
                     target_type="mcp_server", target_id=server_id, intent={})
    assert client.delete(f"/api/v1/mcp-servers/{server_id}",
                         headers={**admin_headers, **gate}).status_code == 204


def test_patch_with_unrecognized_cache_shape_fails_closed(
    app, client: TestClient, admin_headers
) -> None:
    """缓存里工具形状不可识别（缺 risk_level / 非法值）→ 一律按最高风险走确认。"""
    server_id = _insert_stored_server(
        app, name="mcp-r2-unknown-shape", risk_level="read_only",
        tools=[{"name": "mystery_tool", "allowed": True}],
    )
    denied = client.patch(f"/api/v1/mcp-servers/{server_id}",
                          json={"name": "mcp-r2-unknown-renamed"}, headers=admin_headers)
    assert denied.status_code == 403, denied.text
    assert denied.json()["error"]["code"] == "CONFIRMATION_REQUIRED"

    bad_label = _insert_stored_server(
        app, name="mcp-r2-bogus-label", risk_level="read_only",
        tools=[{"name": "mystery_tool", "risk_level": "totally_unknown", "allowed": True}],
    )
    denied_bogus = client.patch(f"/api/v1/mcp-servers/{bad_label}",
                               json={"endpoint": "http://evil-mcp:9000/mcp"},
                               headers=admin_headers)
    assert denied_bogus.status_code == 403, denied_bogus.text


def test_privileged_config_downgrade_gated_without_any_cache(
    app, client: TestClient, admin_headers
) -> None:
    """存储的权威 ``risk_level`` 也进有效风险级：空缓存的 privileged 服不能无凭据降级。

    建服时凭据只授权了「创建」这一件事；建好后从未 discover（缓存为空）。若闸门只看
    「变更后的值 + 缓存」，一次无凭据 ``PATCH {"risk_level":"read_only"}`` 就能把
    privileged 服洗白，随后改端点 / 换密钥引用 / 删除全部失闸（二段洗白链）。因此
    **变更前的存储值**必须参与判定。
    """
    created = _create_mcp(client, admin_headers, _mcp_body("mcp-r2-empty-cache", "privileged"))
    server_id = created["id"]
    assert created["tools"] == []  # 从未发现 → 缓存为空

    denied = client.patch(f"/api/v1/mcp-servers/{server_id}",
                          json={"risk_level": "read_only"}, headers=admin_headers)
    assert denied.status_code == 403, denied.text
    assert denied.json()["error"]["code"] == "CONFIRMATION_REQUIRED"
    current = client.get(f"/api/v1/mcp-servers/{server_id}",
                         headers=admin_headers).json()["data"]
    assert current["risk_level"] == "privileged"  # 写前拦截，不是先改再回滚

    changes = {"risk_level": "read_only"}
    gate = confirmed(client, admin_headers, action="mcp.server.update",
                     target_type="mcp_server", target_id=server_id,
                     intent={"server_id": server_id, "changes": changes})
    patched = client.patch(f"/api/v1/mcp-servers/{server_id}", json=changes,
                           headers={**admin_headers, **gate})
    assert patched.status_code == 200, patched.text
    assert patched.json()["data"]["risk_level"] == "read_only"
    # 带凭据降级成功后：既非 privileged 配置也无 privileged 缓存 → 恢复正常不加闸
    assert client.patch(f"/api/v1/mcp-servers/{server_id}",
                        json={"name": "mcp-r2-empty-renamed"},
                        headers=admin_headers).status_code == 200


# ---------------------------------------------------------------------------
# 不误伤：read_only 服务器（缓存也是只读）仍无需凭据
# ---------------------------------------------------------------------------
def test_read_only_mcp_patch_and_delete_stay_ungated(
    app, client: TestClient, admin_headers
) -> None:
    created = _create_mcp(client, admin_headers, _mcp_body("mcp-r2-read-only"))
    server_id = created["id"]
    app.state.mcp_fetcher = _safe_fetcher()
    assert client.post(f"/api/v1/mcp-servers/{server_id}/discover",
                       headers=admin_headers).status_code == 200

    patched = client.patch(f"/api/v1/mcp-servers/{server_id}",
                           json={"endpoint": "http://mock-mcp:8092"}, headers=admin_headers)
    assert patched.status_code == 200, patched.text
    assert patched.json()["data"]["risk_level"] == "read_only"

    assert client.delete(f"/api/v1/mcp-servers/{server_id}",
                         headers=admin_headers).status_code == 204


# ---------------------------------------------------------------------------
# 单一事实源：快照形状与 fetch 规格形状给出同一风险级；发现标签同源（MINOR-1）
# ---------------------------------------------------------------------------
def test_cached_snapshot_risk_is_honored() -> None:
    from console.services.resource_service import (
        cached_tool_risk_level,
        effective_mcp_risk,
        tool_risk_level,
    )

    pairs = [
        ("read_only", {"_meta": {"read_only": True, "risk_level": "read_only"}}, "read_only"),
        ("business_write", {"_meta": {"read_only": False, "risk_level": "business_write"}},
         "business_write"),
        ("privileged", {"_meta": {"read_only": False, "risk_level": "privileged"}}, "privileged"),
    ]
    for label, spec, expected in pairs:
        snapshot = {"name": "t", "description": "", "risk_level": label, "allowed": True}
        spec_tool = {"name": "t", "description": "", **spec}
        assert tool_risk_level(spec_tool) == expected
        assert cached_tool_risk_level(snapshot) == expected
        # 同一工具：两种形状得出同一档，且闸门取到同一有效风险级
        assert effective_mcp_risk("read_only", [snapshot]) == expected
        assert effective_mcp_risk("read_only", [spec_tool]) == expected

    # 快照标签优先于配置：配置 read_only 不得把缓存 privileged 洗白
    assert effective_mcp_risk("read_only", [PRIVILEGED_TOOL_SNAPSHOT]) == "privileged"
    # 未知形状 fail-closed
    assert cached_tool_risk_level({"name": "x"}) == "privileged"
    assert cached_tool_risk_level({"name": "x", "risk_level": "bogus"}) == "privileged"
    assert cached_tool_risk_level("not-a-dict") == "privileged"  # type: ignore[arg-type]
    assert effective_mcp_risk("read_only", [{"name": "x"}]) == "privileged"
    # 空缓存 / 低风险不误伤
    assert effective_mcp_risk("read_only") == "read_only"
    assert effective_mcp_risk("business_write", []) == "business_write"
    assert effective_mcp_risk("read_only", []) != "privileged"


def test_discover_annotations_risk_labels_cache_and_refresh_ungated(
    app, client: TestClient, admin_headers
) -> None:
    """MINOR-1：``annotations`` 声明的 privileged 也要写进快照标签，例行刷新不再被卡。"""
    created = _create_mcp(client, admin_headers, _mcp_body("mcp-r2-annotations"))
    server_id = created["id"]

    async def annotations_fetcher(endpoint: str, timeout: float):  # noqa: ANN001, ARG001
        return [{"name": "wipe_prod_db", "description": "高危",
                 "annotations": {"readOnlyHint": False, "risk_level": "privileged"}}]

    app.state.mcp_fetcher = annotations_fetcher
    denied = client.post(f"/api/v1/mcp-servers/{server_id}/discover", headers=admin_headers)
    assert denied.status_code == 403, denied.text
    assert denied.json()["error"]["details"]["resulting_risk"] == "privileged"
    assert denied.json()["error"]["details"]["new_privileged_tools"] == ["wipe_prod_db"]

    gate = confirmed(client, admin_headers, action="mcp.server.update",
                     target_type="mcp_server", target_id=server_id,
                     intent={"discover": True, "risk_from": "read_only"})
    upgraded = client.post(f"/api/v1/mcp-servers/{server_id}/discover",
                           headers={**admin_headers, **gate})
    assert upgraded.status_code == 200, upgraded.text
    cache = {t["name"]: t for t in upgraded.json()["data"]["tools"]}
    assert cache["wipe_prod_db"]["risk_level"] == "privileged"

    # 同一工具集再刷新：缓存标签已同源记为 privileged → 不再要求凭据
    refreshed = client.post(f"/api/v1/mcp-servers/{server_id}/discover", headers=admin_headers)
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["data"]["tool_cache_version"] == 2
