"""v1.1.2 配置发布可用性修复（D10 版本可删除 / D11 单成员灰度完成）。

D10（配置版本可删除）—— 走真实 HTTP 链路 ``DELETE /api/v1/config-versions/{id}``：

* ``draft`` / ``validated`` 版本可删（204，删后 404，列表不再出现），并写
  ``config.version.delete`` 审计（``before`` = 版本摘要哈希、``after`` = 显式「已不存在」）；
* 受保护版本一律 ``409 VERSION_DELETE_PROTECTED``，``details.blockers`` 逐条给出
  code + 指引，且**版本一行都没动**：已发布/已应用、活跃灰度目标、被 Runtime
  desired/applied/last_good 引用。v1.3 方案甲起「被历史灰度流水引用」不再是 blocker
  （外键改 SET NULL + 版本号快照，见 ``tests/test_v13_retire_delete.py``）。

D11（单成员灰度无法完成）—— 根因是「扩容队列为空 = 没有下一批可发」时完成判定会被跳过：
``_expand_next_batch`` 去掉 pilot 后单成员组 ``queue=[]→batch=[]``，若在此处直接返回、
不再做「全部成员 applied==目标 100%」判定，灰度就永远停在 ``pilot_applied``。
本文件用**真实产品链路**（发布 → 建灰度 → Runtime 上报 CONFIG_APPLIED → advance）证明：

* 单成员组：pilot 即全部成员，pilot applied 后 advance → ``succeeded``（100%）；
* 试点未应用时先 ``stopped``（可重试），应用后再次 advance → ``succeeded``；
* 多成员组仍逐批扩大（不会因为修了单成员就一次放全量），最后一台应用后才 succeeded；
* 失败停止语义不变：试点不健康 → ``stopped``，绝不假成功。
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from console.db.base import begin_immediate
from console.db.models import AuditEvent, CanaryRelease, ConfigVersion, Runtime
from console.services import canary_service, config_service
from console.services.audit_service import NO_POST_VALUE, content_hash
from tests.test_cfg008_canary_rollout import (
    advance,
    create_canary,
    make_group,
    make_template,
    publish,
    report_applied,
    set_runtime,
)
from tests.test_groups_canary import make_runtime


@pytest.fixture()
def app(settings):
    """关闭后台调度：本文件自己驱动状态变化，避免 tick 竞态造成 flake。"""
    from console.main import create_app

    settings.control_enabled = False
    return create_app(settings)


@pytest.fixture()
def client(seeded):
    with TestClient(seeded, base_url="http://testserver") as test_client:
        yield test_client


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def create_version(client, headers, template_id: str, body: dict, *, summary: str) -> str:
    created = client.post("/api/v1/config-versions", json={
        "template_id": template_id, "body": body, "change_summary": summary,
    }, headers=headers)
    assert created.status_code == 201, created.text
    return created.json()["data"]["id"]


def version_ids(client, headers, template_id: str) -> list[str]:
    listed = client.get("/api/v1/config-versions", params={"template_id": template_id},
                        headers=headers)
    assert listed.status_code == 200, listed.text
    return [item["id"] for item in listed.json()["items"]]


def delete_version(client, headers, version_id: str):
    return client.delete(f"/api/v1/config-versions/{version_id}", headers=headers)


def audit_rows(app, version_id: str, action: str = "config.version.delete") -> list[AuditEvent]:
    with app.state.session_factory() as db:
        return (
            db.query(AuditEvent)
            .filter(AuditEvent.action == action, AuditEvent.target_id == version_id)
            .order_by(AuditEvent.created_at)
            .all()
        )


def single_member_canary(client, headers, app, name: str):
    """单成员组真实链路：v1 全应用 → 发布 v2 → 建灰度（pilot = 唯一成员）。"""
    runtime_id = make_runtime(app, f"{name}-solo")
    group_id = make_group(client, headers, f"{name}-group", [runtime_id])
    template_id, body = make_template(client, headers, f"{name}-tpl", max_model_calls=1)
    v1, _ = publish(client, headers, template_id, body, summary=f"{name}-v1")
    report_applied(app, runtime_id, v1)
    v2, _ = publish(client, headers, template_id,
                    {**body, "runner": {**body["runner"], "max_model_calls": 2}},
                    summary=f"{name}-v2")
    created = create_canary(client, headers, group_id, v2, runtime_id, key=f"{name}-create")
    assert created.status_code == 201, created.text
    payload = created.json()["data"]
    assert payload["status"] == "pending"
    assert payload["member_count"] == 1
    return runtime_id, v2, payload["id"]


# ---------------------------------------------------------------------------
# D10 —— 可删态删除成功
# ---------------------------------------------------------------------------
def test_draft_version_can_be_deleted_with_audit(client, admin_headers):
    app = client.app
    template_id, body = make_template(client, admin_headers, "d10-draft-tpl", max_model_calls=1)
    version_id = create_version(client, admin_headers, template_id, body, summary="d10-draft")
    assert version_id in version_ids(client, admin_headers, template_id)
    with app.state.session_factory() as db:
        expected_before = config_service.version_snapshot(db.get(ConfigVersion, version_id))

    response = delete_version(client, admin_headers, version_id)
    assert response.status_code == 204, response.text

    # 删后不可见、不可再删（404），且版本行确实不存在
    assert version_id not in version_ids(client, admin_headers, template_id)
    assert delete_version(client, admin_headers, version_id).status_code == 404
    with app.state.session_factory() as db:
        assert db.get(ConfigVersion, version_id) is None

    rows = audit_rows(app, version_id)
    assert len(rows) == 1 and rows[0].outcome == "success"
    # SEC-005：before = 删除前版本摘要，after = 显式「已不存在」快照（哈希可比对）
    assert rows[0].before_sha256 == content_hash(expected_before)
    assert rows[0].after_sha256 == content_hash(NO_POST_VALUE)


def test_validated_version_can_be_deleted(client, admin_headers):
    app = client.app
    template_id, body = make_template(client, admin_headers, "d10-val-tpl", max_model_calls=1)
    version_id = create_version(client, admin_headers, template_id, body, summary="d10-validated")
    validated = client.post(f"/api/v1/config-versions/{version_id}/validate",
                            headers=admin_headers)
    assert validated.status_code == 200 and validated.json()["data"]["valid"] is True
    with app.state.session_factory() as db:
        assert db.get(ConfigVersion, version_id).status == "validated"

    assert delete_version(client, admin_headers, version_id).status_code == 204
    with app.state.session_factory() as db:
        assert db.get(ConfigVersion, version_id) is None


def test_retired_version_can_be_deleted(client, admin_headers):
    """``retired`` 是「已退役归档」态：无引用时可删（需求 D10 可删集之一）。"""
    app = client.app
    template_id, body = make_template(client, admin_headers, "d10-retired-tpl",
                                      max_model_calls=1)
    version_id = create_version(client, admin_headers, template_id, body, summary="d10-retired")
    with app.state.session_factory() as db:
        begin_immediate(db)
        version = db.get(ConfigVersion, version_id)
        version.status = "retired"
        db.add(version)
        db.commit()

    assert delete_version(client, admin_headers, version_id).status_code == 204
    with app.state.session_factory() as db:
        assert db.get(ConfigVersion, version_id) is None


# ---------------------------------------------------------------------------
# D10 —— 受保护版本拒删（错误码 + 指引 + 零副作用）
# ---------------------------------------------------------------------------
def test_published_version_delete_protected(client, admin_headers):
    app = client.app
    template_id, body = make_template(client, admin_headers, "d10-pub-tpl", max_model_calls=1)
    version_id, _affected = publish(client, admin_headers, template_id, body, summary="d10-pub")

    response = delete_version(client, admin_headers, version_id)
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["code"] == "VERSION_DELETE_PROTECTED"
    codes = {blocker["code"] for blocker in error["details"]["blockers"]}
    assert "VERSION_STATUS_PROTECTED" in codes
    assert error["details"]["guidance"]  # 明确指引
    # 零副作用：版本还在、审计里没有删除行
    with app.state.session_factory() as db:
        assert db.get(ConfigVersion, version_id) is not None
    assert audit_rows(app, version_id) == []


def test_applied_version_delete_protected_includes_lifecycle_state(client, admin_headers):
    app = client.app
    template_id, body = make_template(client, admin_headers, "d10-applied-tpl",
                                      max_model_calls=1)
    version_id, _affected = publish(client, admin_headers, template_id, body, summary="d10-applied")
    with app.state.session_factory() as db:
        begin_immediate(db)
        version = db.get(ConfigVersion, version_id)
        version.apply_status = "applied"
        db.add(version)
        db.commit()

    response = delete_version(client, admin_headers, version_id)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "VERSION_DELETE_PROTECTED"
    assert response.json()["error"]["details"]["status"] == "applied"


def test_draft_version_referenced_by_runtime_delete_protected(client, admin_headers):
    """「被 Runtime desired/applied 引用的版本不可删除」与状态无关。"""
    app = client.app
    runtime_id = make_runtime(app, "d10-ref-runtime")
    template_id, body = make_template(client, admin_headers, "d10-ref-tpl", max_model_calls=1)
    version_id = create_version(client, admin_headers, template_id, body, summary="d10-ref")
    with app.state.session_factory() as db:
        begin_immediate(db)
        runtime = db.get(Runtime, runtime_id)
        runtime.desired_version_id = version_id
        db.add(runtime)
        db.commit()

    response = delete_version(client, admin_headers, version_id)
    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "VERSION_DELETE_PROTECTED"
    runtime_blocker = next(
        (b for b in error["details"]["blockers"] if b["code"] == "RUNTIME_REFERENCED"), None
    )
    assert runtime_blocker is not None, error
    assert runtime_id in runtime_blocker["runtime_ids"]
    with app.state.session_factory() as db:
        assert db.get(ConfigVersion, version_id) is not None


def test_active_canary_target_version_delete_protected(client, admin_headers):
    app = client.app
    runtime_id, version_id, canary_id = single_member_canary(
        client, admin_headers, app, "d10-canary"
    )
    with app.state.session_factory() as db:
        assert canary_id and db.get(ConfigVersion, version_id) is not None
    response = delete_version(client, admin_headers, version_id)
    assert response.status_code == 409
    codes = {b["code"] for b in response.json()["error"]["details"]["blockers"]}
    assert "CANARY_ACTIVE" in codes


def test_version_with_canary_history_is_no_longer_locked_by_history(client, admin_headers):
    """v1.3 方案甲：**历史灰度（终态）不再阻塞**版本退役/删除。

    基线（D10）把「被任何灰度流水引用」列为删除 blocker，理由是外键 RESTRICT；方案甲把
    外键改成 SET NULL + 版本号快照（迁移 0018），因此这里必须**没有** ``CANARY_HISTORY``
    blocker。版本此刻仍在发布链上（published）且被成员 desired 引用：保护来自这两条，
    而不是灰度历史。完整「退役 → 删除 → 历史流水保留」链路由
    ``tests/test_v13_retire_delete.py`` 走真实链路覆盖。
    """
    app = client.app
    runtime_id, version_id, canary_id = single_member_canary(
        client, admin_headers, app, "d10-history"
    )
    # 试点未应用 → advance 收口为 stopped（历史流水，但不再是活跃灰度）
    stopped = advance(client, admin_headers, canary_id)
    assert stopped["status"] == "stopped"

    response = delete_version(client, admin_headers, version_id)
    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "VERSION_DELETE_PROTECTED"
    codes = {b["code"] for b in error["details"]["blockers"]}
    assert "CANARY_HISTORY" not in codes, "历史灰度不得再锁死版本实体（v1.3 方案甲）"
    assert "CANARY_ACTIVE" not in codes
    # 保护来自「已进入发布链」与成员的 desired 引用（可退役说明里指向 retire 端点）
    assert "VERSION_STATUS_PROTECTED" in codes
    with app.state.session_factory() as db:
        assert db.get(ConfigVersion, version_id) is not None


def test_delete_version_requires_write_permission(client, viewer_headers, admin_headers):
    template_id, body = make_template(client, admin_headers, "d10-rbac-tpl", max_model_calls=1)
    version_id = create_version(client, admin_headers, template_id, body, summary="d10-rbac")
    denied = delete_version(client, viewer_headers, version_id)
    assert denied.status_code == 403, denied.text
    assert version_id in version_ids(client, admin_headers, template_id)
    # 同一版本：有写权限的 admin 可以删 —— 上面的 403 是权限结论，不是「端点不存在」
    assert delete_version(client, admin_headers, version_id).status_code == 204


# ---------------------------------------------------------------------------
# D11 —— 单成员灰度完成（核心 bug）
# ---------------------------------------------------------------------------
def test_single_member_canary_completes_after_pilot_applied(client, admin_headers):
    app = client.app
    runtime_id, version_id, canary_id = single_member_canary(
        client, admin_headers, app, "d11-solo"
    )
    # Runtime 走真实处理函数上报 CONFIG_APPLIED（与 WSS 同路径）
    report_applied(app, runtime_id, version_id)

    result = advance(client, admin_headers, canary_id)
    assert result["status"] == "succeeded", result
    assert result["phase"] == "done"
    assert result["stop_reason"] is None
    assert result["applied_count"] == result["member_count"] == 1
    assert result["progress"]["percent"] == 100.0
    assert result["progress"]["complete"] is True
    with app.state.session_factory() as db:
        succeed_rows = (
            db.query(AuditEvent)
            .filter(AuditEvent.action == "config.canary.succeed",
                    AuditEvent.target_id == canary_id)
            .all()
        )
        assert len(succeed_rows) == 1 and succeed_rows[0].outcome == "success"


def test_single_member_canary_recovers_after_retryable_pilot_stop(client, admin_headers):
    """试点未应用 → stopped（可重试）；应用后再次 advance 必须能完成，而不是卡在 pilot。"""
    app = client.app
    runtime_id, version_id, canary_id = single_member_canary(
        client, admin_headers, app, "d11-retry"
    )
    stopped = advance(client, admin_headers, canary_id)
    assert stopped["status"] == "stopped"
    assert stopped["stop_reason"] == "PILOT_NOT_APPLIED"

    report_applied(app, runtime_id, version_id)
    done = advance(client, admin_headers, canary_id)
    assert done["status"] == "succeeded", done
    assert done["applied_count"] == 1


def test_expand_next_batch_reports_exhausted_for_single_member(client, admin_headers):
    """显式契约：单成员组「没有下一批」= ``exhausted``（调用方据此仍要做完成判定）。

    基线上 ``_expand_next_batch`` 在此直接 ``return``（None）—— 调用方没有可判定的信号，
    这正是「完成检查绑在扩批上」的根因形状。
    """
    app = client.app
    runtime_id, version_id, canary_id = single_member_canary(
        client, admin_headers, app, "d11-contract"
    )
    with app.state.session_factory() as db:
        canary = db.get(CanaryRelease, canary_id)
        version = db.get(ConfigVersion, version_id)
        outcome = canary_service._expand_next_batch(db, canary, version)
        assert outcome == "exhausted"
        # 队列为空时不得伪造一个空批次，也不得把状态改成 expanding
        assert canary.status == "pending"
        assert json.loads(canary.batches_json)[-1]["phase"] == "pilot"
        db.rollback()


def test_multi_member_canary_still_expands_batch_by_batch(client, admin_headers):
    """多成员不回归：仍然一次只放一批，最后一台应用完才 succeeded。"""
    app = client.app
    ids = [make_runtime(app, f"d11-multi-{i}") for i in range(3)]
    group_id = make_group(client, admin_headers, "d11-multi-group", ids)
    template_id, body = make_template(client, admin_headers, "d11-multi-tpl", max_model_calls=1)
    v1, _ = publish(client, admin_headers, template_id, body, summary="d11-multi-v1")
    for runtime_id in ids:
        report_applied(app, runtime_id, v1)
    v2, _ = publish(client, admin_headers, template_id,
                    {**body, "runner": {**body["runner"], "max_model_calls": 2}},
                    summary="d11-multi-v2")
    created = create_canary(client, admin_headers, group_id, v2, ids[0],
                            batch_size=1, key="d11-multi-create")
    canary_id = created.json()["data"]["id"]

    report_applied(app, ids[0], v2)
    first = advance(client, admin_headers, canary_id)
    assert first["status"] == "expanding", first
    assert first["applied_count"] == 1  # 只放了一批（1 台），没有一次放全量

    report_applied(app, ids[1], v2)
    second = advance(client, admin_headers, canary_id)
    assert second["status"] == "expanding", second
    assert second["applied_count"] <= 2

    report_applied(app, ids[2], v2)
    third = advance(client, admin_headers, canary_id)
    assert third["status"] == "succeeded", third
    assert third["applied_count"] == third["member_count"] == 3


def test_single_member_canary_failure_still_stops(client, admin_headers):
    """失败停止不回归：单成员组试点不健康 → stopped，绝不假 succeeded。"""
    app = client.app
    runtime_id, version_id, canary_id = single_member_canary(
        client, admin_headers, app, "d11-failure"
    )
    report_applied(app, runtime_id, version_id)
    set_runtime(app, runtime_id, status="degraded")

    result = advance(client, admin_headers, canary_id)
    assert result["status"] == "stopped", result
    assert result["stop_reason"] == "PILOT_UNHEALTHY"
    # 假成功防线：即使设备「已应用」，健康观察未通过也不得进 succeeded
    assert result["failure"] is not None
    assert result["failure"]["status"] == "pilot_unhealthy"
