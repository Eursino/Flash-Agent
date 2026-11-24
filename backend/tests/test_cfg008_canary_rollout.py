"""CFG-008 效果级回归：批量灰度发布（试点 → 分组分批 → 全量；失败停止 + 差异展示）。

对照 ``docs/requirements_coverage_audit.md``：

* **CFG-008（P1，G-18）**：原状是「``canary`` 路由存在，未做真机灰度效果（只有 1 台可发）」。
  本文件断言的是**副作用**而不是状态字符串：

  - **走真实产品链路**：``POST /config-templates`` → ``/config-versions`` → ``/validate``
    → ``/publish`` → ``POST /runtime-groups/{id}/canary`` → ``/canary/{id}/advance``；
    Runtime 侧回执走**真实处理函数** ``handlers._handle_config_applied``（与 WSS 同路径）。
  - 下发面用真实计划器 ``ControlPlane._collect_config_pushes`` 取「此刻会发给谁」的集合
    （不 mock 被测函数）。
  - 试点期：**只有试点一台**在 desired 扇出与下发面里（B-1）；其余成员 desired 退回
    它们当前已应用的版本，**不再**依赖测试专用的 ``clear_desired()`` 复位（M5）。
  - 成功路径：每批只下发 ``batch_size`` 台，逐批扩大，最后 100% 全量。
  - 扩大阶段：每批都复核健康（试点中途退化即停，M1）；上一批没应用完不放下一批（M3）；
    应用超时判失败并可取消（M4）；被注销成员不得静默吸收（M2）。
  - 失败 Runtime 的差异（desired/applied/error/config_diff）在 API 上可见。

本文件的 ``app`` 覆盖 conftest 的同名 fixture：关闭后台调度循环（``control_enabled=False``），
让 Runtime 保持用例设置的状态（否则 ``_sweep_offline`` 会在毫秒级把「无 WebSocket 连接」
的 Runtime 全打成 offline，下发计划器永远取不到命令，断言就变成假绿）。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from console.control import handlers
from console.control.plane import ControlPlane
from console.db.base import begin_immediate
from console.db.models import AuditEvent, CanaryRelease, ConfigVersion, Runtime
from shared.protocols.config_schema import default_runtime_config
from shared.protocols.envelope import Envelope, EnvelopeType
from tests.test_groups_canary import make_runtime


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
# helpers —— 真实产品链路
# ---------------------------------------------------------------------------
def make_group(client, headers, name: str, runtime_ids: list[str]) -> str:
    group = client.post("/api/v1/runtime-groups", json={"name": name},
                        headers=headers).json()["data"]
    added = client.post(f"/api/v1/runtime-groups/{group['id']}/members",
                        json={"runtime_ids": runtime_ids}, headers=headers)
    assert added.status_code == 200, added.text
    return group["id"]


def make_template(client, headers, name: str, *, max_model_calls: int) -> tuple[str, dict]:
    body = default_runtime_config()
    body["runner"]["max_model_calls"] = max_model_calls
    response = client.post("/api/v1/config-templates", json={
        "name": name, "scope_type": "global", "scope_id": "", "body": body,
    }, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["data"]["id"], body


def publish(client, headers, template_id: str, body: dict, *, summary: str) -> tuple[str, list[str]]:
    """真实发布链路：建版本 → 校验 → 发布，返回 ``(version_id, affected_runtime_ids)``。"""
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
    return version_id, published.json()["data"]["affected_runtime_ids"]


def report_applied(app, runtime_id: str, version_id: str) -> None:
    """Runtime 上报 CONFIG_APPLIED —— 与 WebSocket 处理函数同一路径（不经测试专用写库）。"""
    from console.services import config_service

    with app.state.session_factory() as db:
        effective = config_service.effective_config(db, runtime_id)
        sha = config_service.body_sha256(effective)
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


def create_canary(client, headers, group_id: str, version_id: str, pilot: str,
                  *, batch_size: int = 1, key: str = "canary-key"):
    return client.post(
        f"/api/v1/runtime-groups/{group_id}/canary",
        json={"config_version_id": version_id, "pilot_runtime_id": pilot,
              "batch_size": batch_size},
        headers={**headers, "Idempotency-Key": key},
    )


def advance(client, headers, canary_id: str, *, key: str | None = None) -> dict:
    extra = {"Idempotency-Key": key} if key else {}
    response = client.post(f"/api/v1/canary/{canary_id}/advance",
                           headers={**headers, **extra})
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


def age_last_batch(app, canary_id: str, seconds: int) -> None:
    """把最后一个批次的下发时间「拨回过去」，用于真实触发应用观察窗口超时（M4）。"""
    with app.state.session_factory() as db:
        begin_immediate(db)
        canary = db.get(CanaryRelease, canary_id)
        batches = json.loads(canary.batches_json or "[]")
        stamp = (datetime.now(timezone.utc) - timedelta(seconds=seconds))
        batches[-1]["started_at"] = stamp.isoformat().replace("+00:00", "Z")
        canary.batches_json = json.dumps(batches, ensure_ascii=False)
        db.add(canary)
        db.commit()


def canary_audits(app, canary_id: str, action: str = "config.canary.batch") -> list[dict]:
    """灰度审计行（含 ``outcome`` 列，不只看 detail）。"""
    with app.state.session_factory() as db:
        rows = (
            db.query(AuditEvent)
            .filter(AuditEvent.action == action, AuditEvent.target_id == canary_id)
            .order_by(AuditEvent.created_at)
            .all()
        )
        return [{**json.loads(row.detail_json), "outcome": row.outcome} for row in rows]


def build_fleet(app, count: int) -> list[str]:
    return [make_runtime(app, f"expand-{index}") for index in range(count)]


def prepare_fleet(client, headers, app, *, count: int, name: str,
                  old_calls: int = 2, new_calls: int = 9):
    """真实上线前状态：先发布 v1 并让全机队应用，再发布 v2（灰度目标版本）。

    返回 ``(ids, group_id, v1, v2)``。**不使用**任何测试专用的 desired 复位：
    v2 发布后 desired 已扇出到全机队，这正是灰度必须收敛的真实起点（B-1）。
    """
    ids = build_fleet(app, count)
    group_id = make_group(client, headers, f"{name}-group", ids)
    template_id, body = make_template(client, headers, f"{name}-tpl", max_model_calls=old_calls)
    v1, _affected = publish(client, headers, template_id, body, summary=f"{name}-v1")
    for runtime_id in ids:
        report_applied(app, runtime_id, v1)
    new_body = dict(body)
    new_body["runner"] = {**body["runner"], "max_model_calls": new_calls}
    v2, affected = publish(client, headers, template_id, new_body, summary=f"{name}-v2")
    # 发布本身仍扇出（非灰度发布行为不变）；灰度负责把爆炸半径收回来
    assert set(affected) >= set(ids)
    return ids, group_id, v1, v2


# ---------------------------------------------------------------------------
# 1) B-1：真实链路里「先 1 台」成立 —— 试点期全机队下发面 = 1
# ---------------------------------------------------------------------------
def test_publish_then_canary_confines_blast_radius_to_pilot(client, admin_headers):
    app = client.app
    ids, group_id, v1, v2 = prepare_fleet(
        client, admin_headers, app, count=4, name="cfg008-b1",
    )
    # 发布后（灰度前）desired 已扇出到 4 台 —— 这是 M2 非灰度发布的既有语义
    assert desired_ids(app, ids) == {rid: v2 for rid in ids}

    created = create_canary(client, admin_headers, group_id, v2, ids[0], key="b1-create")
    assert created.status_code == 201, created.text
    canary = created.json()["data"]
    assert canary["status"] == "pending"

    # 试点拿到目标版本；其余成员**退回各自当前已应用的版本**（不再是目标版本）
    assert desired_ids(app, [ids[0]]) == {ids[0]: v2}
    assert desired_ids(app, ids[1:]) == {rid: v1 for rid in ids[1:]}
    # 副作用断言：此刻真实下发面只有试点 1 台（原实现是 4 台）
    assert dispatched_runtime_ids(app) == {ids[0]}

    # 再推进一次（试点未应用）→ 停止，后续 0 下发，其余成员 desired 不变
    stopped = advance(client, admin_headers, canary["id"])
    assert stopped["status"] == "stopped"
    assert stopped["stop_reason"] == "PILOT_NOT_APPLIED"
    assert desired_ids(app, ids[1:]) == {rid: v1 for rid in ids[1:]}
    assert dispatched_runtime_ids(app).isdisjoint(ids[1:])
    assert stopped["progress"]["applied_count"] == 0
    assert stopped["progress"]["complete"] is False


def test_publish_during_canary_cannot_widen_dispatch_surface(client, admin_headers):
    """活跃灰度的门控：中途把 desired 扇到未确认成员（例如再次 config:apply），仍不下发。"""
    app = client.app
    ids, group_id, v1, v2 = prepare_fleet(
        client, admin_headers, app, count=3, name="cfg008-gate",
    )
    canary = create_canary(client, admin_headers, group_id, v2, ids[0],
                           key="gate-create").json()["data"]

    # 运维误操作：对未确认成员单独 config:apply 目标版本
    applied_move = client.post(
        f"/api/v1/runtimes/{ids[2]}/config:apply",
        json={"config_version_id": v2},
        headers={**admin_headers, "Idempotency-Key": "gate-apply-2"},
    )
    assert applied_move.status_code == 202, applied_move.text
    assert desired_ids(app, [ids[2]]) == {ids[2]: v2}   # desired 被写成了目标版本
    # 但灰度未确认的成员不许下发：下发面仍然只有试点
    assert dispatched_runtime_ids(app) == {ids[0]}
    assert canary["id"]


def test_publish_new_version_during_canary_is_rejected(client, admin_headers):
    """MAJOR-N1（R2 复审）：活跃灰度期间发布**另一个版本**不得绕开批次门控。

    语义择一落地 = **拒绝**（409 ``CANARY_ACTIVE_FOR_GROUP``）：灰度活跃期向灰度成员
    发布另一个版本 → 409，版本保持 ``validated``、成员 desired 一个都不动（不做静默
    部分发布）。另加控制面兜底：门控按**成员**而不是按版本匹配，所以即便走 ``config:apply``
    把未确认成员的 desired 改指向另一个已发布版本，下发面仍只有试点；灰度取消后
    发布与下发全部恢复（门禁只作用于活跃期，非灰度语义不回归）。
    """
    app = client.app
    ids = build_fleet(app, 4)
    group_id = make_group(client, admin_headers, "cfg008-n1-group", ids)
    template_id, body = make_template(client, admin_headers, "cfg008-n1-tpl",
                                      max_model_calls=2)
    v1, _ = publish(client, admin_headers, template_id, body, summary="n1-v1")
    for runtime_id in ids:
        report_applied(app, runtime_id, v1)

    def body_with(calls: int) -> dict:
        return {**body, "runner": {**body["runner"], "max_model_calls": calls}}

    v2, _ = publish(client, admin_headers, template_id, body_with(9), summary="n1-v2")
    # 另一个**已发布**版本：用于验证「desired 被改指向别的版本也绕不过门控」的兜底。
    other, _ = publish(client, admin_headers, template_id, body_with(5), summary="n1-other")

    canary = create_canary(client, admin_headers, group_id, v2, ids[0],
                           key="n1-create").json()["data"]
    assert desired_ids(app, [ids[0]]) == {ids[0]: v2}
    assert desired_ids(app, ids[1:]) == {rid: v1 for rid in ids[1:]}
    assert dispatched_runtime_ids(app) == {ids[0]}
    before = desired_ids(app, ids)

    # 1) 灰度活跃期发布**新版本** → 409，且无任何写副作用
    created = client.post("/api/v1/config-versions", json={
        "template_id": template_id, "body": body_with(7), "change_summary": "n1-v4",
    }, headers=admin_headers)
    assert created.status_code == 201, created.text
    v4 = created.json()["data"]["id"]
    assert client.post(f"/api/v1/config-versions/{v4}/validate",
                       headers=admin_headers).json()["data"]["valid"] is True
    rejected = client.post(f"/api/v1/config-versions/{v4}/publish", headers=admin_headers)
    assert rejected.status_code == 409, rejected.text
    error = rejected.json()["error"]
    assert error["code"] == "CANARY_ACTIVE_FOR_GROUP"
    assert error["details"]["canary_id"] == canary["id"]
    assert error["details"]["group_id"] == group_id
    assert error["details"]["canary_config_version_id"] == v2
    assert error["details"]["publish_config_version_id"] == v4
    assert set(error["details"]["runtime_ids"]) == set(ids)
    with app.state.session_factory() as db:
        assert db.get(ConfigVersion, v4).status == "validated"   # 没有被改成 published
    assert desired_ids(app, ids) == before
    assert dispatched_runtime_ids(app).isdisjoint(ids[1:])

    # 同组「批量发布」另一个版本同样是发布，同样 409
    group_publish = client.post(
        f"/api/v1/runtime-groups/{group_id}/publish",
        json={"config_version_id": other},
        headers={**admin_headers, "Idempotency-Key": "n1-group-publish"},
    )
    assert group_publish.status_code == 409, group_publish.text
    assert group_publish.json()["error"]["code"] == "CANARY_ACTIVE_FOR_GROUP"
    assert desired_ids(app, ids) == before

    # 2) 兜底：把未确认成员的 desired 改指向**另一个已发布版本**（config:apply）也不下发
    moved = client.post(
        f"/api/v1/runtimes/{ids[2]}/config:apply",
        json={"config_version_id": other},
        headers={**admin_headers, "Idempotency-Key": "n1-apply-2"},
    )
    assert moved.status_code == 202, moved.text
    assert desired_ids(app, [ids[2]]) == {ids[2]: other}      # desired 确实被改写了
    assert ids[2] not in dispatched_runtime_ids(app)          # 但灰度活跃期不下发

    # 3) 取消灰度后：门禁解除 —— 同一台立刻进下发面，新版本发布恢复 200
    aborted = client.post(f"/api/v1/canary/{canary['id']}/abort", headers=admin_headers)
    assert aborted.status_code == 200, aborted.text
    assert ids[2] in dispatched_runtime_ids(app)              # 对照：只有活跃灰度时被门控挡住
    published = client.post(f"/api/v1/config-versions/{v4}/publish", headers=admin_headers)
    assert published.status_code == 200, published.text
    assert set(published.json()["data"]["affected_runtime_ids"]) >= set(ids)
    assert desired_ids(app, ids) == {rid: v4 for rid in ids}


# ---------------------------------------------------------------------------
# 2) 成功路径：逐批扩大（batch_size=2），最后 100% 全量
# ---------------------------------------------------------------------------
def test_success_path_expands_batch_by_batch_to_full(client, admin_headers):
    app = client.app
    ids, group_id, _v1, v2 = prepare_fleet(
        client, admin_headers, app, count=6, name="cfg008-batches",
    )
    canary = create_canary(client, admin_headers, group_id, v2, ids[0],
                           key="batches-create", batch_size=2).json()["data"]
    assert dispatched_runtime_ids(app) == {ids[0]}

    # 试点应用 + 健康 → 第一批只下发 2 台
    report_applied(app, ids[0], v2)
    step1 = advance(client, admin_headers, canary["id"], key="batches-a1")
    assert step1["status"] == "expanding", step1
    assert step1["batch_size"] == 2
    assert [b["runtime_ids"] for b in step1["batches"]] == [[ids[0]], ids[1:3]]
    assert dispatched_runtime_ids(app) == set(ids[1:3])
    # 未确认成员既不在 desired 目标版本里，也不在下发面里
    assert desired_ids(app, ids[3:]) == {rid: _v1 for rid in ids[3:]}
    assert step1["progress"]["planned_batches"] == 4  # 试点 + 3 批

    # 第一批还没应用：再推进不得跳到第二批（M3 幂等 / 观察窗口不可跳过）
    waiting = advance(client, admin_headers, canary["id"], key="batches-a2")
    assert waiting["status"] == "expanding"
    assert [b["runtime_ids"] for b in waiting["batches"]] == [[ids[0]], ids[1:3]]
    assert desired_ids(app, ids[3:]) == {rid: _v1 for rid in ids[3:]}

    # 第一批应用完成 → 第二批
    for runtime_id in ids[1:3]:
        report_applied(app, runtime_id, v2)
    step2 = advance(client, admin_headers, canary["id"], key="batches-a3")
    assert step2["status"] == "expanding"
    assert step2["batches"][-1]["runtime_ids"] == ids[3:5]
    assert step2["batches"][1]["status"] == "applied"
    assert dispatched_runtime_ids(app) == set(ids[3:5])
    assert desired_ids(app, [ids[5]]) == {ids[5]: _v1}

    # 同一 Idempotency-Key 重放：不重复扩批
    replay = advance(client, admin_headers, canary["id"], key="batches-a3")
    assert [b["runtime_ids"] for b in replay["batches"]] == [
        [ids[0]], ids[1:3], ids[3:5],
    ]

    # 第二批应用完成 → 第三批（最后 1 台）
    for runtime_id in ids[3:5]:
        report_applied(app, runtime_id, v2)
    step3 = advance(client, admin_headers, canary["id"], key="batches-a4")
    assert step3["status"] == "expanding"
    assert step3["batches"][-1]["runtime_ids"] == [ids[5]]
    assert dispatched_runtime_ids(app) == {ids[5]}

    # 全量应用 → succeeded，进度 100%
    report_applied(app, ids[5], v2)
    done = advance(client, admin_headers, canary["id"], key="batches-a5")
    assert done["status"] == "succeeded", done
    assert done["phase"] == "done"
    assert done["applied_count"] == 6
    assert done["progress"]["percent"] == 100.0
    assert done["progress"]["complete"] is True
    assert done["progress"]["failed_count"] == 0
    assert dispatched_runtime_ids(app) == set()

    # 批次流水与审计：试点 1 批 + 扩大 3 批 = 4 条 config.canary.batch（一批一条）
    assert [b["seq"] for b in done["batches"]] == [0, 1, 2, 3]
    assert all(b["status"] == "applied" for b in done["batches"])
    audits = canary_audits(app, canary["id"])
    assert [entry["batch_seq"] for entry in audits] == [0, 1, 2, 3]
    assert [entry["dispatched_runtime_ids"] for entry in audits[1:]] == [
        ids[1:3], ids[3:5], [ids[5]],
    ]
    assert [entry["outcome"] for entry in audits] == ["success"] * 4

    # 每阶段状态/进度可查（GET 与推进返回一致，流水已持久化）
    fetched = client.get(f"/api/v1/canary/{canary['id']}", headers=admin_headers)
    assert fetched.status_code == 200
    assert fetched.json()["data"]["batches"] == done["batches"]
    assert fetched.json()["data"]["progress"] == done["progress"]


# ---------------------------------------------------------------------------
# 3) M1：扩大阶段每批健康检查 —— 试点中途退化即停
# ---------------------------------------------------------------------------
def test_pilot_degraded_midway_stops_next_batch(client, admin_headers):
    app = client.app
    ids, group_id, _v1, v2 = prepare_fleet(
        client, admin_headers, app, count=5, name="cfg008-midway",
    )
    canary = create_canary(client, admin_headers, group_id, v2, ids[0],
                           key="midway-create", batch_size=2).json()["data"]
    report_applied(app, ids[0], v2)
    step1 = advance(client, admin_headers, canary["id"], key="midway-a1")
    assert step1["batches"][-1]["runtime_ids"] == ids[1:3]
    for runtime_id in ids[1:3]:
        report_applied(app, runtime_id, v2)

    # 试点在批 1 之后转 degraded（组件异常 / 应用后回退）→ 后续批次必须一台都不下发
    set_runtime(app, ids[0], status="degraded")
    stopped = advance(client, admin_headers, canary["id"], key="midway-a2")
    assert stopped["status"] == "stopped", stopped
    assert stopped["stop_reason"] == "PILOT_DEGRADED_MIDWAY"
    assert stopped["failure"]["runtime_id"] == ids[0]
    assert stopped["failure"]["status"] == "unhealthy"
    assert {check["check"]: check["ok"] for check in stopped["failure"]["health"]["checks"]}[
        "runtime_health_status"] is False
    # 后续成员 desired 仍在旧版本、下发面为空
    assert desired_ids(app, ids[3:]) == {rid: _v1 for rid in ids[3:]}
    assert dispatched_runtime_ids(app).isdisjoint(ids[3:])
    assert [b["runtime_ids"] for b in stopped["batches"]] == [[ids[0]], ids[1:3]]


# ---------------------------------------------------------------------------
# 4) 扩大阶段成员失败 → 停止，同批后续 + 后续批次 0 下发
# ---------------------------------------------------------------------------
def test_batch_failure_stops_remaining_members(client, admin_headers):
    app = client.app
    ids, group_id, _v1, v2 = prepare_fleet(
        client, admin_headers, app, count=6, name="cfg008-blocked",
    )
    # expand-3 缺 fast_runner 能力（flash 引擎）→ readiness 挡下，且无法靠重试自愈
    set_runtime(app, ids[3], capabilities_json=json.dumps(["mcp"]))
    canary = create_canary(client, admin_headers, group_id, v2, ids[0],
                           key="blocked-create", batch_size=2).json()["data"]

    report_applied(app, ids[0], v2)
    advance(client, admin_headers, canary["id"], key="blocked-a1")  # 第一批 ids[1:3]
    for runtime_id in ids[1:3]:
        report_applied(app, runtime_id, v2)

    stopped = advance(client, admin_headers, canary["id"], key="blocked-a2")
    assert stopped["status"] == "stopped"
    assert stopped["stop_reason"] == f"MEMBER_NOT_READY:{ids[3]}"
    failure = stopped["failure"]
    assert failure["runtime_id"] == ids[3]
    assert failure["status"] == "blocked"
    assert failure["desired_version_id"] == v2
    assert any(blocker["code"] == "CAPABILITY_FAST_RUNNER_MISSING"
               for blocker in failure["blockers"])

    # 失败成员本身与「同批后续 + 后续批次」都没有被下发
    assert desired_ids(app, ids[4:]) == {rid: _v1 for rid in ids[4:]}
    assert dispatched_runtime_ids(app) == set()
    assert stopped["batches"][-1]["status"] == "stopped"
    assert stopped["batches"][-1]["stop_reason"] == f"MEMBER_NOT_READY:{ids[3]}"
    # 扩大阶段停止不可重试（已下发的批次撤回不了）→ 需新建灰度
    assert advance(client, admin_headers, canary["id"])["status"] == "stopped"


# ---------------------------------------------------------------------------
# 5) M2：被注销成员不得静默吸收 —— 不出现 succeeded + 66.7% 的假成功
# ---------------------------------------------------------------------------
def test_revoked_member_is_not_silently_absorbed(client, admin_headers):
    app = client.app
    ids, group_id, _v1, v2 = prepare_fleet(
        client, admin_headers, app, count=3, name="cfg008-revoked",
    )
    canary = create_canary(client, admin_headers, group_id, v2, ids[0],
                           key="revoked-create").json()["data"]
    report_applied(app, ids[0], v2)
    advance(client, admin_headers, canary["id"], key="revoked-a1")  # 批 1 = [ids[1]]
    report_applied(app, ids[1], v2)

    # ids[2] 在轮到自己之前被注销
    set_runtime(app, ids[2], status="revoked")
    stopped = advance(client, admin_headers, canary["id"], key="revoked-a2")

    assert stopped["status"] == "stopped", stopped
    assert stopped["stop_reason"] == f"MEMBER_UNAVAILABLE:{ids[2]}"
    assert stopped["status"] != "succeeded"
    assert stopped["applied_count"] == 2
    assert stopped["progress"]["member_count"] == 3
    assert stopped["progress"]["failed_count"] == 1
    assert stopped["progress"]["complete"] is False
    assert stopped["failure"]["status"] == "unavailable"
    assert stopped["failure"]["error"]["code"] == "RUNTIME_UNAVAILABLE"
    # 本批流水如实 stopped，且 dispatched 为空（没真的发出去）
    assert stopped["batches"][-1]["runtime_ids"] == [ids[2]]
    assert stopped["batches"][-1]["status"] == "stopped"
    assert stopped["batches"][-1]["dispatched_runtime_ids"] == []
    assert dispatched_runtime_ids(app) == set()


# ---------------------------------------------------------------------------
# 6) M4：扩大批次应用超时 → 失败判定（不永驻 expanding）+ 可取消
# ---------------------------------------------------------------------------
def test_apply_timeout_fails_batch_instead_of_expanding_forever(client, admin_headers):
    app = client.app
    ids, group_id, _v1, v2 = prepare_fleet(
        client, admin_headers, app, count=3, name="cfg008-timeout",
    )
    canary = create_canary(client, admin_headers, group_id, v2, ids[0],
                           key="timeout-create", batch_size=2).json()["data"]
    report_applied(app, ids[0], v2)
    step1 = advance(client, admin_headers, canary["id"], key="timeout-a1")
    assert step1["batches"][-1]["runtime_ids"] == ids[1:3]
    # ids[1] 应用了，ids[2] 永远不应用；把本批下发时间拨回 1 小时前触发观察窗口
    report_applied(app, ids[1], v2)
    age_last_batch(app, canary["id"], seconds=3600)

    stopped = advance(client, admin_headers, canary["id"], key="timeout-a2")
    assert stopped["status"] == "stopped", stopped
    assert stopped["stop_reason"] == f"MEMBER_APPLY_TIMEOUT:{ids[2]}"
    assert stopped["failure"]["runtime_id"] == ids[2]
    assert stopped["failure"]["status"] == "apply_timeout"
    assert stopped["failure"]["error"]["code"] == "MEMBER_APPLY_TIMEOUT"
    assert stopped["batches"][-1]["status"] == "stopped"
    # 不会再「连续推进仍然 expanding」
    again = advance(client, admin_headers, canary["id"], key="timeout-a3")
    assert again["status"] == "stopped"


def test_abort_ends_expanding_canary_with_audit(client, admin_headers):
    app = client.app
    ids, group_id, _v1, v2 = prepare_fleet(
        client, admin_headers, app, count=4, name="cfg008-abort",
    )
    canary = create_canary(client, admin_headers, group_id, v2, ids[0],
                           key="abort-create", batch_size=2).json()["data"]
    report_applied(app, ids[0], v2)
    advance(client, admin_headers, canary["id"], key="abort-a1")

    aborted = client.post(f"/api/v1/canary/{canary['id']}/abort", headers=admin_headers)
    assert aborted.status_code == 200, aborted.text
    data = aborted.json()["data"]
    assert data["status"] == "stopped"
    assert data["stop_reason"] == "ABORTED"
    assert data["batches"][-1]["status"] == "stopped"
    assert data["batches"][-1]["stop_reason"] == "ABORTED"
    # 后续成员保持原配置，下发面为空
    assert desired_ids(app, ids[3:]) == {rid: _v1 for rid in ids[3:]}
    audits = canary_audits(app, canary["id"], action="config.canary.abort")
    assert len(audits) == 1
    assert audits[0]["stop_reason"] == "ABORTED"

    # 已终态 → 再取消 409（不让运维误以为取消成功）
    again = client.post(f"/api/v1/canary/{canary['id']}/abort", headers=admin_headers)
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "CANARY_NOT_ACTIVE"


# ---------------------------------------------------------------------------
# 7) M3：创建幂等 / 同组活跃灰度唯一 / advance 幂等
# ---------------------------------------------------------------------------
def test_canary_create_idempotency_and_active_uniqueness(client, admin_headers):
    app = client.app
    ids, group_id, _v1, v2 = prepare_fleet(
        client, admin_headers, app, count=3, name="cfg008-idem",
    )
    # 另一个版本**先**发布：灰度活跃期发布别的版本现在会被 409 CANARY_ACTIVE_FOR_GROUP
    # 拦下（MAJOR-N1，见 test_publish_new_version_during_canary_is_rejected），
    # 本用例只验证「同 key 换版本 → IDEMPOTENCY_KEY_CONFLICT」。
    template_id, body = make_template(client, admin_headers, "cfg008-idem-other",
                                      max_model_calls=7)
    v3, _ = publish(client, admin_headers, template_id, body, summary="idem-v3")

    first = create_canary(client, admin_headers, group_id, v2, ids[0], key="idem-1")
    assert first.status_code == 201, first.text
    canary_id = first.json()["data"]["id"]

    # 同一 Idempotency-Key 重放 → 200 + 同一条灰度，库里只有 1 条
    replay = create_canary(client, admin_headers, group_id, v2, ids[0], key="idem-1")
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"]["id"] == canary_id
    with app.state.session_factory() as db:
        assert db.query(CanaryRelease).count() == 1

    # 同组另一条活跃灰度 → 409（互斥，不再互相覆盖 desired）
    conflict = create_canary(client, admin_headers, group_id, v2, ids[1], key="idem-2")
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["error"]["code"] == "CANARY_ALREADY_ACTIVE"

    # 同 key 但换试点/换版本 → 409 IDEMPOTENCY_KEY_CONFLICT（不静默返回旧灰度）
    mismatch = create_canary(client, admin_headers, group_id, v3, ids[0], key="idem-1")
    assert mismatch.status_code == 409, mismatch.text
    assert mismatch.json()["error"]["code"] == "IDEMPOTENCY_KEY_CONFLICT"


# ---------------------------------------------------------------------------
# 8) 参数与存量兼容
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("batch_size", [0, -1, 101, "abc", 2.7, True])
def test_batch_size_validation(client, admin_headers, batch_size):
    app = client.app
    ids, group_id, _v1, v2 = prepare_fleet(
        client, admin_headers, app, count=2, name=f"cfg008-bs-{batch_size}",
    )
    response = client.post(
        f"/api/v1/runtime-groups/{group_id}/canary",
        json={"config_version_id": v2, "pilot_runtime_id": ids[0],
              "batch_size": batch_size},
        headers={**admin_headers, "Idempotency-Key": f"bs-{batch_size}"},
    )
    assert response.status_code == 400, response.text


def test_legacy_row_without_batches_is_advanced_safely(client, admin_headers):
    app = client.app
    ids, group_id, _v1, v2 = prepare_fleet(
        client, admin_headers, app, count=2, name="cfg008-legacy",
    )
    canary = create_canary(client, admin_headers, group_id, v2, ids[0],
                           key="legacy-1").json()["data"]
    # 0009 迁移前的存量行 batches_json 为 '[]'：推进不得崩，且补出试点批
    with app.state.session_factory() as db:
        begin_immediate(db)
        db.get(CanaryRelease, canary["id"]).batches_json = "[]"
        db.commit()

    report_applied(app, ids[0], v2)
    resumed = advance(client, admin_headers, canary["id"], key="legacy-a1")
    assert resumed["status"] in {"expanding", "succeeded"}
    assert resumed["batches"][0]["phase"] == "pilot"
    assert resumed["batches"][0]["status"] == "applied"
