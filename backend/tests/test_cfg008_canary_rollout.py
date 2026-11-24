"""CFG-008 效果级回归：批量灰度发布（试点 → 分组分批 → 全量；失败停止 + 差异展示）。

对照 ``docs/requirements_coverage_audit.md``：

* **CFG-008（P1，G-18）**：原状是「``canary`` 路由存在，未做真机灰度效果（只有 1 台可发）」。
  本文件断言的是**副作用**而不是状态字符串：

  - 试点应用失败 / 健康异常 → 后续成员 **0 下发**（用真实下发计划器
    ``ControlPlane._collect_config_pushes`` 取「此刻会发给谁」的集合）；
  - 成功路径 → 每批只下发 ``batch_size`` 台，逐批扩大，最后全量；
  - 失败 Runtime 的差异（desired/applied/error/config_diff）在 API 上可见；
  - 每批写入 ``config.canary.batch`` 审计行 + ``batches_json`` 流水。

本文件的 ``app`` 覆盖 conftest 的同名 fixture：关闭后台调度循环（``control_enabled=False``），
让 Runtime 保持用例设置的状态（否则 ``_sweep_offline`` 会在毫秒级把「无 WebSocket 连接」
的 Runtime 全打成 offline，下发计划器永远取不到命令，断言就变成假绿）。
下发计划器本身仍是真实实现，未 mock 被测函数。
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from console.control.plane import ControlPlane
from console.db.base import begin_immediate
from console.db.models import AuditEvent, CanaryRelease, Runtime
from tests.test_groups_canary import (
    clear_desired,
    make_runtime,
    publish_version,
    set_applied,
)


@pytest.fixture()
def app(settings):
    """关闭后台调度：本文件直接驱动真实下发计划器，避免 tick 竞态造成 flake。"""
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
def make_group(client, headers, name: str, runtime_ids: list[str]) -> str:
    group = client.post("/api/v1/runtime-groups", json={"name": name},
                        headers=headers).json()["data"]
    added = client.post(f"/api/v1/runtime-groups/{group['id']}/members",
                        json={"runtime_ids": runtime_ids}, headers=headers)
    assert added.status_code == 200, added.text
    return group["id"]


def create_canary(client, headers, group_id: str, version_id: str, pilot: str,
                  *, batch_size: int = 1, key: str = "canary-key"):
    response = client.post(
        f"/api/v1/runtime-groups/{group_id}/canary",
        json={"config_version_id": version_id, "pilot_runtime_id": pilot,
              "batch_size": batch_size},
        headers={**headers, "Idempotency-Key": key},
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]


def advance(client, headers, canary_id: str) -> dict:
    response = client.post(f"/api/v1/canary/{canary_id}/advance", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def dispatched_runtime_ids(app) -> set[str]:
    """真实下发计划器此刻会下发的 Runtime 集合（控制面实际派发面）。"""
    plane = ControlPlane(app.state.session_factory, app.state.settings, app.state.hub)
    with app.state.session_factory() as db:
        begin_immediate(db)
        specs = plane._collect_config_pushes(db)
        db.commit()
    return {spec.device_id for spec in specs if spec.kind == "config"}


def desired_ids(app, runtime_ids: list[str]) -> dict[str, str | None]:
    with app.state.session_factory() as db:
        return {rid: db.get(Runtime, rid).desired_version_id for rid in runtime_ids}


def set_runtime(app, runtime_id: str, **fields) -> None:
    with app.state.session_factory() as db:
        begin_immediate(db)
        runtime = db.get(Runtime, runtime_id)
        for key, value in fields.items():
            setattr(runtime, key, value)
        db.add(runtime)
        db.commit()


def canary_audits(app, canary_id: str) -> list[dict]:
    with app.state.session_factory() as db:
        rows = (
            db.query(AuditEvent)
            .filter(AuditEvent.action == "config.canary.batch",
                    AuditEvent.target_id == canary_id)
            .order_by(AuditEvent.created_at)
            .all()
        )
        return [json.loads(row.detail_json) for row in rows]


def build_fleet(app, count: int) -> list[str]:
    """造 ``count`` 台 Runtime；desired 由调用方在发布版本后统一清空。"""
    return [make_runtime(app, f"expand-{index}") for index in range(count)]


# ---------------------------------------------------------------------------
# 1) 试点失败 → 停止 + 差异展示 + 后续 0 下发（且可重试）
# ---------------------------------------------------------------------------
def test_pilot_not_applied_stops_rollout_and_shows_diff(client, admin_headers):
    app = client.app
    ids = build_fleet(app, 4)
    group_id = make_group(client, admin_headers, "cfg008-stop", ids)
    version_id = publish_version(app, name="cfg008-stop-v1")
    # 发布会把 desired 指向全局模板的全部 Runtime；灰度前先清空（模拟「上线前」）
    clear_desired(app, ids)

    canary = create_canary(client, admin_headers, group_id, version_id, ids[0])
    assert canary["status"] == "pending"
    assert canary["batch_size"] == 1
    # 只有试点被下发；其余成员此刻不在下发计划里
    assert dispatched_runtime_ids(app) == {ids[0]}

    stopped = advance(client, admin_headers, canary["id"])
    assert stopped["status"] == "stopped"
    assert stopped["stop_reason"] == "PILOT_NOT_APPLIED"

    # 失败 Runtime + 差异：desired 是目标版本、applied 为空、错误码可读
    failure = stopped["failure"]
    assert failure["runtime_id"] == ids[0]
    assert failure["status"] == "pilot_not_applied"
    assert failure["desired_version_id"] == version_id
    assert failure["applied_version_id"] is None
    assert failure["error"]["code"] == "PILOT_NOT_APPLIED"

    # 副作用断言：后续成员一台都没拿到 desired，下发计划里也没有它们
    assert desired_ids(app, ids[1:]) == {rid: None for rid in ids[1:]}
    assert dispatched_runtime_ids(app).isdisjoint(ids[1:])

    # 已停止：非试点原因的停止不再推进（扩大阶段下发无法撤回）
    assert advance(client, admin_headers, canary["id"])["status"] == "stopped"


def test_pilot_unhealthy_stops_rollout_zero_downstream(client, admin_headers):
    app = client.app
    ids = build_fleet(app, 4)
    group_id = make_group(client, admin_headers, "cfg008-unhealthy", ids)
    version_id = publish_version(app, name="cfg008-unhealthy-v1")
    clear_desired(app, ids)
    canary = create_canary(client, admin_headers, group_id, version_id, ids[0])

    # 试点已应用，但设备上报健康异常（degraded = 组件级异常 / 应用失败上报）
    set_applied(app, ids[0], version_id)
    set_runtime(app, ids[0], status="degraded")

    stopped = advance(client, admin_headers, canary["id"])
    assert stopped["status"] == "stopped"
    assert stopped["stop_reason"] == "PILOT_UNHEALTHY"
    health = stopped["failure"]["health"]
    assert health["ok"] is False
    assert {check["check"]: check["ok"] for check in health["checks"]}[
        "runtime_health_status"] is False
    assert health["connectivity"] == "reachable"  # degraded 仍有控制连接，但健康异常

    assert desired_ids(app, ids[1:]) == {rid: None for rid in ids[1:]}
    assert dispatched_runtime_ids(app).isdisjoint(ids[1:])

    # 试点修好（恢复 online + 已应用）→ 允许再次 advance 继续灰度
    set_runtime(app, ids[0], status="online")
    resumed = advance(client, admin_headers, canary["id"])
    assert resumed["status"] == "expanding", resumed
    assert resumed["batches"][0]["status"] == "applied"
    assert desired_ids(app, [ids[1]]) == {ids[1]: version_id}


# ---------------------------------------------------------------------------
# 2) 成功路径：逐批扩大（batch_size=2），最后全量
# ---------------------------------------------------------------------------
def test_success_path_expands_batch_by_batch_to_full(client, admin_headers):
    app = client.app
    ids = build_fleet(app, 6)
    group_id = make_group(client, admin_headers, "cfg008-batches", ids)
    version_id = publish_version(app, name="cfg008-batches-v1")
    clear_desired(app, ids)
    canary = create_canary(client, admin_headers, group_id, version_id, ids[0],
                           batch_size=2)

    # 试点已应用 + 健康 → 第一批只下发 2 台
    set_applied(app, ids[0], version_id)
    step1 = advance(client, admin_headers, canary["id"])
    assert step1["status"] == "expanding"
    assert step1["batch_size"] == 2
    assert [b["runtime_ids"] for b in step1["batches"]] == [[ids[0]], ids[1:3]]
    assert dispatched_runtime_ids(app) == set(ids[1:3])
    assert desired_ids(app, ids[3:]) == {rid: None for rid in ids[3:]}
    assert step1["progress"]["planned_batches"] == 4  # 试点 + 3 批
    assert step1["progress"]["completed_batches"] == 2

    # 第一批应用完成 → 第二批
    for runtime_id in ids[1:3]:
        set_applied(app, runtime_id, version_id)
    step2 = advance(client, admin_headers, canary["id"])
    assert step2["status"] == "expanding"
    assert step2["batches"][-1]["runtime_ids"] == ids[3:5]
    assert dispatched_runtime_ids(app) == set(ids[3:5])
    assert desired_ids(app, [ids[5]]) == {ids[5]: None}
    assert step2["progress"]["applied_count"] == 3

    # 第二批应用完成 → 第三批（最后 1 台）
    for runtime_id in ids[3:5]:
        set_applied(app, runtime_id, version_id)
    step3 = advance(client, admin_headers, canary["id"])
    assert step3["status"] == "expanding"
    assert step3["batches"][-1]["runtime_ids"] == [ids[5]]
    assert dispatched_runtime_ids(app) == {ids[5]}

    # 全量应用 → succeeded，进度 100%
    set_applied(app, ids[5], version_id)
    done = advance(client, admin_headers, canary["id"])
    assert done["status"] == "succeeded"
    assert done["phase"] == "done"
    assert done["applied_count"] == 6
    assert done["progress"]["percent"] == 100.0
    assert dispatched_runtime_ids(app) == set()

    # 批次流水与审计：试点 1 批 + 扩大 3 批 = 4 条 config.canary.batch
    assert [b["seq"] for b in done["batches"]] == [0, 1, 2, 3]
    assert all(b["status"] != "running" for b in done["batches"])
    audits = canary_audits(app, canary["id"])
    assert [entry["batch_seq"] for entry in audits] == [0, 1, 2, 3]
    assert [entry["dispatched_runtime_ids"] for entry in audits[1:]] == [
        ids[1:3], ids[3:5], [ids[5]],
    ]

    # 每阶段状态/进度可查（GET 与推进返回一致，流水已持久化）
    fetched = client.get(f"/api/v1/canary/{canary['id']}", headers=admin_headers)
    assert fetched.status_code == 200
    assert fetched.json()["data"]["batches"] == done["batches"]
    assert fetched.json()["data"]["progress"] == done["progress"]


# ---------------------------------------------------------------------------
# 3) 扩大阶段成员失败 → 停止，同批后续 + 后续批次 0 下发
# ---------------------------------------------------------------------------
def test_batch_failure_stops_remaining_members(client, admin_headers):
    app = client.app
    ids = build_fleet(app, 6)
    # expand-3 缺 fast_runner 能力（flash 引擎）→ readiness 挡下，且无法靠重试自愈
    set_runtime(app, ids[3], capabilities_json=json.dumps(["mcp"]))
    group_id = make_group(client, admin_headers, "cfg008-blocked", ids)
    version_id = publish_version(app, name="cfg008-blocked-v1")
    clear_desired(app, ids)
    canary = create_canary(client, admin_headers, group_id, version_id, ids[0],
                           batch_size=2)

    set_applied(app, ids[0], version_id)
    advance(client, admin_headers, canary["id"])  # 第一批 ids[1:3]
    for runtime_id in ids[1:3]:
        set_applied(app, runtime_id, version_id)

    stopped = advance(client, admin_headers, canary["id"])  # 第二批 [ids[3], ids[4]]
    assert stopped["status"] == "stopped"
    assert stopped["stop_reason"] == f"MEMBER_NOT_READY:{ids[3]}"
    failure = stopped["failure"]
    assert failure["runtime_id"] == ids[3]
    assert failure["status"] == "blocked"
    assert failure["desired_version_id"] == version_id
    assert failure["applied_version_id"] is None
    assert any(blocker["code"] == "CAPABILITY_FAST_RUNNER_MISSING"
               for blocker in failure["blockers"])

    # 失败成员本身与「同批后续 + 后续批次」都没有被下发
    assert desired_ids(app, ids[3:]) == {rid: None for rid in ids[3:]}
    assert dispatched_runtime_ids(app) == set()
    assert stopped["batches"][-1]["status"] == "stopped"
    assert stopped["batches"][-1]["stop_reason"] == f"MEMBER_NOT_READY:{ids[3]}"

    # 扩大阶段停止不可重试（已下发的批次撤回不了）→ 需新建灰度
    assert advance(client, admin_headers, canary["id"])["status"] == "stopped"


# ---------------------------------------------------------------------------
# 4) 参数与存量兼容
# ---------------------------------------------------------------------------
def test_batch_size_validation_and_legacy_rows(client, admin_headers):
    app = client.app
    ids = build_fleet(app, 2)
    group_id = make_group(client, admin_headers, "cfg008-legacy", ids)
    version_id = publish_version(app, name="cfg008-legacy-v1")
    clear_desired(app, ids)

    invalid = client.post(
        f"/api/v1/runtime-groups/{group_id}/canary",
        json={"config_version_id": version_id, "pilot_runtime_id": ids[0],
              "batch_size": 0},
        headers={**admin_headers, "Idempotency-Key": "legacy-0"},
    )
    assert invalid.status_code == 400, invalid.text

    canary = create_canary(client, admin_headers, group_id, version_id, ids[0],
                           key="legacy-1")
    # 0007 迁移前的存量行 batches_json 为 '[]'：推进不得崩，且补出试点批
    with app.state.session_factory() as db:
        begin_immediate(db)
        db.get(CanaryRelease, canary["id"]).batches_json = "[]"
        db.commit()

    set_applied(app, ids[0], version_id)
    resumed = advance(client, admin_headers, canary["id"])
    assert resumed["status"] in {"expanding", "succeeded"}
    assert resumed["batches"][0]["phase"] == "pilot"
    assert resumed["batches"][0]["status"] == "applied"
