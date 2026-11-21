"""DEF-001/DEF-002 回归：回滚 / effective / 漂移必须以**指针版本的真实 body** 为准。

缺陷（阶段三测试 R1，P1/P2）：
- 发布 v2 → 发布坏 v4（不可达 provider）→ 回滚 target=v1，API 返回 202、
  ``applied_version_id``/``desired_version_id`` = v1，但 ``config:effective``、
  ``desired_manifest.sha256``、``CONFIG_FETCH`` 下发的 body、漂移计算仍取
  「模板最新已发布」= v4 → 指针=v1、内容=v4，Runtime 落盘坏配置，reconcile 报 in_sync。

修复：``runtime_layers()`` 以 Runtime 的 desired/applied 指针为锚（其余层仍取最新已发布）。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from console.control import handlers
from console.db.models import ConfigTemplate, ConfigVersion, Runtime
from console.services import config_service
from shared.protocols.config_schema import default_runtime_config
from shared.protocols.envelope import Envelope, EnvelopeType


def now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def make_runtime(app, name: str = "rt-def001") -> str:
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


def _body(**runner) -> dict:
    body = default_runtime_config()
    body["runner"].update(runner)
    return body


def publish_version(app, runtime_id: str, body: dict, template_name: str) -> tuple[str, str]:
    """按 runtime 范围建模板并发布 v1；返回 (template_id, version_id)。"""
    with app.state.session_factory() as db:
        template = config_service.create_template(
            db, name=template_name, scope_type="runtime", scope_id=runtime_id,
            body=body, created_by=None,
        )
        version = config_service.create_version(
            db, template_id=template.id, body=body, change_summary=template_name, created_by=None
        )
        config_service.validate_version(db, version.id)
        config_service.publish_version(db, version_id=version.id, publisher_id="system")
        db.commit()
        return template.id, version.id


def publish_next(app, template_id: str, body: dict, summary: str) -> str:
    with app.state.session_factory() as db:
        version = config_service.create_version(
            db, template_id=template_id, body=body, change_summary=summary, created_by=None
        )
        config_service.validate_version(db, version.id)
        config_service.publish_version(db, version_id=version.id, publisher_id="system")
        db.commit()
        return version.id


def test_rollback_serves_target_body_not_latest_published(app) -> None:
    """回滚到 v1 后：effective/manifest/evaluated/CONFIG_FETCH 全部是 v1 的真实 body。"""
    runtime_id = make_runtime(app)
    body_v1 = _body(max_model_calls=2)
    template_id, v1 = publish_version(app, runtime_id, body_v1, "rollback-tpl")

    good_v2_body = _body(max_model_calls=3)
    v2 = publish_next(app, template_id, good_v2_body, "v2")
    with app.state.session_factory() as db:
        config_service.mark_applied(db, runtime_id, v2)
        db.commit()

    # 坏 v4：provider 指向不可达地址 + 不存在的模型（tester 场景）
    bad_body = _body(max_model_calls=9)
    bad_body["provider"] = {**bad_body["provider"], "base_url": "http://127.0.0.1:9/v1",
                            "model": "no-such-model"}
    v4 = publish_next(app, template_id, bad_body, "v4-bad")
    with app.state.session_factory() as db:
        config_service.mark_applied(db, runtime_id, v4)
        db.commit()
        latest = config_service._latest_published(db, db.get(ConfigTemplate, template_id))
        # 前提：最新已发布确实是 v4（否则本用例无意义）
        assert latest is not None and latest.id == v4

    with app.state.session_factory() as db:
        result = config_service.rollback_runtime(db, runtime_id, v1)
        db.commit()
        runtime = db.get(Runtime, runtime_id)
        assert runtime.desired_version_id == v1, "回滚必须把 desired 指针指向目标版本"

        detail = config_service.effective_config_detail(db, runtime_id)
        assert detail["body"] == body_v1, "生效配置内容必须是 v1 的真实 body（不是 v4）"
        v1_row = db.get(ConfigVersion, v1)
        assert detail["sha256"] == config_service.body_sha256(body_v1)
        assert detail["sha256"] == v1_row.body_sha256, "v1 body 哈希必须与版本快照一致"
        assert detail["desired_version_id"] == v1
        assert detail["in_sync"] is False, "Runtime 仍跑着 v4，必须报未同步"

        manifest = result["desired_manifest"]
        assert manifest["version_id"] == v1
        assert manifest["sha256"] == detail["sha256"], "desired_manifest.sha256 必须是 v1 内容哈希"
        assert manifest["version_sha256"] == v1_row.body_sha256

        reconcile = config_service.reconcile_view(db, runtime_id)
        assert reconcile["desired_version_id"] == v1
        assert reconcile["applied_version_id"] == v4
        assert reconcile["evaluated_sha256"] == detail["sha256"]
        assert reconcile["has_drift"] is True, "回滚后必须检测到漂移（applied 仍是 v4）"

        # Runtime 实际拉取（CONFIG_FETCH）下发的 body 必须等于 v1
        ack = handlers._handle_config_fetch(
            db,
            device_type="runtime",
            device_id=runtime_id,
            envelope=Envelope(type=EnvelopeType.CONFIG_FETCH, payload={"version_id": v1}),
            settings=app.state.settings,
        )
        fetched = ack.payload["result"]
        assert fetched["version_id"] == v1
        assert fetched["body"] == body_v1, "Runtime 落盘内容必须是 v1（回滚静默失效的复现点）"
        assert fetched["sha256"] == detail["sha256"]

        # Runtime 应用并回报后：in_sync 且 applied 内容哈希与期望一致
        config_service.mark_applied(db, runtime_id, v1)
        db.commit()
        runtime = db.get(Runtime, runtime_id)
        runtime.effective_config_sha256 = detail["sha256"]
        db.add(runtime)
        db.commit()
        detail_after = config_service.effective_config_detail(db, runtime_id)
        assert detail_after["in_sync"] is True
        assert detail_after["applied_sha256"] == detail_after["sha256"]


def test_effective_uses_applied_pointer_for_applied_view(app) -> None:
    """``source="applied"`` 以实际 applied 版本为准（漂移判定用），不受最新已发布影响。"""
    runtime_id = make_runtime(app)
    body_v1 = _body(max_model_calls=2)
    template_id, v1 = publish_version(app, runtime_id, body_v1, "applied-tpl")
    with app.state.session_factory() as db:
        config_service.mark_applied(db, runtime_id, v1)
        db.commit()
    v2_body = _body(max_model_calls=7)
    v2 = publish_next(app, template_id, v2_body, "v2")

    with app.state.session_factory() as db:
        desired_layers = config_service.runtime_layers(db, runtime_id, source="desired")
        applied_layers = config_service.runtime_layers(db, runtime_id, source="applied")
        # 发布 v2 会把 desired 指针推到 v2；applied 仍是 v1 —— 两个来源必须各自正确，
        # 不能都退化成「最新已发布」（那是 DEF-002 的成因）。
        assert desired_layers[-1].version_id == v2
        assert desired_layers[-1].body["runner"]["max_model_calls"] == 7
        assert applied_layers[-1].version_id == v1
        assert applied_layers[-1].body["runner"]["max_model_calls"] == 2
