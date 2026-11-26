"""B-04 配置中心：三级继承、生命周期、对账与回滚。"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest

from console.db.models import ConfigVersion, Runtime, RuntimeGroup, RuntimeGroupMember
from console.services import config_service
from shared.protocols.config_schema import default_runtime_config


def now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def make_runtime(app, name: str = "rt-config") -> str:
    runtime_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        db.add(
            Runtime(
                id=runtime_id,
                node_id=None,
                name=name,
                status="online",
                runtime_version="0.1.0",
                protocol_version="1.0",
                capabilities_json="[]",
                created_at=now(),
                updated_at=now(),
            )
        )
        db.commit()
    return runtime_id


def publish_body(app, *, scope_type: str, scope_id: str, body: dict, name: str) -> str:
    with app.state.session_factory() as db:
        template = config_service.create_template(
            db, name=name, scope_type=scope_type, scope_id=scope_id, body=body, created_by=None
        )
        version = config_service.create_version(
            db, template_id=template.id, body=body, change_summary="test", created_by=None
        )
        config_service.validate_version(db, version.id)
        config_service.publish_version(db, version_id=version.id, publisher_id="system")
        db.commit()
        return version.id


def test_company_default_is_created_once(app) -> None:
    runtime_id = make_runtime(app)
    with app.state.session_factory() as db:
        layers = config_service.runtime_layers(db, runtime_id)
        db.commit()
    assert len(layers) == 1
    assert layers[0].scope_type == "global"
    with app.state.session_factory() as db:
        # 幂等：再次调用不产生第二个 global 模板
        config_service.ensure_company_default(db)
        db.commit()
        from sqlalchemy import func, select

        from console.db.models import ConfigTemplate

        count = db.scalar(
            select(func.count()).select_from(ConfigTemplate).where(
                ConfigTemplate.scope_type == "global"
            )
        )
    assert count == 1


def _body(**runner_overrides) -> dict:
    body = default_runtime_config()
    body["runner"].update(runner_overrides)
    return body


def test_three_level_inheritance_effective_config(app) -> None:
    runtime_id = make_runtime(app)
    with app.state.session_factory() as db:
        group = RuntimeGroup(id="g-1", name="group-1", description="", created_at=now())
        db.add(group)
        db.add(RuntimeGroupMember(group_id="g-1", runtime_id=runtime_id))
        db.commit()
    config_service_result = None
    publish_body(
        app, scope_type="runtime_group", scope_id="g-1", name="group-template",
        body={"runner": {"max_tool_rounds": 2}},
    )
    publish_body(
        app, scope_type="runtime", scope_id=runtime_id, name="runtime-template",
        body={"runner": {"max_model_calls": 3}},
    )
    with app.state.session_factory() as db:
        detail = config_service.effective_config_detail(db, runtime_id)
        db.commit()
    scopes = [layer["scope_type"] for layer in detail["layers"]]
    assert scopes == ["global", "runtime_group", "runtime"]
    body = detail["body"]
    assert body["runner"]["max_model_calls"] == 3
    assert body["runner"]["max_tool_rounds"] == 2
    # 公司默认的其余字段保留
    assert body["provider"]["model"] == default_runtime_config()["provider"]["model"]
    config_service_result = detail["sha256"]
    assert config_service_result == config_service.body_sha256(body)


def test_version_lifecycle_and_illegal_transition(app) -> None:
    runtime_id = make_runtime(app)
    with app.state.session_factory() as db:
        template = config_service.create_template(
            db, name="lifecycle", scope_type="runtime", scope_id=runtime_id,
            body=default_runtime_config(), created_by=None,
        )
        version = config_service.create_version(
            db, template_id=template.id, body=default_runtime_config(),
            change_summary="v1", created_by=None,
        )
        assert version.status == "draft"
        assert config_service.validate_version(db, version.id).valid
        assert version.status == "validated"
        published, affected = config_service.publish_version(
            db, version_id=version.id, publisher_id="system"
        )
        assert published.status == "published"
        assert runtime_id in affected
        assert config_service.version_lifecycle(published) == "published"
        config_service.mark_applying(db, runtime_id, version.id)
        assert config_service.version_lifecycle(version) == "applying"
        config_service.mark_applied(db, runtime_id, version.id)
        assert config_service.version_lifecycle(version) == "applied"
        db.commit()

    with pytest.raises(Exception):
        with app.state.session_factory() as db:
            version = db.get(ConfigVersion, published.id)
            config_service.transition_version(version, "draft")


def test_mark_failed_and_rollback_to_last_good(app) -> None:
    runtime_id = make_runtime(app)
    v1 = publish_body(
        app, scope_type="runtime", scope_id=runtime_id, name="rt-template",
        body=default_runtime_config(),
    )
    with app.state.session_factory() as db:
        config_service.mark_applied(db, runtime_id, v1)
        db.commit()
    v2_body = default_runtime_config()
    v2_body["runner"]["max_model_calls"] = 1
    with app.state.session_factory() as db:
        # 同一模板创建第二个版本
        template_id = db.get(ConfigVersion, v1).template_id
        v2 = config_service.create_version(
            db, template_id=template_id, body=v2_body, change_summary="v2", created_by=None
        )
        config_service.validate_version(db, v2.id)
        config_service.publish_version(db, version_id=v2.id, publisher_id="system")
        config_service.mark_failed(db, runtime_id, v2.id, error_code="CONFIG_SCHEMA_INVALID")
        db.commit()
        v2_id = v2.id

    with app.state.session_factory() as db:
        result = config_service.rollback_runtime(db, runtime_id, None)
        db.commit()
        runtime = db.get(Runtime, runtime_id)
        rolled = db.get(ConfigVersion, v2_id)
        assert result["target_version_id"] == v1
        assert runtime.desired_version_id == v1
        assert rolled.apply_status == "rolled_back"


def test_reconcile_view_reports_drift(app) -> None:
    runtime_id = make_runtime(app)
    v1 = publish_body(
        app, scope_type="runtime", scope_id=runtime_id, name="drift",
        body=default_runtime_config(),
    )
    with app.state.session_factory() as db:
        config_service.set_desired(db, runtime_id, v1)
        db.commit()
        view = config_service.reconcile_view(db, runtime_id)
        db.commit()
    assert view["has_drift"] is True
    assert view["reconcile_status"] == "pending"
    assert view["desired_manifest"]["version_id"] == v1

    with app.state.session_factory() as db:
        config_service.mark_applied(db, runtime_id, v1)
        db.commit()
        view = config_service.reconcile_view(db, runtime_id)
        db.commit()
    assert view["has_drift"] is False
    assert view["reconcile_status"] == "in_sync"


def test_desired_manifest_change_classification(app) -> None:
    runtime_id = make_runtime(app)
    body = default_runtime_config()
    v1 = publish_body(
        app, scope_type="runtime", scope_id=runtime_id, name="classify-1", body=body
    )
    with app.state.session_factory() as db:
        config_service.mark_applied(db, runtime_id, v1)
        db.commit()
    changed = default_runtime_config()
    changed["runner"]["max_model_calls"] = 1
    with app.state.session_factory() as db:
        template_id = db.get(ConfigVersion, v1).template_id
        v2 = config_service.create_version(
            db, template_id=template_id, body=changed, change_summary="hot", created_by=None
        )
        config_service.validate_version(db, v2.id)
        config_service.publish_version(db, version_id=v2.id, publisher_id="system")
        db.commit()
        manifest = config_service.desired_manifest(db, runtime_id)
    assert manifest["change_class"] == "hot_reload"
    assert manifest["version_id"] == v2.id
    assert "runner.max_model_calls" in manifest["changed_paths"]
