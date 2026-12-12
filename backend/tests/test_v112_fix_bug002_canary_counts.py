"""v1.1.2 BUG-002 证伪用例：灰度**终态**计数/进度必须固化在完成时刻。

缺陷（`docs/test_report_v112_verify.md` BUG-002）：`canary_service.canary_payload()`
每次请求都用 ``_member_counts(db, canary, version)`` 拿 **Runtime 当前 applied_version_id**
与目标版本比对实时回算；终态（succeeded/stopped/failed）未冻结计数。因此：

    GET /api/v1/canary/{id}
    {"status": "succeeded", "phase": "done", "applied_count": 0,
     "progress": {"complete": false, "percent": 0.0}}

—— `status=succeeded` 与 `progress.complete=false` 自相矛盾，轮询 `progress.complete`
的集成方会误判。成员回滚是正常运维动作，不该改写**历史**灰度的事实。

修复：终态计数改读 append-only 的 ``results_json``（完成时刻快照），
``progress.complete`` 终态下与 status 一致（succeeded=true / stopped·failed=false），
非终态继续实时重算（不回归）。

本文件全部走**真实产品链路**：发布 → 建灰度 → Runtime 上报 CONFIG_APPLIED（真实
handler 同路径）→ advance；「回滚」也用 ``POST /runtimes/{id}/config:apply`` +
CONFIG_APPLIED 回执，而不是直接改库。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from console.db.models import Runtime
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
def get_canary(client, headers, canary_id: str) -> dict:
    response = client.get(f"/api/v1/canary/{canary_id}", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def rollback_member(app, client, headers, runtime_id: str, version_id: str, *, key: str) -> None:
    """正常运维动作：把成员切回旧版本（真实下发 + 真实 CONFIG_APPLIED 回执）。"""
    response = client.post(
        f"/api/v1/runtimes/{runtime_id}/config:apply",
        json={"config_version_id": version_id},
        headers={**headers, "Idempotency-Key": key},
    )
    assert response.status_code == 202, response.text
    report_applied(app, runtime_id, version_id)
    with app.state.session_factory() as db:
        assert db.get(Runtime, runtime_id).applied_version_id == version_id


def prepare(client, headers, app, *, count: int, name: str, new_calls: int = 2):
    """真实上线前状态：v1 全机队已应用 → 发布 v2（灰度目标）。"""
    ids = [make_runtime(app, f"{name}-{index}") for index in range(count)]
    group_id = make_group(client, headers, f"{name}-group", ids)
    template_id, body = make_template(client, headers, f"{name}-tpl", max_model_calls=1)
    v1, _ = publish(client, headers, template_id, body, summary=f"{name}-v1")
    for runtime_id in ids:
        report_applied(app, runtime_id, v1)
    v2, _ = publish(
        client, headers, template_id,
        {**body, "runner": {**body["runner"], "max_model_calls": new_calls}},
        summary=f"{name}-v2",
    )
    return ids, group_id, v1, v2


# ---------------------------------------------------------------------------
# 1) 核心证伪：succeeded 灰度成员回滚后，计数仍固化、complete 与 status 一致
# ---------------------------------------------------------------------------
def test_succeeded_canary_counts_frozen_after_member_rollback(client, admin_headers):
    app = client.app
    ids, group_id, v1, v2 = prepare(client, admin_headers, app, count=1, name="bug002-solo")
    runtime_id = ids[0]
    canary = create_canary(client, admin_headers, group_id, v2, runtime_id,
                           key="bug002-solo-create").json()["data"]
    report_applied(app, runtime_id, v2)
    done = advance(client, admin_headers, canary["id"], key="bug002-solo-a1")
    assert done["status"] == "succeeded", done
    assert done["applied_count"] == done["member_count"] == 1
    assert done["progress"]["complete"] is True

    # 运维把成员回滚到 v1：Runtime 当前 applied 不再是目标版本
    rollback_member(app, client, admin_headers, runtime_id, v1, key="bug002-solo-rb")

    fetched = get_canary(client, admin_headers, canary["id"])
    # 终态事实不变：status/每台结果/批次流水都还是完成时刻的结论
    assert fetched["status"] == "succeeded"
    assert fetched["phase"] == "done"
    assert fetched["stop_reason"] is None
    assert fetched["results"][runtime_id]["status"] == "applied"
    assert fetched["batches"][0]["status"] == "applied"
    # 计数固化（修复点）：不再因为成员回滚而掉成 0
    assert fetched["applied_count"] == fetched["member_count"] == 1
    assert fetched["progress"]["applied_count"] == 1
    assert fetched["progress"]["member_count"] == 1
    assert fetched["progress"]["not_applied_count"] == 0
    assert fetched["progress"]["skipped_count"] == 0
    assert fetched["progress"]["failed_count"] == 0
    assert fetched["progress"]["percent"] == 100.0
    # complete 与 status 一致
    assert fetched["progress"]["complete"] is True

    # 终态再推进不改变任何事实（幂等返回，不重算计数）
    again = advance(client, admin_headers, canary["id"], key="bug002-solo-a2")
    assert again["status"] == "succeeded"
    assert again["applied_count"] == 1
    assert again["progress"]["complete"] is True


def test_succeeded_multi_member_counts_frozen_after_rollback(client, admin_headers):
    """多成员全量完成后回滚部分成员：计数仍 100%（不是只剩未回滚的那台）。"""
    app = client.app
    ids, group_id, v1, v2 = prepare(client, admin_headers, app, count=2, name="bug002-mm")
    canary = create_canary(client, admin_headers, group_id, v2, ids[0],
                           key="bug002-mm-create").json()["data"]
    report_applied(app, ids[0], v2)
    step = advance(client, admin_headers, canary["id"], key="bug002-mm-a1")
    assert step["batches"][-1]["runtime_ids"] == [ids[1]]
    report_applied(app, ids[1], v2)
    done = advance(client, admin_headers, canary["id"], key="bug002-mm-a2")
    assert done["status"] == "succeeded", done
    assert done["applied_count"] == 2

    rollback_member(app, client, admin_headers, ids[1], v1, key="bug002-mm-rb")

    fetched = get_canary(client, admin_headers, canary["id"])
    assert fetched["status"] == "succeeded"
    assert fetched["applied_count"] == 2 == fetched["member_count"]
    assert fetched["progress"]["applied_count"] == 2
    assert fetched["progress"]["not_applied_count"] == 0
    assert fetched["progress"]["percent"] == 100.0
    assert fetched["progress"]["complete"] is True


# ---------------------------------------------------------------------------
# 2) 其余终态（stopped）同样固化：计数不随成员回滚漂移，complete=false 与 status 一致
# ---------------------------------------------------------------------------
def test_stopped_canary_counts_frozen_after_member_rollback(client, admin_headers):
    app = client.app
    ids, group_id, v1, v2 = prepare(client, admin_headers, app, count=3, name="bug002-stop")
    canary = create_canary(client, admin_headers, group_id, v2, ids[0],
                           key="bug002-stop-create").json()["data"]
    report_applied(app, ids[0], v2)
    advance(client, admin_headers, canary["id"], key="bug002-stop-a1")  # 批 1 = [ids[1]]
    report_applied(app, ids[1], v2)
    # 第三台在轮到自己之前被注销 → 灰度 stopped（已应用 2 台、失败 1 台）
    set_runtime(app, ids[2], status="revoked")
    stopped = advance(client, admin_headers, canary["id"], key="bug002-stop-a2")
    assert stopped["status"] == "stopped", stopped
    assert stopped["applied_count"] == 2
    assert stopped["progress"]["failed_count"] == 1

    for runtime_id in ids[:2]:
        rollback_member(app, client, admin_headers, runtime_id, v1,
                        key=f"bug002-stop-rb-{runtime_id}")

    fetched = get_canary(client, admin_headers, canary["id"])
    assert fetched["status"] == "stopped"
    assert fetched["applied_count"] == 2
    assert fetched["progress"]["applied_count"] == 2
    assert fetched["progress"]["member_count"] == 3
    assert fetched["progress"]["not_applied_count"] == 1
    assert fetched["progress"]["failed_count"] == 1
    assert fetched["progress"]["percent"] == 66.7
    # stopped 是「已收口但未成功完成」：complete=false 与 status 一致
    assert fetched["progress"]["complete"] is False


# ---------------------------------------------------------------------------
# 4) succeeded 的快照必须 100%：成员先于批次结算应用（真实链路：灰度前设备已应用
#    已发布的目标版本）时，完成时刻要把 results 补记为 applied，快照不短斤少两
# ---------------------------------------------------------------------------
def test_succeeded_snapshot_settles_member_applied_before_batch(client, admin_headers):
    app = client.app
    ids, group_id, v1, v2 = prepare(client, admin_headers, app, count=2, name="bug002-early")
    # 灰度前设备就应用了已发布的目标版本（非灰度发布语义允许）：成员 2 已 applied=v2
    report_applied(app, ids[1], v2)
    with app.state.session_factory() as db:
        assert db.get(Runtime, ids[1]).applied_version_id == v2

    canary = create_canary(client, admin_headers, group_id, v2, ids[0],
                           key="bug002-early-create").json()["data"]
    # 试点未应用 → 可重试停止；应用后再次推进 → 试点通过，扩批时成员 2 的批次
    # 还没结算（results=desired_set），但 Runtime 已经是目标版本
    assert advance(client, admin_headers, canary["id"],
                   key="bug002-early-a1")["stop_reason"] == "PILOT_NOT_APPLIED"
    report_applied(app, ids[0], v2)
    done = advance(client, admin_headers, canary["id"], key="bug002-early-a2")
    assert done["status"] == "succeeded", done
    # 完成时刻把「实际已应用但 results 未结算」的成员补记为 applied：快照即 100%
    assert done["results"][ids[1]]["status"] == "applied"
    assert done["applied_count"] == done["member_count"] == 2
    assert done["progress"]["applied_count"] == 2
    assert done["progress"]["not_applied_count"] == 0
    assert done["progress"]["complete"] is True
    assert done["progress"]["percent"] == 100.0

    # 回滚其中一台后，终态快照仍然是 2/2（BUG-002 的核心断言）
    rollback_member(app, client, admin_headers, ids[1], v1, key="bug002-early-rb")
    fetched = get_canary(client, admin_headers, canary["id"])
    assert fetched["status"] == "succeeded"
    assert fetched["applied_count"] == 2 == fetched["member_count"]
    assert fetched["progress"]["complete"] is True
    assert fetched["progress"]["percent"] == 100.0


# ---------------------------------------------------------------------------
# 3) 非终态实时口径不回归：成员回滚后活跃灰度必须如实掉到 0，并据此停车
# ---------------------------------------------------------------------------
def test_active_canary_counts_stay_live_before_terminal(client, admin_headers):
    app = client.app
    ids, group_id, v1, v2 = prepare(client, admin_headers, app, count=1, name="bug002-live")
    runtime_id = ids[0]
    canary = create_canary(client, admin_headers, group_id, v2, runtime_id,
                           key="bug002-live-create").json()["data"]

    # 尚未 advance（status=pending，非终态）：实时反映 Runtime 已应用
    report_applied(app, runtime_id, v2)
    applied_now = get_canary(client, admin_headers, canary["id"])
    assert applied_now["status"] == "pending"
    assert applied_now["applied_count"] == 1
    assert applied_now["progress"]["applied_count"] == 1

    # 成员回滚 → 非终态必须实时重算（0/1），不能复用任何快照
    rollback_member(app, client, admin_headers, runtime_id, v1, key="bug002-live-rb")
    reverted = get_canary(client, admin_headers, canary["id"])
    assert reverted["status"] == "pending"
    assert reverted["applied_count"] == 0
    assert reverted["progress"]["applied_count"] == 0
    assert reverted["progress"]["not_applied_count"] == 1
    assert reverted["progress"]["percent"] == 0.0
    assert reverted["progress"]["complete"] is False

    # 推进时按当前事实判定：试点未应用 → stopped（PILOT_NOT_APPLIED），不假成功
    stopped = advance(client, admin_headers, canary["id"], key="bug002-live-a1")
    assert stopped["status"] == "stopped"
    assert stopped["stop_reason"] == "PILOT_NOT_APPLIED"
    # 收口那一刻的计数成为快照：0 应用 / 1 失败
    assert stopped["applied_count"] == 0
    assert stopped["progress"]["failed_count"] == 1
    assert stopped["progress"]["complete"] is False
