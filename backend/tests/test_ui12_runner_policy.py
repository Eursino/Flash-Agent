"""UI-12 Runner 策略 API 族（M-09 缺口补齐）的契约与行为回归。

人类实测：Runner 策略页显示「后端能力未就绪（M-09）」。本文件锁定补齐后的四个端点
（``GET/PUT /runner-policy``、``POST /runner-policy/publish``、
``POST /runner-policy/test``）以及它们必须守住的性质：

1. **单一事实源**：PUT 只是写一份 runtime 作用域的配置草稿，发布走既有
   validate+publish 管线，生效值仍由 ``config:effective``（三级继承）解析 ——
   测试用同一份 ``config:effective`` 复核「发布即生效」，杜绝平行配置体系；
2. **校验规则**（需求 §6.4）：mode 枚举、``max_model_calls`` 1~20（组织上限）、
   ``max_tool_rounds`` 0~10 且 direct 必须 0、``max_visible_tools`` 0~50、
   ``timeout_seconds`` 1~600，并拒绝超出该模式硬上限的值（运行期会夹到上限）；
3. **权限 / CSRF / 审计**：``configs:read`` / ``configs:write`` / ``configs:publish``
   / ``tests:write`` 四道门 + 写审计（``runner.policy.draft`` / ``.publish`` / ``.test``）；
4. **继承合并**：草稿体 = 当前生效配置（去掉 ``channels``）+ 合并后的 runner 段，
   provider/tools 不被清空；
5. **测试隔离**：候选策略试跑复用测试中心 L4，``test_session_id`` 与生产 session 隔离，
   候选策略随请求下发且只覆盖策略字段。
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

import pytest

from tests.conftest import VIEWER_PASSWORD, auth_headers, login

POLICY_FIELDS = (
    "mode",
    "max_model_calls",
    "max_tool_rounds",
    "max_visible_tools",
    "timeout_seconds",
)


def now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _make_runtime(app, name: str | None = None) -> str:
    from console.db.models import Runtime

    runtime_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        db.add(
            Runtime(
                id=runtime_id,
                node_id=None,
                name=name or f"rt-{uuid.uuid4().hex[:8]}",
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


def _get_policy(client, headers, runtime_id: str):
    return client.get("/api/v1/runner-policy", params={"runtime_id": runtime_id},
                      headers=headers)


def _put_policy(client, headers, **body):
    return client.put("/api/v1/runner-policy", json=body, headers=headers)


def _publish(client, headers, version_id: str, runtime_id: str | None = None):
    payload = {"version_id": version_id}
    if runtime_id is not None:
        payload["runtime_id"] = runtime_id
    return client.post("/api/v1/runner-policy/publish", json=payload, headers=headers)


def _post_test(client, headers, *, key: str | None = "ui12-key", **body):
    headers = dict(headers)
    if key is not None:
        headers["Idempotency-Key"] = key
    return client.post("/api/v1/runner-policy/test", json=body, headers=headers)


def _audit(app, action: str) -> list[dict]:
    from sqlalchemy import select

    from console.db.models import AuditEvent

    with app.state.session_factory() as session:
        events = session.scalars(select(AuditEvent).where(AuditEvent.action == action)).all()
        return [
            {
                "target_id": event.target_id,
                "outcome": event.outcome,
                "detail": json.loads(event.detail_json or "{}"),
                # 审计表只落摘要哈希（不落策略整段），变更内容用哈希区分
                "before_sha256": event.before_sha256,
                "after_sha256": event.after_sha256,
            }
            for event in events
        ]


def _effective_body(client, headers, runtime_id: str) -> dict:
    """``/runtimes/{id}/config:effective`` 的合并后配置体（三级继承的唯一事实源）。"""
    response = client.get(
        f"/api/v1/runtimes/{runtime_id}/config:effective", headers=headers
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]["body"]


def _latest_published(db, template_id: str):  # noqa: ANN001, ANN201
    from sqlalchemy import select

    from console.db.models import ConfigVersion

    return db.scalar(
        select(ConfigVersion)
        .where(
            ConfigVersion.template_id == template_id,
            ConfigVersion.status == "published",
        )
        .order_by(ConfigVersion.version_no.desc())
        .limit(1)
    )


def _publish_global_change(
    app,  # noqa: ANN001
    *,
    model: str | None = None,
    allowed: list[str] | None = None,
    runner: dict | None = None,
) -> str:
    """模拟运营在配置中心改「公司默认」：给 global 模板发新版本并发布（真管线，不 mock）。"""
    from sqlalchemy import select

    from console.db.models import ConfigTemplate
    from console.services import config_service

    with app.state.session_factory() as db:
        template = db.scalar(
            select(ConfigTemplate).where(ConfigTemplate.scope_type == "global")
        )
        assert template is not None
        latest = _latest_published(db, template.id)
        body = json.loads(latest.body_json)
        if model is not None:
            body["provider"]["model"] = model
        if allowed is not None:
            body["tools"]["allowed"] = list(allowed)
        if runner:
            body["runner"].update(runner)
        version = config_service.create_version(
            db, template_id=template.id, body=body,
            change_summary="公司默认变更（回归用例）", created_by=None,
        )
        config_service.validate_version(db, version.id)
        config_service.publish_version(db, version_id=version.id, publisher_id="tester")
        db.commit()
        return version.id


def _publish_runtime_template(
    app, runtime_id: str, *, name: str, body: dict  # noqa: ANN001
) -> str:
    """在配置中心建一份**正常**的 runtime 作用域模板并发布（不是策略模板）。"""
    from console.services import config_service

    with app.state.session_factory() as db:
        template = config_service.create_template(
            db, name=name, scope_type="runtime", scope_id=runtime_id,
            body=body, created_by=None,
        )
        version = config_service.create_version(
            db, template_id=template.id, body=body,
            change_summary="运行期配置模板（回归用例）", created_by=None,
        )
        config_service.validate_version(db, version.id)
        config_service.publish_version(db, version_id=version.id, publisher_id="tester")
        db.commit()
        return template.id


# ---------------------------------------------------------------------------
# 1. GET：生效策略 + 全局默认 + 预设 + 边界
# ---------------------------------------------------------------------------
def test_get_policy_reports_effective_defaults_presets_and_limits(client, admin_headers, app):
    runtime_id = _make_runtime(app, "rt-ui12-get")
    response = _get_policy(client, admin_headers, runtime_id)
    assert response.status_code == 200, response.text
    data = response.json()["data"]

    assert data["runtime_id"] == runtime_id
    assert set(data["effective"]) == set(POLICY_FIELDS)
    # 公司默认：fast_tool 2/1/16/60（shared.protocols.config_schema.default_runtime_config）
    assert data["effective"] == {
        "mode": "fast_tool",
        "max_model_calls": 2,
        "max_tool_rounds": 1,
        "max_visible_tools": 16,
        "timeout_seconds": 60,
    }
    # 没有 Runtime 覆盖时，全局默认 == 生效值
    assert data["global_default"] == data["effective"]
    assert data["overrides"] == []
    assert {source["scope_type"] for source in data["sources"].values()} == {"global"}

    # §4.2 建议预设：direct 1；fast_tool 2/1/0；complex 6/4
    presets = {preset["name"]: preset["policy"] for preset in data["presets"]}
    assert presets["direct"] == {"mode": "direct", "max_model_calls": 1, "max_tool_rounds": 0}
    assert presets["fast_tool"]["max_model_calls"] == 2
    assert presets["fast_tool"]["max_tool_rounds"] == 1
    assert presets["fast_tool"]["max_recovery_calls"] == 0
    assert presets["complex"] == {"mode": "complex", "max_model_calls": 6, "max_tool_rounds": 4}

    # §6.4 边界 + 模式硬上限（运行期会夹到这些值，UI 表单据此对齐）
    limits = data["limits"]
    assert limits["max_model_calls"] == {"min": 1, "max": 20}
    assert limits["max_tool_rounds"] == {"min": 0, "max": 10}
    assert limits["max_visible_tools"] == {"min": 0, "max": 50}
    assert limits["timeout_seconds"] == {"min": 1, "max": 600}
    assert limits["org_max_model_calls"] == 20
    assert limits["modes"] == ["direct", "fast_tool", "complex"]
    assert limits["mode_limits"]["direct"]["max_tool_rounds"] == 0
    assert limits["mode_limits"]["fast_tool"]["max_model_calls"] == 2

    # 只读：GET 不会懒创建策略模板
    assert data["draft_version"] is None
    assert data["policy_template_id"] is None
    assert _audit(app, "config.template.create") == []


def test_get_policy_404_for_unknown_runtime(client, admin_headers):
    missing = _get_policy(client, admin_headers, "no-such-runtime")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "RUNTIME_NOT_FOUND"


def test_get_policy_denied_for_viewer(client, viewer_headers, app):
    """viewer 没有 ``configs:read`` → 403（RBAC 在读取前就拦下）。"""
    runtime_id = _make_runtime(app)
    denied = _get_policy(client, viewer_headers, runtime_id)
    assert denied.status_code == 403


# ---------------------------------------------------------------------------
# 2. PUT：草稿（其余段继承当前生效）
# ---------------------------------------------------------------------------
def test_put_creates_runtime_scope_draft_inheriting_other_sections(
    client, admin_headers, app
):
    runtime_id = _make_runtime(app, "rt-ui12-put")
    response = _put_policy(
        client, admin_headers, runtime_id=runtime_id, mode="complex",
        max_model_calls=6, max_tool_rounds=4, max_visible_tools=8, timeout_seconds=90,
        change_summary="UI-12 复杂任务",
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]

    assert data["runtime_id"] == runtime_id
    assert data["status"] == "draft"
    assert data["template_created"] is True
    assert data["version_no"] == 1
    assert data["reused_draft"] is False
    assert data["unchanged"] is False
    assert data["runner"] == {
        "mode": "complex",
        "max_model_calls": 6,
        "max_tool_rounds": 4,
        "max_visible_tools": 8,
        "timeout_seconds": 90,
    }
    # 草稿体**只固化 runner 段差异**：provider / tools / channels 都不复制进 runtime 层，
    # 发布后它们仍由公司默认层继承（M-09 审查 MAJOR-1：整份固化会把全局默认永久遮蔽）。
    assert set(data["body"]) == {"runner"}
    assert "channels" not in data["body"]
    # 草稿未发布 → 生效值不变（UI 必须区分「已保存」与「已生效」）
    assert data["effective_runner"]["mode"] == "fast_tool"
    assert any(path.startswith("runner.") for path in data["changed_paths"])
    # 变更路径只落在 runner 段（其余段没被复制/删除，自然没有 diff）
    assert {path.split(".")[0] for path in data["changed_paths"]} == {"runner"}

    # 草稿阶段：GET 显示 draft_version，但 effective 仍是公司默认
    view = _get_policy(client, admin_headers, runtime_id).json()["data"]
    assert view["effective"]["mode"] == "fast_tool"
    assert view["draft_version"]["version_id"] == data["version_id"]
    assert view["draft_version"]["status"] == "draft"
    assert view["published_version"] is None

    audit = _audit(app, "runner.policy.draft")
    assert len(audit) == 1
    assert audit[0]["target_id"] == data["version_id"]
    assert audit[0]["detail"]["mode"] == "complex"
    assert audit[0]["detail"]["runtime_id"] == runtime_id
    assert audit[0]["detail"]["template_created"] is True
    assert "runner.mode" in audit[0]["detail"]["changed_fields"]
    # 前后内容摘要哈希必须不同（审计能区分「改了什么」）
    assert audit[0]["before_sha256"] != audit[0]["after_sha256"]


def test_put_mode_switch_fills_unsubmitted_budget_from_preset(client, admin_headers, app):
    """只提交 mode：未提交的预算取该模式建议预设（§4.2），并在响应里如实回报。

    fast_tool 的 2/1 换到 direct 必然越界（direct 恰好一次、0 工具批次），所以模式
    切换不能把旧预算原样带过去；补齐结果出现在 ``runner`` 里，不是静默行为。
    """
    runtime_id = _make_runtime(app)
    response = _put_policy(client, admin_headers, runtime_id=runtime_id, mode="direct")
    assert response.status_code == 200, response.text
    runner = response.json()["data"]["runner"]
    assert runner["mode"] == "direct"
    assert runner["max_model_calls"] == 1
    assert runner["max_tool_rounds"] == 0
    # 与模式无关的字段仍保持当前生效值
    assert runner["max_visible_tools"] == 16
    assert runner["timeout_seconds"] == 60


def test_put_partial_update_merges_current_policy(client, admin_headers, app):
    runtime_id = _make_runtime(app)
    first = _put_policy(client, admin_headers, runtime_id=runtime_id, mode="complex",
                        max_model_calls=6, max_tool_rounds=4)
    assert first.status_code == 200, first.text

    # 只改 timeout：其余策略字段保持上一步提交的值（部分更新）
    second = _put_policy(client, admin_headers, runtime_id=runtime_id, timeout_seconds=120)
    assert second.status_code == 200, second.text
    data = second.json()["data"]
    assert data["runner"]["mode"] == "complex"
    assert data["runner"]["max_model_calls"] == 6
    assert data["runner"]["max_tool_rounds"] == 4
    assert data["runner"]["timeout_seconds"] == 120
    # 已有草稿 → 原地更新，不产生新版本
    assert data["version_no"] == first.json()["data"]["version_no"]
    assert data["reused_draft"] is True


def test_put_is_idempotent_when_nothing_changed(client, admin_headers, app):
    runtime_id = _make_runtime(app)
    body = {"runtime_id": runtime_id, "mode": "complex", "max_model_calls": 5,
            "max_tool_rounds": 2}
    first = _put_policy(client, admin_headers, **body)
    assert first.status_code == 200, first.text
    second = _put_policy(client, admin_headers, **body)
    assert second.status_code == 200, second.text
    assert second.json()["data"]["version_id"] == first.json()["data"]["version_id"]
    assert second.json()["data"]["unchanged"] is True
    # 内容无变化的重复提交不写额外审计
    assert len(_audit(app, "runner.policy.draft")) == 1


def test_put_empty_payload_is_rejected(client, admin_headers, app):
    runtime_id = _make_runtime(app)
    response = _put_policy(client, admin_headers, runtime_id=runtime_id)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "EMPTY_PATCH"


@pytest.mark.parametrize(
    "body, expected_codes",
    [
        # direct 必须 0 工具批次（需求 §6.4）
        (
            {"mode": "direct", "max_model_calls": 1, "max_tool_rounds": 1},
            {"DIRECT_REQUIRES_ZERO_TOOL_ROUNDS"},
        ),
        # 组织上限 20（需求 §6.4「1~20，不能大于组织策略上限」）
        ({"mode": "complex", "max_model_calls": 21}, {"ORG_LIMIT_EXCEEDED"}),
        # §6.4 取值范围
        ({"max_tool_rounds": 11}, {"MODE_CEILING_EXCEEDED", "OUT_OF_RANGE"}),
        # 运行期硬上限：fast_tool 最多 2 次模型请求（FR-003/005）
        ({"mode": "fast_tool", "max_model_calls": 5}, {"MODE_CEILING_EXCEEDED"}),
    ],
)
def test_put_rejects_invalid_policy(client, admin_headers, app, body, expected_codes):
    runtime_id = _make_runtime(app)
    response = _put_policy(client, admin_headers, runtime_id=runtime_id, **body)
    assert response.status_code == 400, response.text
    error = response.json()["error"]
    assert error["code"] == "RUNNER_POLICY_INVALID"
    codes = {issue["code"] for issue in error["details"]["issues"]}
    assert codes & expected_codes, (codes, error["details"])


def test_put_rejects_out_of_schema_range_and_unknown_fields(client, admin_headers, app):
    runtime_id = _make_runtime(app)
    too_many_tools = _put_policy(client, admin_headers, runtime_id=runtime_id,
                                 max_visible_tools=51)
    assert too_many_tools.status_code == 400
    assert too_many_tools.json()["error"]["code"] == "VALIDATION_ERROR"

    unknown = _put_policy(client, admin_headers, runtime_id=runtime_id,
                          **{"max_calls": 3})
    assert unknown.status_code == 400
    assert unknown.json()["error"]["code"] == "VALIDATION_ERROR"


def test_put_denied_for_read_only_viewer(client, viewer_headers, app):
    runtime_id = _make_runtime(app)
    denied = _put_policy(client, viewer_headers, runtime_id=runtime_id, max_tool_rounds=0)
    assert denied.status_code == 403


def test_put_requires_csrf(client, admin_headers, app):
    runtime_id = _make_runtime(app)
    response = client.put(
        "/api/v1/runner-policy",
        json={"runtime_id": runtime_id, "mode": "complex"},
        headers={"Origin": "http://localhost:5173"},  # 缺 X-CSRF-Token
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "CSRF_INVALID"


# ---------------------------------------------------------------------------
# 3. 发布：复用 validate + publish，生效由配置管线裁决
# ---------------------------------------------------------------------------
def test_publish_makes_policy_effective_through_config_pipeline(client, admin_headers, app):
    runtime_id = _make_runtime(app, "rt-ui12-publish")
    draft = _put_policy(client, admin_headers, runtime_id=runtime_id, mode="complex",
                        max_model_calls=6, max_tool_rounds=4, max_visible_tools=12)
    assert draft.status_code == 200, draft.text
    version_id = draft.json()["data"]["version_id"]

    published = _publish(client, admin_headers, version_id, runtime_id=runtime_id)
    assert published.status_code == 200, published.text
    data = published.json()["data"]
    assert data["version"]["status"] == "published"
    assert data["version"]["id"] == version_id
    assert runtime_id in data["affected_runtime_ids"]
    assert data["effective_runner"]["mode"] == "complex"
    assert data["effective_runner"]["max_visible_tools"] == 12

    # 单一事实源：同一份三级继承解析（config:effective）必须看到新 runner 段
    effective = client.get(f"/api/v1/runtimes/{runtime_id}/config:effective",
                           headers=admin_headers)
    assert effective.status_code == 200, effective.text
    runner = effective.json()["data"]["body"]["runner"]
    assert runner["mode"] == "complex"
    assert runner["max_model_calls"] == 6
    assert runner["max_tool_rounds"] == 4
    assert runner["max_visible_tools"] == 12

    # runner-policy 视图：生效值 + 来源层（runtime 覆盖）+ 已发布版本
    view = _get_policy(client, admin_headers, runtime_id).json()["data"]
    assert view["effective"]["mode"] == "complex"
    assert view["draft_version"] is None
    assert view["published_version"]["version_id"] == version_id
    assert view["sources"]["mode"]["scope_type"] == "runtime"
    assert view["sources"]["mode"]["scope_id"] == runtime_id
    assert {override["field"] for override in view["overrides"]} == set(POLICY_FIELDS)

    audit = _audit(app, "runner.policy.publish")
    assert len(audit) == 1
    assert audit[0]["target_id"] == version_id
    assert audit[0]["detail"]["runtime_id"] == runtime_id
    assert audit[0]["detail"]["template_id"] == draft.json()["data"]["template_id"]


def test_publish_denied_for_config_editor(client, admin_headers, app):
    """config_editor 有 configs:write 但没有 configs:publish（需求 §3.1）。"""
    username = f"editor-{uuid.uuid4().hex[:8]}"
    password = "EditorPassw0rd!2026"
    created = client.post(
        "/api/v1/users",
        json={"username": username, "password": password, "roles": ["config_editor"],
              "scope_type": "global"},
        headers=admin_headers,
    )
    assert created.status_code == 201, created.text
    editor_headers = auth_headers(login(client, username, password))

    runtime_id = _make_runtime(app)
    draft = _put_policy(client, editor_headers, runtime_id=runtime_id, mode="complex",
                        max_model_calls=3, max_tool_rounds=1)
    assert draft.status_code == 200, draft.text
    version_id = draft.json()["data"]["version_id"]

    denied = _publish(client, editor_headers, version_id, runtime_id=runtime_id)
    assert denied.status_code == 403


def test_publish_unknown_version_is_404(client, admin_headers):
    response = _publish(client, admin_headers, str(uuid.uuid4()))
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "VERSION_NOT_FOUND"


def test_publish_revalidates_tampered_draft(client, admin_headers, app):
    """草稿被改成不合法内容（绕过表单）→ 发布时仍由 validate 管线拦住，不下发。"""
    runtime_id = _make_runtime(app)
    draft = _put_policy(client, admin_headers, runtime_id=runtime_id, mode="complex",
                        max_model_calls=2)
    assert draft.status_code == 200, draft.text
    version_id = draft.json()["data"]["version_id"]

    from console.db.models import ConfigVersion
    from console.services import config_service

    with app.state.session_factory() as db:
        version = db.get(ConfigVersion, version_id)
        body = json.loads(version.body_json)
        body["runner"]["mode"] = "turbo"  # 非法枚举
        version.body_json = config_service.canonical_json(body)
        version.body_sha256 = config_service.body_sha256(body)
        db.add(version)
        db.commit()

    response = _publish(client, admin_headers, version_id, runtime_id=runtime_id)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "RUNNER_POLICY_INVALID"
    assert _audit(app, "runner.policy.publish")[0]["outcome"] == "failure"

    view = _get_policy(client, admin_headers, runtime_id).json()["data"]
    assert view["effective"]["mode"] == "fast_tool"  # 未下发
    assert view["draft_version"]["version_id"] == version_id


# ---------------------------------------------------------------------------
# 4. 测试：复用测试中心隔离会话
# ---------------------------------------------------------------------------
def test_test_endpoint_runs_candidate_policy_in_isolated_session(client, admin_headers, app):
    runtime_id = _make_runtime(app, "rt-ui12-test")
    response = _post_test(
        client, admin_headers, key=f"ui12-{uuid.uuid4()}", runtime_id=runtime_id,
        mode="complex", max_model_calls=6, max_tool_rounds=4,
    )
    assert response.status_code == 202, response.text
    data = response.json()["data"]
    run = data["test"]
    assert run["status"] == "queued"
    assert run["level"] == "agent_e2e"          # L4 式
    assert run["mode"] == "complex"
    # 隔离会话：test:<runtime>:<run_id>，与生产 session 完全不同名
    assert run["test_session_id"] == f"test:{runtime_id}:{run['id']}"
    assert data["policy"]["mode"] == "complex"
    assert data["policy"]["max_model_calls"] == 6
    # 未提交字段沿用生效配置（fast_tool 默认 timeout=60）
    assert data["policy"]["timeout_seconds"] == 60
    assert data["timeout_seconds"] == 60
    assert data["policy_source"] == "candidate"
    # 候选策略随测试请求下发（运行期据此覆盖生效配置）
    assert run["request"]["runner_policy"] == data["policy"]
    assert run["request"]["runner_policy"]["max_model_calls"] == 6

    audit = _audit(app, "runner.policy.test")
    assert len(audit) == 1
    assert audit[0]["target_id"] == run["id"]
    assert audit[0]["detail"]["level"] == "agent_e2e"


def test_test_endpoint_idempotent_replay(client, admin_headers, app):
    runtime_id = _make_runtime(app)
    key = f"ui12-replay-{uuid.uuid4()}"
    first = _post_test(client, admin_headers, key=key, runtime_id=runtime_id,
                       mode="direct", max_tool_rounds=0)
    assert first.status_code == 202, first.text
    second = _post_test(client, admin_headers, key=key, runtime_id=runtime_id,
                        mode="direct", max_tool_rounds=0)
    assert second.status_code == 200, second.text
    assert second.json()["data"]["test"]["id"] == first.json()["data"]["test"]["id"]
    # 重放不重复下发、不重复写审计
    assert len(_audit(app, "runner.policy.test")) == 1


def test_test_endpoint_requires_idempotency(client, admin_headers, app):
    runtime_id = _make_runtime(app)
    missing = _post_test(client, admin_headers, key=None, runtime_id=runtime_id)
    assert missing.status_code == 400
    assert missing.json()["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"


def test_test_endpoint_denied_for_viewer(client, viewer_headers, app):
    runtime_id = _make_runtime(app)
    denied = _post_test(client, viewer_headers, key=f"ui12-{uuid.uuid4()}",
                        runtime_id=runtime_id)
    assert denied.status_code == 403


def test_test_endpoint_validates_candidate_policy(client, admin_headers, app):
    runtime_id = _make_runtime(app)
    response = _post_test(client, admin_headers, key=f"ui12-{uuid.uuid4()}",
                          runtime_id=runtime_id, mode="direct", max_tool_rounds=2)
    assert response.status_code == 400, response.text
    codes = {issue["code"] for issue in response.json()["error"]["details"]["issues"]}
    assert "DIRECT_REQUIRES_ZERO_TOOL_ROUNDS" in codes
    assert _audit(app, "runner.policy.test") == []


def test_test_timeout_is_capped_and_reported(client, admin_headers, app):
    runtime_id = _make_runtime(app)
    response = _post_test(client, admin_headers, key=f"ui12-{uuid.uuid4()}",
                          runtime_id=runtime_id, mode="complex", timeout_seconds=600)
    assert response.status_code == 202, response.text
    data = response.json()["data"]
    assert data["policy"]["timeout_seconds"] == 600
    # 测试中心 300s 上限：如实回报实际使用的值
    assert data["timeout_seconds"] == 300


# ---------------------------------------------------------------------------
# 5. 策略常量同源：Console 校验与运行期硬上限必须一致
# ---------------------------------------------------------------------------
def test_shared_mode_limits_match_runtime_hard_limits():
    from runtime.modes import HARD_LIMITS
    from shared.protocols.runner_policy import MODE_LIMITS, POLICY_PRESETS, validate_policy_values

    runtime_limits = {mode.value: dict(limits) for mode, limits in HARD_LIMITS.items()}
    assert runtime_limits == MODE_LIMITS

    # §4.2 预设按字段套到公司默认策略上必须合法（预设与校验规则自洽）
    from shared.protocols.config_schema import default_runtime_config

    base = default_runtime_config()["runner"]
    for preset in POLICY_PRESETS:
        merged = {**base, **preset["policy"]}
        assert validate_policy_values(merged) == [], preset["name"]


def test_max_visible_tools_reaches_runtime_tool_selector():
    """``max_visible_tools`` 不是展示字段：运行期 ToolSelector 真用它当上限。"""
    from shared.protocols.config_schema import RUNTIME_CONFIG_SCHEMA
    from shared.protocols.runner_policy import visible_tools_limit

    assert (
        RUNTIME_CONFIG_SCHEMA["properties"]["runner"]["properties"]["max_visible_tools"]
        == {"type": "integer", "minimum": 0, "maximum": 50}
    )
    assert visible_tools_limit({"max_visible_tools": 3}) == 3
    assert visible_tools_limit({"max_visible_tools": 0}) == 0      # 0 = 不暴露工具
    assert visible_tools_limit({}) == 16                           # 历史默认
    assert visible_tools_limit({"max_visible_tools": 999}) == 50   # 夹到需求上限
    assert visible_tools_limit(None) == 16


# ---------------------------------------------------------------------------
# 6. 运行期：候选策略与可见工具上限真的生效（不是只落库）
# ---------------------------------------------------------------------------
def _executor(tmp_path, *, max_visible_tools: int):
    from runtime.config_store import RuntimeStateStore
    from runtime.provider import ScriptedProvider
    from runtime.test_executor import RuntimeTestExecutor
    from runtime.types import ModelCallResponse, Usage
    from shared.protocols.config_schema import default_runtime_config

    store = RuntimeStateStore(tmp_path / "rt")
    body = default_runtime_config()
    body["runner"].update(
        {"mode": "fast_tool", "max_model_calls": 2, "max_tool_rounds": 1,
         "max_visible_tools": max_visible_tools}
    )
    # 工具白名单：可见上限只做「暴露多少个」，不做「能不能用」，所以先显式授权该工具
    # （v1.3.5 起默认配置**不写** ``tools.allowed`` = 不限制；显式 ``[]`` 仍是全禁）。
    body["tools"]["allowed"] = ["search_docs"]
    store.apply_config(
        version_id="v1", version_no=1, sha256="sha-v1", body=body,
        change_class="hot_reload",
    )
    provider = ScriptedProvider(
        [ModelCallResponse(content="pong", usage=Usage(prompt_tokens=3, completion_tokens=1))]
    )
    executor = RuntimeTestExecutor(
        store, provider_factory=lambda conf, timeout: provider
    )
    return executor, provider


_TOOL = {
    "name": "search_docs",
    "description": "只读检索",
    "parameters": {"type": "object", "properties": {"q": {"type": "string"}}},
    "read_only": True,
}


@pytest.mark.asyncio
async def test_test_executor_applies_candidate_runner_policy(tmp_path):
    """候选策略随测试请求下发 → 运行期按它执行（不是只把值存进库）。"""
    executor, provider = _executor(tmp_path, max_visible_tools=0)
    result = await executor.run(
        {
            "level": "agent_e2e",
            "mode": "complex",
            "prompt": "ping",
            "tool_policy": "mock_write_tools",
            "timeout_seconds": 30,
            "test_session_id": "test:rt-ui12:run-1",
            "tools": [_TOOL],
            # 生效配置里 max_visible_tools=0，候选策略改成 4 → 工具必须可见
            "runner_policy": {
                "mode": "complex", "max_model_calls": 6, "max_tool_rounds": 4,
                "max_visible_tools": 4, "timeout_seconds": 30,
            },
        }
    )
    assert result["passed"] is True, result
    request = provider.requests[0]
    assert request.tools and request.tools[0]["function"]["name"] == "search_docs"
    assert result["model_calls"] == 1


@pytest.mark.asyncio
async def test_test_executor_hides_tools_when_visible_budget_is_zero(tmp_path):
    """``max_visible_tools=0`` → 一个工具都不进模型输入（配置生效，不是装饰）。"""
    executor, provider = _executor(tmp_path, max_visible_tools=0)
    result = await executor.run(
        {
            "level": "agent_e2e",
            "mode": "fast_tool",
            "prompt": "ping",
            "tool_policy": "mock_write_tools",
            "timeout_seconds": 30,
            "test_session_id": "test:rt-ui12:run-2",
            "tools": [_TOOL],
            "runner_policy": {
                "mode": "fast_tool", "max_model_calls": 2, "max_tool_rounds": 1,
                "max_visible_tools": 0, "timeout_seconds": 30,
            },
        }
    )
    assert result["passed"] is True, result
    assert not provider.requests[0].tools


# ---------------------------------------------------------------------------
# 7. M-09 审查两 MAJOR 的效果级回归（其余段不冻结 / 发布确定性生效）
# ---------------------------------------------------------------------------
def test_policy_publish_only_freezes_runner_section(client, admin_headers, app):
    """MAJOR-1：策略发布只固化 runner 段差异，公司默认的 provider/tools 变更仍下发。

    审查方探针 C 的事实链：策略发布那一刻把整份生效配置固化成 runtime 层，之后改全局默认
    的 provider/tools，``config:effective`` 仍是旧值（C09 FAIL）。这里按同样的场景走真管线。
    """
    runtime_id = _make_runtime(app, "rt-ui12-inherit")
    draft = _put_policy(
        client, admin_headers, runtime_id=runtime_id, mode="complex",
        max_model_calls=6, max_tool_rounds=4, max_visible_tools=9, timeout_seconds=120,
    )
    assert draft.status_code == 200, draft.text
    # 发布出去的那份版本体只有 runner 段（其余段靠继承）
    assert set(draft.json()["data"]["body"]) == {"runner"}

    published = _publish(
        client, admin_headers, draft.json()["data"]["version_id"], runtime_id=runtime_id
    )
    assert published.status_code == 200, published.text
    assert published.json()["data"]["effective_runner"]["mode"] == "complex"

    before = _effective_body(client, admin_headers, runtime_id)
    assert before["provider"]["model"] == "mock-small"
    assert before["runner"]["mode"] == "complex"

    # 运营在配置中心改公司默认：换模型端点 + 授权工具 + 调全局可见工具上限
    _publish_global_change(
        app, model="mock-company-big", allowed=["search_docs", "create_ticket"],
        runner={"max_visible_tools": 20},
    )

    after = _effective_body(client, admin_headers, runtime_id)
    # 其余段继续跟随全局默认（MAJOR-1 的核心断言）
    assert after["provider"]["model"] == "mock-company-big"
    assert after["tools"]["allowed"] == ["search_docs", "create_ticket"]
    # runner 段仍以 Runtime 策略为准（继承只作用于策略没覆盖的字段）
    assert after["runner"]["mode"] == "complex"
    assert after["runner"]["max_model_calls"] == 6
    assert after["runner"]["max_tool_rounds"] == 4
    assert after["runner"]["max_visible_tools"] == 9
    assert after["runner"]["timeout_seconds"] == 120

    # UI 视图同源：生效值仍是策略值，来源标 runtime
    view = _get_policy(client, admin_headers, runtime_id).json()["data"]
    assert view["effective"]["mode"] == "complex"
    assert view["sources"]["mode"]["name"] == "runner-policy"


def test_policy_publish_beats_second_runtime_scope_template(client, admin_headers, app):
    """MAJOR-2：同 scope 存在 ``runtime-config``（字典序在 ``runner-policy`` 之后）时，
    策略发布必须真的生效。旧实现按模板名排序让后者最后合并 → publish 200 但静默不生效。
    """
    runtime_id = _make_runtime(app, "rt-ui12-shadow")
    _publish_runtime_template(
        app, runtime_id, name="runtime-config",
        body={
            "runner": {
                "mode": "fast_tool", "max_model_calls": 1, "max_tool_rounds": 0,
                "max_visible_tools": 5, "timeout_seconds": 30,
            },
            "tools": {"allowed": ["search_docs"]},
        },
    )
    before = _effective_body(client, admin_headers, runtime_id)
    assert before["runner"]["mode"] == "fast_tool"
    assert before["tools"]["allowed"] == ["search_docs"]

    draft = _put_policy(
        client, admin_headers, runtime_id=runtime_id, mode="complex",
        max_model_calls=5, max_tool_rounds=3, max_visible_tools=9, timeout_seconds=120,
    )
    assert draft.status_code == 200, draft.text
    published = _publish(
        client, admin_headers, draft.json()["data"]["version_id"], runtime_id=runtime_id
    )
    assert published.status_code == 200, published.text
    data = published.json()["data"]
    # 响应如实回报发布后的生效值（不是「发布成功」四个字）
    assert data["effective_runner"]["mode"] == "complex"
    assert data["effective_runner"]["max_visible_tools"] == 9

    after = _effective_body(client, admin_headers, runtime_id)
    assert after["runner"]["mode"] == "complex"
    assert after["runner"]["max_model_calls"] == 5
    assert after["runner"]["max_tool_rounds"] == 3
    assert after["runner"]["max_visible_tools"] == 9
    # 第二份 runtime 模板的非策略段仍然生效（策略只对 runner 段有权威）
    assert after["tools"]["allowed"] == ["search_docs"]

    # 字段来源如实指向策略模板这一层：绑定的是模板身份，不是名字排序巧合
    view = _get_policy(client, admin_headers, runtime_id).json()["data"]
    assert view["effective"]["mode"] == "complex"
    assert view["sources"]["mode"]["scope_type"] == "runtime"
    assert view["sources"]["mode"]["name"] == "runner-policy"


def test_publish_rejects_version_that_would_not_take_effect(client, admin_headers, app):
    """发布前预演生效值：版本作用域与请求的 Runtime 不符 → 409 且什么都没发出去。"""
    runtime_a = _make_runtime(app, "rt-ui12-guard-a")
    runtime_b = _make_runtime(app, "rt-ui12-guard-b")
    draft = _put_policy(
        client, admin_headers, runtime_id=runtime_a, mode="complex",
        max_model_calls=5, max_tool_rounds=2,
    )
    assert draft.status_code == 200, draft.text
    version_id = draft.json()["data"]["version_id"]

    response = _publish(client, admin_headers, version_id, runtime_id=runtime_b)
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["code"] == "RUNNER_POLICY_SHADOWED"
    details = error["details"]
    assert details["reason"] == "version_not_applicable"
    assert details["runtime_id"] == runtime_b
    assert details["expected_runner"]["mode"] == "complex"
    assert details["effective_runner"]["mode"] == "fast_tool"
    assert details["layers"], details

    # 拒绝是真的拒绝：A 的策略还是草稿，两个 Runtime 的生效值都没变
    view_a = _get_policy(client, admin_headers, runtime_a).json()["data"]
    assert view_a["effective"]["mode"] == "fast_tool"
    assert view_a["draft_version"]["version_id"] == version_id
    assert view_a["published_version"] is None
    view_b = _get_policy(client, admin_headers, runtime_b).json()["data"]
    assert view_b["effective"]["mode"] == "fast_tool"


def test_policy_layer_precedence_is_template_identity_not_name_order():
    """层序确定性来自模板身份（``precedence``），不是模板名字典序或列表顺序。"""
    from shared.protocols import config_merge as cm

    layers = [
        cm.ConfigLayer(scope_type="global", scope_id="", name="company-default",
                       body={"runner": {"mode": "direct", "max_model_calls": 1}}),
        # 字典序在 runner-policy 之后：旧实现里它最后合并、把策略覆盖掉
        cm.ConfigLayer(scope_type="runtime", scope_id="rt-1", name="runtime-config",
                       body={"runner": {"mode": "fast_tool", "max_model_calls": 1}}),
        cm.ConfigLayer(scope_type="runtime", scope_id="rt-1", name="runner-policy",
                       precedence=cm.POLICY_LAYER_PRECEDENCE,
                       body={"runner": {"mode": "complex", "max_model_calls": 6}}),
    ]
    for ordering in (layers, list(reversed(layers))):
        merged = cm.resolve_effective_config(ordering)
        assert merged["runner"]["mode"] == "complex"
        assert merged["runner"]["max_model_calls"] == 6
        assert [layer.name for layer in cm.ordered_layers(ordering)][-1] == "runner-policy"
