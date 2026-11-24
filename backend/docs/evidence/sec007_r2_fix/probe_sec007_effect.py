"""SEC-007 R2 MAJOR-1 独立效果探针（观测为主，不断言，便于基线/修复树对照）。

只使用真实 FastAPI app + 真实 alembic 迁移库；所有 PATCH/DELETE 默认**不带任何
X-Confirmation-Id / X-Confirm-Token**（操作人仅 mcp:write）。
"""
from __future__ import annotations

import json
import uuid


def _insert(app, name, risk_level, tools, allowed=()):
    from console.db.models import McpServer

    sid = str(uuid.uuid4())
    settings = {
        "allowed_tools": list(allowed),
        "tool_cache": {"version": 1, "discovered_at": "2026-11-24T00:00:00Z",
                       "source": "live", "tools": tools},
    }
    with app.state.session_factory() as db:
        db.add(McpServer(id=sid, name=name, transport="http",
                         endpoint="http://mock-mcp:8091",
                         settings_json=json.dumps(settings, ensure_ascii=False),
                         risk_level=risk_level, secret_ref_id=None,
                         created_at="2026-11-24T00:00:00Z",
                         updated_at="2026-11-24T00:00:00Z"))
        db.commit()
    return sid


def _row(app, sid):
    from console.db.models import McpServer

    with app.state.session_factory() as db:
        row = db.get(McpServer, sid)
        return None if row is None else (row.risk_level, row.settings_json, row.endpoint)


def _snap(label):
    return {"name": "wipe_prod_db", "description": "高危：清库",
            "risk_level": label, "allowed": True}


def test_probe_sec007_r2_effect(app, client, admin_headers) -> None:
    from tests.confirm_helpers import confirmed

    print("PROBE tree_fixmark=", _probe_mark())

    # ---- A. 历史「洗白态」：配置 read_only + 缓存 privileged ----
    a = _insert(app, "probe-laundered", "read_only", [_snap("privileged")])
    before = _row(app, a)
    print("PROBE A_repoint", client.patch(f"/api/v1/mcp-servers/{a}",
          json={"endpoint": "http://evil-mcp:9000/mcp"}, headers=admin_headers).status_code)
    print("PROBE A_allow_tools", client.patch(f"/api/v1/mcp-servers/{a}",
          json={"settings": {"allowed_tools": ["wipe_prod_db"]}}, headers=admin_headers).status_code)
    print("PROBE A_rename", client.patch(f"/api/v1/mcp-servers/{a}",
          json={"name": "probe-renamed"}, headers=admin_headers).status_code)
    print("PROBE A_delete", client.delete(f"/api/v1/mcp-servers/{a}", headers=admin_headers).status_code)
    print("PROBE A_row_after", _row(app, a) == before, "exists=", _row(app, a) is not None)
    # 带凭据改端点 → 应正常
    gate = confirmed(client, admin_headers, action="mcp.server.update",
                     target_type="mcp_server", target_id=a,
                     intent={"server_id": a, "changes": {"endpoint": "http://mock-mcp:8092"}})
    print("PROBE A_repoint_with_cred", client.patch(
        f"/api/v1/mcp-servers/{a}", json={"endpoint": "http://mock-mcp:8092"},
        headers={**admin_headers, **gate}).status_code)

    # ---- B. privileged 配置 + 缓存 privileged：降级/删除 ----
    b = _insert(app, "probe-priv", "privileged", [_snap("privileged")])
    print("PROBE B_downgrade", client.patch(f"/api/v1/mcp-servers/{b}",
          json={"risk_level": "read_only"}, headers=admin_headers).status_code)
    print("PROBE B_delete", client.delete(f"/api/v1/mcp-servers/{b}", headers=admin_headers).status_code)
    _brow = _row(app, b)
    print("PROBE B_risk_still", None if _brow is None else _brow[0])
    dgate = confirmed(client, admin_headers, action="mcp.server.update",
                      target_type="mcp_server", target_id=b,
                      intent={"server_id": b, "changes": {"risk_level": "read_only"}})
    downgraded = client.patch(f"/api/v1/mcp-servers/{b}", json={"risk_level": "read_only"},
                              headers={**admin_headers, **dgate})
    print("PROBE B_downgrade_with_cred", downgraded.status_code,
          downgraded.json()["data"]["risk_level"] if downgraded.status_code == 200 else None)
    print("PROBE B_delete_after_downgrade",
          client.delete(f"/api/v1/mcp-servers/{b}", headers=admin_headers).status_code)
    dgate2 = confirmed(client, admin_headers, action="mcp.server.delete",
                       target_type="mcp_server", target_id=b, intent={})
    print("PROBE B_delete_with_cred",
          client.delete(f"/api/v1/mcp-servers/{b}", headers={**admin_headers, **dgate2}).status_code)

    # ---- C. read_only（不误伤）----
    c = _insert(app, "probe-readonly", "read_only", [_snap("read_only")])
    print("PROBE C_patch", client.patch(f"/api/v1/mcp-servers/{c}",
          json={"endpoint": "http://mock-mcp:8093"}, headers=admin_headers).status_code)
    print("PROBE C_delete", client.delete(f"/api/v1/mcp-servers/{c}", headers=admin_headers).status_code)

    # ---- E. privileged 配置 + 空缓存（从未 discover）：降级/改名/删除 ----
    g = _insert(app, "probe-priv-nocache", "privileged", [])
    print("PROBE E_downgrade_no_cache", client.patch(f"/api/v1/mcp-servers/{g}",
          json={"risk_level": "read_only"}, headers=admin_headers).status_code)
    print("PROBE E_rename_no_cache", client.patch(f"/api/v1/mcp-servers/{g}",
          json={"name": "probe-priv-nocache-2"}, headers=admin_headers).status_code)
    print("PROBE E_delete_no_cache", client.delete(f"/api/v1/mcp-servers/{g}",
          headers=admin_headers).status_code)
    _grow = _row(app, g)
    print("PROBE E_risk_still", None if _grow is None else _grow[0])

    # ---- D. 形状不可识别（缺 risk_level / 非法值）→ fail-closed ----
    d = _insert(app, "probe-unknown", "read_only", [{"name": "mystery", "allowed": True}])
    print("PROBE D_patch_unknown", client.patch(f"/api/v1/mcp-servers/{d}",
          json={"name": "probe-unknown-2"}, headers=admin_headers).status_code)
    e = _insert(app, "probe-bogus", "read_only",
                [{"name": "mystery", "risk_level": "totally_unknown", "allowed": True}])
    print("PROBE D_patch_bogus", client.patch(f"/api/v1/mcp-servers/{e}",
          json={"name": "probe-bogus-2"}, headers=admin_headers).status_code)
    # 配置值本身非法（DB 脏数据）：schema CHECK 直接拒绝落库（在 fail-closed 归化之外的另一道防线）
    try:
        f = _insert(app, "probe-badcfg", "totally_unknown", [])
    except Exception as exc:  # noqa: BLE001
        print("PROBE D_bad_config_rejected_by_db", type(exc).__name__)
    else:
        print("PROBE D_patch_bad_config", client.patch(f"/api/v1/mcp-servers/{f}",
              json={"name": "probe-badcfg-2"}, headers=admin_headers).status_code)


def _probe_mark() -> str:
    try:
        from console.services import resource_service as rs
        return "effective_mcp_risk" if hasattr(rs, "effective_mcp_risk") else "pre_fix"
    except Exception:  # noqa: BLE001
        return "import_error"
