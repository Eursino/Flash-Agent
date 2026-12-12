"""v1.3 方案甲**基线探针**（baseline/fixed 两棵树各跑一次，输出对比 JSON）。

不是回归门禁：只观测「同一组产品链路在基线 / 修复后的行为差异」，把结果打印成
``PROBE {json}`` 一行，作为证伪证据（基线红 → 修复绿）。

覆盖：
1. ``POST /config-versions/{id}/retire`` 是否存在（基线 404 → 修复 200/409+错误码）；
2. 终态灰度（stopped）后能否删版本（基线 409 ``CANARY_HISTORY`` → 修复先退役再删除）；
3. ``publish`` 出参是否带 ``distribution_mode`` / ``affected_summary``；
4. 超上限文案（基线英文 ``is greater than the maximum`` → 修复 ``384K（393216）``）。
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from console.services import config_service
from tests.test_cfg008_canary_rollout import (
    advance,
    create_canary,
    make_group,
    make_template,
    publish,
    report_applied,
)
from tests.test_groups_canary import make_runtime


@pytest.fixture()
def app(settings):
    from console.main import create_app

    settings.control_enabled = False
    return create_app(settings)


@pytest.fixture()
def client(seeded):
    with TestClient(seeded, base_url="http://testserver") as test_client:
        yield test_client


def test_probe_baseline_vs_fixed(client, admin_headers):
    app = client.app
    out: dict = {}

    # 1) 退役端点 + 发布口径（无 Runtime 命中 → 版本「已停用」）
    template_id, body = make_template(client, admin_headers, "probe-tpl", max_model_calls=1)
    created = client.post("/api/v1/config-versions", json={
        "template_id": template_id, "body": body, "change_summary": "probe",
    }, headers=admin_headers)
    version_id = created.json()["data"]["id"]
    client.post(f"/api/v1/config-versions/{version_id}/validate", headers=admin_headers)
    published = client.post(f"/api/v1/config-versions/{version_id}/publish", headers=admin_headers)
    payload = published.json()["data"]
    out["publish_status"] = published.status_code
    out["publish_keys"] = sorted(payload)
    out["distribution_mode"] = payload.get("distribution_mode")
    out["affected_summary"] = payload.get("affected_summary")

    retired = client.post(f"/api/v1/config-versions/{version_id}/retire", headers=admin_headers)
    out["retire_status"] = retired.status_code
    out["retire_body"] = (
        retired.json().get("error", {}).get("code")
        or retired.json().get("data", {}).get("status")
    )
    deleted_after_retire = client.delete(
        f"/api/v1/config-versions/{version_id}", headers=admin_headers
    )
    out["delete_after_retire"] = deleted_after_retire.status_code

    # 2) 终态灰度后的删除口径（基线：CANARY_HISTORY 锁死）
    runtime_id = make_runtime(app, "probe-solo")
    group_id = make_group(client, admin_headers, "probe-group", [runtime_id])
    tpl2, body2 = make_template(client, admin_headers, "probe-tpl2", max_model_calls=1)
    v1, _ = publish(client, admin_headers, tpl2, body2, summary="probe-v1")
    report_applied(app, runtime_id, v1)
    v2, _ = publish(client, admin_headers, tpl2,
                    {**body2, "runner": {**body2["runner"], "max_model_calls": 2}},
                    summary="probe-v2")
    created_canary = create_canary(client, admin_headers, group_id, v2, runtime_id, key="probe-c")
    canary_id = created_canary.json()["data"]["id"]
    advance(client, admin_headers, canary_id)
    back = client.post(
        f"/api/v1/runtimes/{runtime_id}/config:apply", json={"config_version_id": v1},
        headers={**admin_headers, "Idempotency-Key": "probe-back"},
    )
    out["apply_back_status"] = back.status_code
    report_applied(app, runtime_id, v1)
    delete_hist = client.delete(f"/api/v1/config-versions/{v2}", headers=admin_headers)
    out["delete_with_history_status"] = delete_hist.status_code
    out["delete_with_history_code"] = delete_hist.json().get("error", {}).get("code")
    out["delete_with_history_blockers"] = sorted(
        b["code"] for b in delete_hist.json().get("error", {}).get("details", {}).get("blockers", [])
    )
    retire_hist = client.post(f"/api/v1/config-versions/{v2}/retire", headers=admin_headers)
    out["retire_with_history_status"] = retire_hist.status_code

    # 3) 超上限文案
    outcome = config_service.validate_config_body(
        {"provider": {"max_tokens": "384.5K"}}, partial=True
    )
    out["over_ceiling_error"] = outcome.errors[:1]

    print("PROBE " + json.dumps(out, ensure_ascii=False, sort_keys=True))
