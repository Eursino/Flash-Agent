"""R6-BE-fix 回归用例：MAJOR-1（profile 目标口径）+ 6 条 MINOR。

对应审查报告 ``docs/code_review_report_v11_r6_be_r1.md`` §3.1/§3.2：

- **MAJOR-1**：``effective_config_for_version`` 曾用**当前**层集组装组织级段，目标版本的
  ``profile`` 被覆盖/剔除 → 同模板 v1→v2、Runtime 钉 v1 时，v2 新增/修改/删除 profile
  一律 DryRun「配置无变化」，``target_sha256`` 也失真。三条回归用例分别覆盖
  新增 / 修改 / 删除，且断言 ``target_sha256`` == 应用后设备上报哈希。
- **MINOR-1**：``desired_manifest.change_class`` 与 ``GET /config:diff`` 改用
  ``applied_effective_body``（存量未回报 ``applied_config_json`` 不再出 channels 伪差异）。
- **MINOR-2**：``mode_ceiling_issues`` 覆盖 ``max_recovery_calls``（fast_tool 8 → 拒绝）。
- **MINOR-3**：存量已发布越界版本可应用，但 apply/rollback 必须告警 + 一键纠正脚本。
- **MINOR-4**：Node 命令的 ``FA_NODE_RUNTIME_CONTAINER`` 按 ``fa-runtime-<id8>`` 派生。
- **MINOR-5**：灰度期间新增组织级通道 → ``PILOT_ORG_SECTION_CHANGED``（非 sha_mismatch）。
- **MINOR-6**：层集单次解析 + ``apply_runtime_sections`` 不就地修改入参。
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from console.control import handlers
from console.db.base import begin_immediate
from console.db.models import ConfigVersion, Runtime
from console.services import config_service
from shared.protocols import enrollment as enrollment_protocol
from shared.protocols.config_schema import default_runtime_config
from shared.protocols.envelope import Envelope, EnvelopeType


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


PROFILE_A = {
    "profile_slug": "probe-a", "profile_name": "Probe A", "assembled_sha256": "a" * 64,
    "prompt_chars": 3, "prompt_limit": 65536, "documents": [],
}
PROFILE_B = {**PROFILE_A, "profile_slug": "probe-b", "profile_name": "Probe B",
             "assembled_sha256": "b" * 64}


@pytest.fixture()
def app(settings):
    from console.main import create_app

    settings.control_enabled = False
    return create_app(settings)


@pytest.fixture()
def client(seeded):
    with TestClient(seeded, base_url="http://testserver") as test_client:
        yield test_client


def _make_chain(app, name: str, v1_body: dict, v2_body: dict) -> tuple[str, str, str]:
    """同模板两版（均 published）+ 一台钉在 v1 的 Runtime（desired=applied=v1）。"""
    runtime_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        begin_immediate(db)
        template = config_service.create_template(
            db, name=name, scope_type="global", scope_id="", body=v1_body, created_by=None)
        v1 = config_service.create_version(
            db, template_id=template.id, body=v1_body, change_summary="v1", created_by=None)
        v1.status = "published"
        v1.body_sha256 = config_service.body_sha256(v1_body)
        v1.published_at = _now()
        v2 = config_service.create_version(
            db, template_id=template.id, body=v2_body, change_summary="v2", created_by=None)
        v2.status = "published"
        v2.body_sha256 = config_service.body_sha256(v2_body)
        v2.published_at = _now()
        db.add_all([v1, v2])
        db.add(Runtime(
            id=runtime_id, node_id=None, name=name, status="online",
            runtime_version="0.1.0", protocol_version="1.0",
            capabilities_json='["fast_runner"]',
            created_at=_now(), updated_at=_now(),
            desired_version_id=v1.id, applied_version_id=v1.id,
        ))
        db.commit()
        return runtime_id, v1.id, v2.id


def _apply_and_report(app, runtime_id: str, version_id: str) -> str:
    """模拟「应用目标版本 + 设备回报」——返回设备上报的生效配置哈希。"""
    with app.state.session_factory() as db:
        begin_immediate(db)
        config_service.set_desired(db, runtime_id, version_id)
        reported_sha = config_service.body_sha256(config_service.effective_config(db, runtime_id))
        handlers._handle_config_applied(
            db,
            device_type="runtime",
            device_id=runtime_id,
            envelope=Envelope(
                type=EnvelopeType.CONFIG_APPLIED,
                payload={"version_id": version_id, "sha256": reported_sha},
            ),
            settings=app.state.settings,
        )
        db.commit()
    with app.state.session_factory() as db:
        runtime = db.get(Runtime, runtime_id)
        assert runtime is not None
        return runtime.effective_config_sha256 or ""


def _preview(app, runtime_id: str, version_id: str) -> dict:
    with app.state.session_factory() as db:
        return config_service.classify_preview(db, runtime_id, version_id)


def _profile_paths(preview: dict) -> list[str]:
    return [path for path in preview["changed_paths"]
            if path == "profile" or path.startswith("profile.")]


# ---------------------------------------------------------------------------
# MAJOR-1：三个场景（新增 / 修改 / 删除 profile）DryRun 必须报 profile.*
# ---------------------------------------------------------------------------
def test_dry_run_reports_profile_added_in_target_version(app):
    base = default_runtime_config()
    runtime_id, _v1, v2 = _make_chain(
        app, "fix-profile-add", base, {**base, "profile": PROFILE_B})

    preview = _preview(app, runtime_id, v2)
    assert _profile_paths(preview), preview
    assert len(_profile_paths(preview)) >= 6, preview  # 基线口径：6 个 profile.* 变化

    # 「若应用它」的 body 必须带上目标版本的 profile（不是当前层/空）
    with app.state.session_factory() as db:
        target = config_service.effective_config_for_version(db, runtime_id, v2)
    assert target is not None and target["profile"] == PROFILE_B

    # target_sha256 == 应用后设备上报哈希（消灭「同一配置两套 sha」）
    reported = _apply_and_report(app, runtime_id, v2)
    with app.state.session_factory() as db:
        manifest = config_service.desired_manifest(db, runtime_id)
    assert preview["change_class"] == "hot_reload", preview
    assert preview["target_sha256"] == reported
    assert manifest is not None and manifest["sha256"] == reported


def test_dry_run_reports_profile_changed_in_target_version(app):
    base = default_runtime_config()
    runtime_id, _v1, v2 = _make_chain(
        app, "fix-profile-chg", {**base, "profile": PROFILE_A}, {**base, "profile": PROFILE_B})

    preview = _preview(app, runtime_id, v2)
    paths = _profile_paths(preview)
    assert {"profile.assembled_sha256", "profile.profile_slug", "profile.profile_name"} <= set(paths), preview

    reported = _apply_and_report(app, runtime_id, v2)
    assert preview["target_sha256"] == reported


def test_dry_run_reports_profile_removed_in_target_version(app):
    base = default_runtime_config()
    runtime_id, _v1, v2 = _make_chain(
        app, "fix-profile-del", {**base, "profile": PROFILE_A}, base)

    preview = _preview(app, runtime_id, v2)
    assert _profile_paths(preview), preview
    assert len(_profile_paths(preview)) >= 6, preview

    with app.state.session_factory() as db:
        target = config_service.effective_config_for_version(db, runtime_id, v2)
    assert target is not None and "profile" not in target

    reported = _apply_and_report(app, runtime_id, v2)
    assert preview["target_sha256"] == reported


# ---------------------------------------------------------------------------
# MINOR-1：manifest.change_class / GET config:diff 的基线是生效口径
# ---------------------------------------------------------------------------
def test_manifest_and_diff_use_effective_baseline_without_applied_json(client, admin_headers):
    app = client.app
    runtime_id = _runtime(app, "fix-minor1-rt")
    _bind_channel(client, admin_headers, runtime_id, "fix-minor1-ch")
    template_id, body = _template(client, admin_headers, "fix-minor1-tpl")
    v1 = _publish(client, admin_headers, template_id, body, summary="minor1-v1")
    # 应用 v1，但**不回报** applied_config_json（存量形态：只有 applied_version_id）
    with app.state.session_factory() as db:
        begin_immediate(db)
        config_service.set_desired(db, runtime_id, v1)
        runtime = db.get(Runtime, runtime_id)
        assert runtime is not None
        runtime.applied_version_id = v1
        runtime.applied_config_json = None
        db.add(runtime)
        db.commit()

    with app.state.session_factory() as db:
        manifest = config_service.desired_manifest(db, runtime_id)
    assert manifest is not None
    assert manifest["change_class"] == "hot_reload", manifest
    assert manifest["changed_paths"] == [], manifest

    diff = client.get(f"/api/v1/runtimes/{runtime_id}/config:diff", headers=admin_headers)
    assert diff.status_code == 200, diff.text
    assert diff.json()["data"]["changes"] == {}, diff.json()["data"]["changes"]


# ---------------------------------------------------------------------------
# MINOR-2：max_recovery_calls 也进发布校验（fast_tool 8 → 越界）
# ---------------------------------------------------------------------------
def test_validate_rejects_max_recovery_calls_above_ceiling(client, admin_headers):
    _runtime(client.app, "fix-minor2-rt")
    template_id, body = _template(client, admin_headers, "fix-minor2-tpl")
    bad = {
        **body,
        "runner": {**body["runner"], "mode": "fast_tool",
                   "max_model_calls": 2, "max_tool_rounds": 1, "max_recovery_calls": 8},
    }
    created = client.post("/api/v1/config-versions", json={
        "template_id": template_id, "body": bad, "change_summary": "minor2",
    }, headers=admin_headers)
    assert created.status_code == 201, created.text
    version_id = created.json()["data"]["id"]

    validated = client.post(f"/api/v1/config-versions/{version_id}/validate", headers=admin_headers)
    assert validated.status_code == 200, validated.text
    data = validated.json()["data"]
    assert data["valid"] is False, data
    codes = {(issue["code"], issue["details"].get("field")) for issue in data["issues"]}
    assert ("MODE_CEILING_EXCEEDED", "max_recovery_calls") in codes, data["issues"]

    published = client.post(f"/api/v1/config-versions/{version_id}/publish", headers=admin_headers)
    assert published.status_code == 409, published.text


# ---------------------------------------------------------------------------
# MINOR-3：存量越界版本可应用但告警；一键纠正脚本生成夹取后的 draft
# ---------------------------------------------------------------------------
def _seed_out_of_bound_published(app, name: str) -> tuple[str, dict]:
    """直接落一份 published 的 fast_tool 4/3（绕过双门，模拟存量）。"""
    body = default_runtime_config()
    body["runner"] = {**body["runner"], "mode": "fast_tool",
                      "max_model_calls": 4, "max_tool_rounds": 3, "max_recovery_calls": 2}
    with app.state.session_factory() as db:
        begin_immediate(db)
        template = config_service.create_template(
            db, name=name, scope_type="global", scope_id="", body=body, created_by=None)
        version = config_service.create_version(
            db, template_id=template.id, body=body, change_summary="legacy-4/3", created_by=None)
        version.status = "published"
        version.body_sha256 = config_service.body_sha256(body)
        version.published_at = _now()
        db.add(version)
        db.commit()
        return version.id, body


def test_apply_and_rollback_warn_on_existing_out_of_bound_version(client, admin_headers):
    app = client.app
    runtime_id = _runtime(app, "fix-minor3-rt")
    bad_version, body = _seed_out_of_bound_published(app, "fix-minor3-tpl")

    applied = client.post(
        f"/api/v1/runtimes/{runtime_id}/config:apply",
        json={"config_version_id": bad_version},
        headers={**admin_headers, "Idempotency-Key": "fix-minor3-apply"},
    )
    assert applied.status_code == 202, applied.text
    warnings = applied.json()["data"]["warnings"]
    assert {item["field"] for item in warnings} == {
        "max_model_calls", "max_tool_rounds", "max_recovery_calls"}, warnings
    assert all(item["code"] == "MODE_CEILING_EXCEEDED" for item in warnings), warnings
    assert all("clamp_version_budgets" in item["fix"] for item in warnings), warnings

    # 回滚到同一份存量越界版本：同样告警
    good = _publish_direct_ok(app, "fix-minor3-good", body)
    with app.state.session_factory() as db:
        begin_immediate(db)
        config_service.set_desired(db, runtime_id, good)
        db.commit()
    rolled = client.post(
        f"/api/v1/runtimes/{runtime_id}/config:rollback",
        json={"target_version_id": bad_version, "reason": "regression"},
        headers={**admin_headers, "Idempotency-Key": "fix-minor3-rollback"},
    )
    assert rolled.status_code == 202, rolled.text
    assert rolled.json()["data"]["warnings"], rolled.json()["data"]


def _publish_direct_ok(app, name: str, base_body: dict) -> str:
    body = json.loads(json.dumps(base_body))
    body["runner"] = {**body["runner"], "mode": "fast_tool",
                      "max_model_calls": 2, "max_tool_rounds": 1, "max_recovery_calls": 1}
    with app.state.session_factory() as db:
        begin_immediate(db)
        template = config_service.create_template(
            db, name=name, scope_type="global", scope_id="", body=body, created_by=None)
        version = config_service.create_version(
            db, template_id=template.id, body=body, change_summary="good", created_by=None)
        version.status = "published"
        version.body_sha256 = config_service.body_sha256(body)
        version.published_at = _now()
        db.add(version)
        db.commit()
        return version.id


def test_clamp_script_creates_draft_version_idempotently(app):
    from scripts import clamp_version_budgets

    _seed_out_of_bound_published(app, "fix-minor3-script-tpl")
    with app.state.session_factory() as db:
        entries = clamp_version_budgets.plan(db)
    assert len(entries) == 1, entries
    entry = entries[0]
    assert entry["clamped_body"]["runner"]["max_model_calls"] == 2
    assert entry["clamped_body"]["runner"]["max_tool_rounds"] == 1
    assert entry["clamped_body"]["runner"]["max_recovery_calls"] == 1
    # 原始 body 未被就地修改
    assert entry["version"].body_json and json.loads(entry["version"].body_json)[
        "runner"]["max_model_calls"] == 4

    with app.state.session_factory() as db:
        begin_immediate(db)
        first = clamp_version_budgets.apply_entry(db, entry)
        db.commit()
    assert first["skipped"] is False
    with app.state.session_factory() as db:
        created = db.get(ConfigVersion, first["created_version_id"])
        assert created is not None and created.status == "draft"
        assert config_service.version_mode_ceiling_warnings(created) == []
        # 幂等：再跑一次不重复生成
        second = clamp_version_budgets.apply_entry(db, clamp_version_budgets.plan(db)[0])
    assert second["skipped"] is True
    assert second["existing_version_id"] == first["created_version_id"]


# ---------------------------------------------------------------------------
# MINOR-4：Node 命令的 FA_NODE_RUNTIME_CONTAINER 与 Runtime --name 同规则
# ---------------------------------------------------------------------------
def test_node_command_container_matches_runtime_name(client, admin_headers):
    runtime_id = str(uuid.uuid4())
    node = client.post("/api/v1/nodes", json={"name": "fix-minor4-node", "host_label": ""},
                       headers=admin_headers)
    assert node.status_code == 201, node.text
    node_id = node.json()["data"]["id"]
    with client.app.state.session_factory() as db:
        begin_immediate(db)
        db.add(Runtime(
            id=runtime_id, node_id=node_id, name="fix-minor4-rt", status="online",
            runtime_version="0.1.0", protocol_version="1.0",
            capabilities_json='["fast_runner"]', created_at=_now(), updated_at=_now(),
        ))
        db.commit()

    issued = client.post(f"/api/v1/nodes/{node_id}/enrollment", headers=admin_headers)
    assert issued.status_code == 201, issued.text
    command = issued.json()["data"]["deployment"]["command"]
    expected = enrollment_protocol.runtime_container_name(runtime_id)
    assert f"FA_NODE_RUNTIME_CONTAINER={expected}" in command, command

    runtime_issued = client.post(f"/api/v1/runtimes/{runtime_id}/enrollment", headers=admin_headers)
    assert runtime_issued.status_code == 201, runtime_issued.text
    runtime_command = runtime_issued.json()["data"]["deployment"]["command"]
    assert f"--name {expected} " in runtime_command, runtime_command

    # 无已知 runtime_id 时回落配置默认值（不猜名字）
    fallback = enrollment_protocol.node_deployment_command(
        node_id=node_id, node_name="n", enrollment_token="t", console_url="http://c",
        image="img", network="net", runtime_container="flash-agent-runtime",
    )
    assert "FA_NODE_RUNTIME_CONTAINER=flash-agent-runtime" in fallback.command


# ---------------------------------------------------------------------------
# MINOR-5：灰度期间新增组织级通道 → PILOT_ORG_SECTION_CHANGED（不是 sha_mismatch）
# ---------------------------------------------------------------------------
def test_canary_org_channel_change_is_not_reported_as_sha_mismatch(client, admin_headers):
    app = client.app
    pilot = _runtime(app, "fix-minor5-pilot")
    peer = _runtime(app, "fix-minor5-peer")
    _bind_channel(client, admin_headers, pilot, "fix-minor5-ch")
    group_id = _group(client, admin_headers, "fix-minor5-group", [pilot, peer])
    template_id, body = _template(client, admin_headers, "fix-minor5-tpl")
    v1 = _publish(client, admin_headers, template_id, body, summary="minor5-v1")
    for runtime_id in (pilot, peer):
        _report_applied(app, runtime_id, v1)
    v2_body = {**body, "runner": {**body["runner"], "max_visible_tools": 8}}
    v2 = _publish(client, admin_headers, template_id, v2_body, summary="minor5-v2")

    created = client.post(
        f"/api/v1/runtime-groups/{group_id}/canary",
        json={"config_version_id": v2, "pilot_runtime_id": pilot, "batch_size": 1},
        headers={**admin_headers, "Idempotency-Key": "fix-minor5-create"},
    )
    assert created.status_code == 201, created.text
    canary_id = created.json()["data"]["id"]
    _report_applied(app, pilot, v2)

    # 应用之后才新增组织级通道：期望哈希随之移动，设备仍跑应用时的配置
    _bind_channel(client, admin_headers, pilot, "fix-minor5-ch-late")

    advanced = client.post(f"/api/v1/canary/{canary_id}/advance",
                           headers={**admin_headers, "Idempotency-Key": "fix-minor5-a1"})
    assert advanced.status_code == 200, advanced.text
    data = advanced.json()["data"]
    assert data["status"] == "stopped", data
    assert data["stop_reason"] == "PILOT_ORG_SECTION_CHANGED", data
    pilot_entry = data["results"][pilot]
    checks = {check["check"]: check for check in pilot_entry["health"]["checks"]}
    sha_check = checks["effective_config_sha256"]
    assert sha_check["ok"] is False and sha_check["reason"] == "org_section_changed", sha_check
    assert any(path.startswith("channels") for path in pilot_entry["error"]["changed_paths"]), pilot_entry

    # 真·不一致（设备报了个谁都不认的哈希）仍是 sha_mismatch
    with app.state.session_factory() as db:
        begin_immediate(db)
        runtime = db.get(Runtime, pilot)
        assert runtime is not None
        runtime.effective_config_sha256 = "f" * 64
        db.add(runtime)
        db.commit()
    retried = client.post(f"/api/v1/canary/{canary_id}/advance",
                          headers={**admin_headers, "Idempotency-Key": "fix-minor5-a2"})
    assert retried.status_code == 200, retried.text
    retried_data = retried.json()["data"]
    assert retried_data["stop_reason"] == "PILOT_UNHEALTHY", retried_data


# ---------------------------------------------------------------------------
# MINOR-6：层集单次解析 + 不就地修改入参
# ---------------------------------------------------------------------------
def test_effective_config_for_version_resolves_layers_once(app, monkeypatch):
    base = default_runtime_config()
    runtime_id, _v1, v2 = _make_chain(app, "fix-minor6-once", base, {**base, "profile": PROFILE_B})
    calls: list[str] = []
    original = config_service.runtime_layers

    def counting(db, rid, *, source="desired", ensure_defaults=True):
        calls.append(rid)
        return original(db, rid, source=source, ensure_defaults=ensure_defaults)

    monkeypatch.setattr(config_service, "runtime_layers", counting)
    with app.state.session_factory() as db:
        body = config_service.effective_config_for_version(db, runtime_id, v2)
    assert body is not None and body["profile"] == PROFILE_B
    assert len(calls) == 1, calls


def test_apply_runtime_sections_does_not_mutate_input_body(app):
    runtime_id, _v1, _v2 = _make_chain(
        app, "fix-minor6-mut", default_runtime_config(), default_runtime_config())
    with app.state.session_factory() as db:
        layers = config_service.runtime_layers(db, runtime_id)
        source = {"profile": {"profile_slug": "keep-me"}, "channels": [{"id": "keep"}]}
        returned = config_service.apply_runtime_sections(db, runtime_id, layers, source)
    # 当前层没有 profile / 无登记通道 → 结果里应剔除，但入参必须原样
    assert "profile" not in returned and "channels" not in returned
    assert source == {"profile": {"profile_slug": "keep-me"}, "channels": [{"id": "keep"}]}


# ---------------------------------------------------------------------------
# 共用辅助（API 侧）
# ---------------------------------------------------------------------------
def _runtime(app, name: str, *, status: str = "online") -> str:
    runtime_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        begin_immediate(db)
        db.add(Runtime(
            id=runtime_id, node_id=None, name=name, status=status,
            runtime_version="0.1.0", protocol_version="1.0",
            capabilities_json='["fast_runner", "wecom_ws"]',
            created_at=_now(), updated_at=_now(),
        ))
        db.commit()
    return runtime_id


def _bind_channel(client, headers, runtime_id: str, name: str) -> dict:
    response = client.post("/api/v1/channels", json={
        "name": name, "channel_type": "web", "settings": {}, "runtime_id": runtime_id,
    }, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["data"]


def _template(client, headers, name: str) -> tuple[str, dict]:
    body = default_runtime_config()
    response = client.post("/api/v1/config-templates", json={
        "name": name, "scope_type": "global", "scope_id": "", "body": body,
    }, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["data"]["id"], body


def _publish(client, headers, template_id: str, body: dict, *, summary: str) -> str:
    created = client.post("/api/v1/config-versions", json={
        "template_id": template_id, "body": body, "change_summary": summary,
    }, headers=headers)
    assert created.status_code == 201, created.text
    version_id = created.json()["data"]["id"]
    validated = client.post(f"/api/v1/config-versions/{version_id}/validate", headers=headers)
    assert validated.status_code == 200, validated.text
    assert validated.json()["data"]["valid"] is True, validated.text
    published = client.post(f"/api/v1/config-versions/{version_id}/publish", headers=headers)
    assert published.status_code == 200, published.text
    return version_id


def _report_applied(app, runtime_id: str, version_id: str) -> None:
    with app.state.session_factory() as db:
        begin_immediate(db)
        sha = config_service.body_sha256(config_service.effective_config(db, runtime_id))
        handlers._handle_config_applied(
            db,
            device_type="runtime",
            device_id=runtime_id,
            envelope=Envelope(
                type=EnvelopeType.CONFIG_APPLIED,
                payload={"version_id": version_id, "sha256": sha},
            ),
            settings=app.state.settings,
        )
        db.commit()


def _group(client, headers, name: str, runtime_ids: list[str]) -> str:
    group = client.post("/api/v1/runtime-groups", json={"name": name},
                        headers=headers).json()["data"]
    added = client.post(f"/api/v1/runtime-groups/{group['id']}/members",
                        json={"runtime_ids": runtime_ids}, headers=headers)
    assert added.status_code == 200, added.text
    return group["id"]
