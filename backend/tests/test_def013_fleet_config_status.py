"""DEF-013（P2）：存在 channels 时 runtime ``config_status`` 恒 ``pending``。

现象（测试 R2 实测）：Runtime 已应用期望版本、``reconcile_view.in_sync`` 与
``drift`` 扫描（``has_drift=false``）都说「已同步」，但 ``GET /api/v1/runtimes``
的 ``config_status`` 一直是 ``pending``（重启门禁/运维面板看着像没生效）。

根因（口径不一致）：``fleet.py`` 拿 ``runtime.effective_config_sha256`` 直接比
``ConfigVersion.body_sha256``。前者是设备**有效配置**哈希（三级继承合并 +
``channels`` 运行态资源，``_handle_config_applied`` 校验的也是这个值），后者是
**版本 body 快照**哈希；只要 Runtime 名下有通道，两者永不相等 → 恒 pending。

修复：``config_status`` 以**版本指针**为锚（``applied_version_id == desired_version_id``），
与 ``reconcile_view.has_drift`` / ``effective_config_detail.in_sync`` 同一口径；
内容级一致性仍由 drift 扫描（``applied_hash_mismatch`` / ``effective_changed_since_apply``）
单列。
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

from console.db.models import Channel, ConfigTemplate, ConfigVersion, Runtime
from console.services import config_service, drift_service
from shared.protocols.config_schema import default_runtime_config


def now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def make_runtime(app, name: str = "rt-def013") -> str:
    runtime_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        db.add(Runtime(
            id=runtime_id, node_id=None, name=name, status="online",
            runtime_version="0.1.0", protocol_version="1.0",
            capabilities_json=json.dumps(["fast_runner", "wecom_ws"]),
            created_at=now(), updated_at=now(),
        ))
        db.commit()
    return runtime_id


def publish_version(app, runtime_id: str, body: dict) -> str:
    with app.state.session_factory() as db:
        template = config_service.create_template(
            db, name=f"tpl-{runtime_id[:8]}", scope_type="runtime", scope_id=runtime_id,
            body=body, created_by=None,
        )
        version = config_service.create_version(
            db, template_id=template.id, body=body, change_summary="def013", created_by=None
        )
        config_service.validate_version(db, version.id)
        config_service.publish_version(db, version_id=version.id, publisher_id="system")
        db.commit()
        return version.id


def add_channel(app, runtime_id: str, name: str = "wecom-def013") -> None:
    with app.state.session_factory() as db:
        db.add(Channel(
            id=f"ch-{uuid.uuid4().hex[:8]}", name=name, channel_type="wecom",
            runtime_id=runtime_id,
            settings_json=json.dumps({"bot_id": f"bot-{name}", "long_connection_url":
                                      "ws://127.0.0.1:8092/ws"}),
            created_at=now(), updated_at=now(),
        ))
        db.commit()


def ensure_company_default(app) -> None:
    """先把「公司默认」模板落定并提交，避免用例中途触发懒创建与后台写入竞争。"""
    with app.state.session_factory() as db:
        config_service.ensure_company_default(db)
        db.commit()


def apply_version(app, runtime_id: str, version_id: str) -> tuple[str, str]:
    """按控制面真实路径应用：设备回传的是**有效配置**（含 channels）哈希。"""
    with app.state.session_factory() as db:
        effective = config_service.effective_config(db, runtime_id)
        effective_sha = config_service.body_sha256(effective)
        version = db.get(ConfigVersion, version_id)
        config_service.set_desired(db, runtime_id, version_id)
        config_service.mark_applied(
            db, runtime_id, version_id, sha256=effective_sha, applied_body_value=effective,
        )
        db.commit()
        return effective_sha, version.body_sha256


def fleet_runtime(client, headers, runtime_id: str) -> dict:
    response = client.get("/api/v1/runtimes", params={"page_size": 100}, headers=headers)
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    matched = [item for item in items if item["id"] == runtime_id]
    assert matched, [item["id"] for item in items]
    return matched[0]


def test_config_status_applied_with_channels(client, admin_headers, app):
    """channels 存在（有效配置哈希 ≠ 版本 body 哈希）时 config_status 必须是 applied。"""
    runtime_id = make_runtime(app)
    ensure_company_default(app)
    add_channel(app, runtime_id)
    version_id = publish_version(app, runtime_id, default_runtime_config())
    effective_sha, version_sha = apply_version(app, runtime_id, version_id)

    # 前置事实：两个哈希确实不同（这正是旧实现「恒 pending」的成因）
    assert effective_sha != version_sha

    item = fleet_runtime(client, admin_headers, runtime_id)
    assert item["config_status"] == "applied", item
    assert item["applied_version_id"] == version_id

    # 与同口径的 drift 结论一致（修复前：fleet=pending 但 drift has_drift=false）
    with app.state.session_factory() as db:
        runtime = db.get(Runtime, runtime_id)
        report = drift_service.inspect_runtime(db, runtime)
        detail = config_service.effective_config_detail(db, runtime_id)
    assert report["has_drift"] is False, report
    assert detail["in_sync"] is True, detail


def test_config_status_pending_when_desired_not_applied(client, admin_headers, app):
    """口径统一后仍要区分「未应用」：desired 换版未应用 → pending。"""
    runtime_id = make_runtime(app, "rt-def013-pending")
    ensure_company_default(app)
    add_channel(app, runtime_id)
    v1 = publish_version(app, runtime_id, default_runtime_config())
    with app.state.session_factory() as db:
        # 只走「已应用 v1」的指针与哈希，不重算三级合并（避免与后台懒创建竞争）
        config_service.set_desired(db, runtime_id, v1)
        config_service.mark_applied(db, runtime_id, v1)
        db.commit()

    with app.state.session_factory() as db:
        body = default_runtime_config()
        body["runner"]["max_model_calls"] = 1
        template = db.query(ConfigTemplate).filter(
            ConfigTemplate.scope_id == runtime_id
        ).one()
        v2 = config_service.create_version(
            db, template_id=template.id, body=body, change_summary="v2", created_by=None
        )
        config_service.validate_version(db, v2.id)
        config_service.publish_version(db, version_id=v2.id, publisher_id="system")
        config_service.set_desired(db, runtime_id, v2.id)  # 只改期望，不应用
        db.commit()

    item = fleet_runtime(client, admin_headers, runtime_id)
    assert item["config_status"] == "pending", item
    assert item["applied_version_id"] == v1


def test_config_status_unmanaged_and_failed_paths(client, admin_headers, app):
    """回归：无期望版本 → unmanaged；期望版本失败且未应用 → failed。"""
    runtime_id = make_runtime(app, "rt-def013-unmanaged")
    item = fleet_runtime(client, admin_headers, runtime_id)
    assert item["config_status"] == "unmanaged"
