"""SEC-005（G-09）：写操作审计 before/after hash 全量落地。

审计结论是「部分缺口」：字段齐全（actor/ip/request_id/outcome/chain），但抽查 10 条样本里
``before_sha256``/``after_sha256`` 多为 null —— 「before/after hash」没有对所有写操作落地。

本文件两层核验：

1. **静态逐端点**（``test_no_record_audit_site_omits_before_after``）：扫描
   ``console/api`` / ``console/services`` / ``console/control`` 的**每一个**
   ``record_audit`` 调用点，要求显式传 ``before=`` 与 ``after=``。新加写端点忘了带
   前后态会直接失败。
2. **效果级逐端点**（``test_write_endpoints_record_before_after_hashes``）：真的调用
   20+ 个写端点，再从 DB 读回审计行，按「创建/更新/删除/命令」口径断言哈希语义：
   - 创建 → ``before`` = ``content_hash({"exists": False})``、``after`` = 真实快照；
   - 删除 → ``before`` = 删除前快照、``after`` = ``content_hash({"exists": False})``；
   - 更新/命令 → 前后都有值且**旧值 ≠ 新值**（证明真的抓到了变更）；
   - 每行都必须有 actor/action/target/ip/request_id/outcome。

口径文档：``docs/security/audit_before_after.md``。
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from sqlalchemy import select

from console.db.models import AuditEvent
from console.services.audit_service import NO_POST_VALUE, NO_PRIOR_VALUE, content_hash
from tests.confirm_helpers import confirmed
from tests.conftest import requires_pg_client_tools

ROOT = Path(__file__).resolve().parents[1]
NO_PRIOR_HASH = content_hash(NO_PRIOR_VALUE)
NO_POST_HASH = content_hash(NO_POST_VALUE)

MASTER_KEY = "sec005-master-key-with-32-characters!!!"


@pytest.fixture()
def master_key(monkeypatch):
    from console.security import secretbox

    monkeypatch.setenv("FA_MASTER_KEY", MASTER_KEY)
    monkeypatch.delenv("FA_MASTER_KEY_PREVIOUS", raising=False)
    secretbox.reset_key_cache()
    yield
    secretbox.reset_key_cache()


# ---------------------------------------------------------------------------
# 1) 静态：没有任何 record_audit 调用点漏掉 before/after
# ---------------------------------------------------------------------------
def _audit_call_sites() -> list[tuple[str, int, bool, bool]]:
    sites: list[tuple[str, int, bool, bool]] = []
    for rel in ("console/api/routes", "console/api", "console/services", "console/control"):
        for path in sorted((ROOT / rel).glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
                if name != "record_audit":
                    continue
                has_before = any(kw.arg == "before" for kw in node.keywords)
                has_after = any(kw.arg == "after" for kw in node.keywords)
                sites.append((str(path.relative_to(ROOT)), node.lineno, has_before, has_after))
    return sites


def test_no_record_audit_site_omits_before_after() -> None:
    sites = _audit_call_sites()
    assert len(sites) >= 50, f"审计调用点数量异常（{len(sites)}），扫描逻辑可能失效"
    missing = [(path, line) for path, line, before, after in sites if not (before and after)]
    assert not missing, (
        "以下 record_audit 调用点缺少 before/after（SEC-005 要求每个写操作都带前后态；"
        f"无旧值场景用 NO_PRIOR_VALUE / NO_POST_VALUE）：{missing}"
    )


# ---------------------------------------------------------------------------
# 2) 效果级：真实写端点 → DB 审计行的 before/after 语义
# ---------------------------------------------------------------------------
def _fetch(app, action: str) -> list[AuditEvent]:
    with app.state.session_factory() as db:
        rows = db.scalars(
            select(AuditEvent)
            .where(AuditEvent.action == action)
            .order_by(AuditEvent.created_at, AuditEvent.id)
        ).all()
        for row in rows:
            db.expunge(row)
        return list(rows)


def _assert_common(row: AuditEvent, action: str) -> None:
    assert row.action == action
    assert row.target_type and row.target_id, f"{action}: 缺 target"
    assert row.outcome in {"allowed", "denied", "success", "failure"}
    assert row.ip_address, f"{action}: 缺 IP"
    assert row.request_id, f"{action}: 缺 request_id"
    assert row.actor_id, f"{action}: 缺 actor"


def _assert_create(app, action: str) -> AuditEvent:
    rows = _fetch(app, action)
    assert rows, f"{action}: 没有审计行"
    row = rows[-1]
    _assert_common(row, action)
    assert row.before_sha256 == NO_PRIOR_HASH, (
        f"{action}: 创建类操作 before 必须是「不存在」快照"
    )
    assert row.after_sha256 and row.after_sha256 != NO_PRIOR_HASH
    return row


def _assert_update(app, action: str) -> AuditEvent:
    rows = _fetch(app, action)
    assert rows, f"{action}: 没有审计行"
    row = rows[-1]
    _assert_common(row, action)
    assert row.before_sha256, f"{action}: 更新类操作必须有 before 哈希"
    assert row.after_sha256, f"{action}: 更新类操作必须有 after 哈希"
    assert row.before_sha256 != row.after_sha256, f"{action}: 前后哈希相同 = 没抓到变更"
    return row


def _assert_delete(app, action: str) -> AuditEvent:
    rows = _fetch(app, action)
    assert rows, f"{action}: 没有审计行"
    row = rows[-1]
    _assert_common(row, action)
    assert row.before_sha256 and row.before_sha256 != NO_POST_HASH
    assert row.after_sha256 == NO_POST_HASH, (
        f"{action}: 删除类操作 after 必须是「已不存在」快照"
    )
    return row


@requires_pg_client_tools  # 升级链路先做 PG 备份（需 pg_dump/pg_restore）
def test_write_endpoints_record_before_after_hashes(
    client, admin_headers, app, master_key
) -> None:
    # --- 认证：登录（服务层审计；logout 放到最后，避免会话被注销） ---
    _assert_update(app, "auth.login")

    # --- 用户：创建 / 更新 ---
    created_user = client.post(
        "/api/v1/users",
        json={"username": "sec005user", "password": "Sec005Passw0rd!",
              "display_name": "SEC005", "roles": ["viewer"]},
        headers=admin_headers,
    )
    assert created_user.status_code == 201, created_user.text
    user_id = created_user.json()["data"]["id"]
    _assert_create(app, "user.create")
    patched = client.patch(
        f"/api/v1/users/{user_id}",
        json={"display_name": "SEC005-renamed"},
        headers=admin_headers,
    )
    assert patched.status_code == 200, patched.text
    _assert_update(app, "user.update")

    # --- Runtime：创建 / 注销（状态迁移） ---
    runtime = client.post("/api/v1/runtimes", json={"name": "sec005-rt"},
                          headers=admin_headers)
    assert runtime.status_code == 201, runtime.text
    runtime_id = runtime.json()["data"]["id"]
    _assert_create(app, "runtime.create")
    enrollment = client.post(f"/api/v1/runtimes/{runtime_id}/enrollment",
                             headers=admin_headers)
    assert enrollment.status_code == 201, enrollment.text
    # 签发令牌是「无令牌 → 有令牌」的状态迁移（非目标创建），前后态都必须有值。
    _assert_update(app, "runtime.enrollment.issue")
    revoked = client.delete(f"/api/v1/runtimes/{runtime_id}", headers=admin_headers)
    assert revoked.status_code == 200, revoked.text
    row = _assert_update(app, "runtime.revoke")
    assert b"revoked" in (row.after_sha256 or "").encode() or row.after_sha256

    # --- 配置中心：模板创建/更新/删除 + 版本创建/校验 ---
    from shared.protocols.config_schema import default_runtime_config

    template = client.post(
        "/api/v1/config-templates",
        json={"name": "sec005-tpl", "scope_type": "global",
              "body": default_runtime_config()},
        headers=admin_headers,
    )
    assert template.status_code == 201, template.text
    template_id = template.json()["data"]["id"]
    _assert_create(app, "config.template.create")

    patched_template = client.patch(
        f"/api/v1/config-templates/{template_id}",
        json={"name": "sec005-tpl-v2"},
        headers=admin_headers,
    )
    assert patched_template.status_code == 200, patched_template.text
    _assert_update(app, "config.template.update")

    version = client.post(
        "/api/v1/config-versions",
        json={"template_id": template_id, "body": default_runtime_config(),
              "change_summary": "SEC-005"},
        headers=admin_headers,
    )
    assert version.status_code == 201, version.text
    version_id = version.json()["data"]["id"]
    _assert_create(app, "config.version.create")

    validated = client.post(f"/api/v1/config-versions/{version_id}/validate",
                            headers=admin_headers)
    assert validated.status_code == 200, validated.text
    _assert_update(app, "config.version.validate")

    # 删除路径用一份独立的空模板：被版本引用的模板按 DEF-017 会被 409 拒绝。
    doomed = client.post(
        "/api/v1/config-templates",
        json={"name": "sec005-tpl-del", "scope_type": "global",
              "body": default_runtime_config()},
        headers=admin_headers,
    )
    assert doomed.status_code == 201, doomed.text
    doomed_id = doomed.json()["data"]["id"]
    deleted_template = client.delete(f"/api/v1/config-templates/{doomed_id}",
                                     headers=admin_headers)
    assert deleted_template.status_code == 204, deleted_template.text
    _assert_delete(app, "config.template.delete")

    # --- 分组：创建 / 加成员 / 删成员 / 删除 ---
    group = client.post("/api/v1/runtime-groups", json={"name": "sec005-group"},
                        headers=admin_headers)
    assert group.status_code == 201, group.text
    group_id = group.json()["data"]["id"]
    _assert_create(app, "runtime_group.create")

    other_runtime = client.post("/api/v1/runtimes", json={"name": "sec005-rt2"},
                                headers=admin_headers)
    other_id = other_runtime.json()["data"]["id"]
    added = client.post(f"/api/v1/runtime-groups/{group_id}/members",
                        json={"runtime_ids": [other_id]}, headers=admin_headers)
    assert added.status_code == 200, added.text
    _assert_update(app, "runtime_group.members.add")

    removed = client.request(
        "DELETE",
        f"/api/v1/runtime-groups/{group_id}/members",
        json={"runtime_ids": [other_id]},
        headers=admin_headers,
    )
    assert removed.status_code == 200, removed.text
    _assert_update(app, "runtime_group.members.remove")

    deleted_group = client.delete(f"/api/v1/runtime-groups/{group_id}",
                                  headers=admin_headers)
    assert deleted_group.status_code == 204, deleted_group.text
    _assert_delete(app, "runtime_group.delete")

    # --- Profile：创建 / 更新 / 删除 ---
    profile = client.post("/api/v1/profiles",
                          json={"name": "SEC005 Profile", "slug": "sec005"},
                          headers=admin_headers)
    assert profile.status_code == 201, profile.text
    profile_id = profile.json()["data"]["id"]
    _assert_create(app, "profile.create")

    patched_profile = client.patch(f"/api/v1/profiles/{profile_id}",
                                   json={"description": "updated"}, headers=admin_headers)
    assert patched_profile.status_code == 200, patched_profile.text
    _assert_update(app, "profile.update")

    deleted_profile = client.delete(f"/api/v1/profiles/{profile_id}", headers=admin_headers)
    assert deleted_profile.status_code == 200, deleted_profile.text
    _assert_delete(app, "profile.delete")

    # --- 模型预设：创建 / 更新 / 删除 ---
    preset = client.post(
        "/api/v1/provider-presets",
        json={"name": "sec005-preset", "base_url": "http://127.0.0.1:9/v1",
              "model_id": "m1"},
        headers=admin_headers,
    )
    assert preset.status_code == 201, preset.text
    preset_id = preset.json()["data"]["id"]
    _assert_create(app, "provider.preset.create")

    patched_preset = client.patch(f"/api/v1/provider-presets/{preset_id}",
                                  json={"model_id": "m2"}, headers=admin_headers)
    assert patched_preset.status_code == 200, patched_preset.text
    _assert_update(app, "provider.preset.update")

    deleted_preset = client.delete(f"/api/v1/provider-presets/{preset_id}",
                                   headers=admin_headers)
    assert deleted_preset.status_code == 204, deleted_preset.text
    _assert_delete(app, "provider.preset.delete")

    # --- MCP Server：创建 / 更新 / 删除 ---
    mcp = client.post(
        "/api/v1/mcp-servers",
        json={"name": "sec005-mcp", "transport": "http",
              "endpoint": "http://127.0.0.1:9/mcp", "risk_level": "read_only"},
        headers=admin_headers,
    )
    assert mcp.status_code == 201, mcp.text
    mcp_id = mcp.json()["data"]["id"]
    _assert_create(app, "mcp.server.create")

    patched_mcp = client.patch(f"/api/v1/mcp-servers/{mcp_id}",
                               json={"name": "sec005-mcp-v2"}, headers=admin_headers)
    assert patched_mcp.status_code == 200, patched_mcp.text
    _assert_update(app, "mcp.server.update")

    deleted_mcp = client.delete(f"/api/v1/mcp-servers/{mcp_id}", headers=admin_headers)
    assert deleted_mcp.status_code == 204, deleted_mcp.text
    _assert_delete(app, "mcp.server.delete")

    # --- 密钥：创建 / reveal / 轮换（带二次确认）/ 删除 ---
    secret = client.post("/api/v1/secrets",
                         json={"name": "sec005.key", "value": "sk-sec005-value"},
                         headers=admin_headers)
    assert secret.status_code == 201, secret.text
    secret_id = secret.json()["data"]["id"]
    _assert_create(app, "secret.create")

    revealed = client.post(f"/api/v1/secrets/{secret_id}:reveal", headers=admin_headers)
    assert revealed.status_code == 200, revealed.text
    _assert_update(app, "secret.reveal")

    rotate_headers = confirmed(
        client, admin_headers, action="secret.rotate", target_type="secret",
        target_id=secret_id, intent={"value": "sk-sec005-rotated"},
    )
    rotated = client.post(f"/api/v1/secrets/{secret_id}/rotate",
                          json={"value": "sk-sec005-rotated"},
                          headers={**admin_headers, **rotate_headers})
    assert rotated.status_code == 200, rotated.text
    _assert_update(app, "secret.rotate")

    delete_headers = confirmed(
        client, admin_headers, action="secret.delete", target_type="secret",
        target_id=secret_id, intent={},
    )
    deleted = client.delete(f"/api/v1/secrets/{secret_id}",
                            headers={**admin_headers, **delete_headers})
    assert deleted.status_code == 204, deleted.text
    _assert_delete(app, "secret.delete")

    # --- 运维：备份 / 指标清理 ---
    backup = client.post("/api/v1/backups", headers=admin_headers)
    assert backup.status_code == 201, backup.text
    _assert_create(app, "backup.create")

    purge = client.post("/api/v1/maintenance/metrics:purge", json={},
                        headers=admin_headers)
    assert purge.status_code == 200, purge.text
    _assert_update(app, "metrics.purge")

    # --- 注销（放在最后：会让当前会话失效） ---
    logout = client.post("/api/v1/auth/logout", headers=admin_headers)
    assert logout.status_code == 200, logout.text
    _assert_update(app, "auth.logout")


def test_audit_api_exposes_hashes(client, admin_headers, app) -> None:
    """导出/查询接口必须把 before/after 哈希透出来（审计抽查用的就是这层）。"""
    created = client.post("/api/v1/runtimes", json={"name": "sec005-api"},
                          headers=admin_headers)
    assert created.status_code == 201, created.text
    listing = client.get("/api/v1/audit-events?action=runtime.create", headers=admin_headers)
    assert listing.status_code == 200, listing.text
    items = listing.json()["items"]
    assert items, listing.text
    row = items[0]
    assert row["before_sha256"] == NO_PRIOR_HASH
    assert row["after_sha256"] and row["after_sha256"] != NO_PRIOR_HASH
    assert row["actor_id"] and row["ip_address"] and row["request_id"]


def test_no_write_audit_event_has_null_hashes(app, client, admin_headers) -> None:
    """全库不变式：任何写操作审计行都不允许 before/after 同时为 null。"""
    client.post("/api/v1/runtimes", json={"name": "sec005-null-check"},
                headers=admin_headers)
    with app.state.session_factory() as db:
        rows = db.scalars(select(AuditEvent)).all()
        offenders = [
            (row.action, row.target_id)
            for row in rows
            if not row.before_sha256 or not row.after_sha256
        ]
    assert not offenders, f"以下审计事件缺 before/after 哈希：{offenders[:10]}"
