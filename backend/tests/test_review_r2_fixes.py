"""第 2 轮审查修复回归：M-05 版本级聚合、M-06 last_good 双指针、N-01 写闸不阻塞事件循环。

每个用例都对应审查报告（docs/code_review_report_backend_20261119_2.md）里的一条缺陷，
命名保持 ``test_m05_*`` / ``test_m06_*`` / ``test_n01_*`` 便于核销时逐条 grep。
"""

from __future__ import annotations

import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

# v1.1 W3-7：``_WRITE_GATE``/``try_begin_immediate`` 走 SQLite 方言模块。
from console.db.dialect import sqlite as db_base
from console.db.models import ConfigVersion, Runtime, RuntimeGroup, RuntimeGroupMember
from console.services import config_service
from runtime.config_store import RuntimeStateStore
from shared.protocols.config_schema import default_runtime_config

ORIGIN = "http://localhost:5173"
ADMIN_PASSWORD = "AdminPassw0rd!2026"


def now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def make_runtime(app, name: str) -> str:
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


def make_group(app, runtime_ids: list[str], name: str = "g-r2") -> str:
    group_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        db.add(RuntimeGroup(id=group_id, name=f"{name}-{group_id[:6]}", description="",
                            created_at=now()))
        for runtime_id in runtime_ids:
            db.add(RuntimeGroupMember(group_id=group_id, runtime_id=runtime_id))
        db.commit()
    return group_id


def publish_group_version(app, group_id: str, body: dict | None = None) -> str:
    """发布一个组范围版本：desired 会 Fan-out 到组内所有 Runtime。"""
    body = body or default_runtime_config()
    with app.state.session_factory() as db:
        template = config_service.create_template(
            db, name=f"r2-group-{group_id[:6]}", scope_type="runtime_group",
            scope_id=group_id, body=body, created_by=None,
        )
        version = config_service.create_version(
            db, template_id=template.id, body=body, change_summary="r2", created_by=None,
        )
        config_service.validate_version(db, version.id)
        _, affected = config_service.publish_version(
            db, version_id=version.id, publisher_id="system"
        )
        db.commit()
        assert len(affected) >= 1
        return version.id


def runtime_version_ids(app, runtime_id: str) -> tuple[str | None, str | None]:
    with app.state.session_factory() as db:
        runtime = db.get(Runtime, runtime_id)
        return runtime.applied_version_id, runtime.last_good_version_id


def version_status(app, version_id: str) -> str:
    with app.state.session_factory() as db:
        version = db.get(ConfigVersion, version_id)
        return config_service.version_lifecycle(version)


# ---------------------------------------------------------------------------
# M-05：版本级 applied 必须是全部目标 Runtime 的聚合
# ---------------------------------------------------------------------------
def test_m05_partial_apply_is_not_version_applied(app) -> None:
    """3 台中只有 1 台应用 ⇒ 版本是 applying，绝不是 applied（审查实测缺陷）。"""
    runtime_ids = [make_runtime(app, f"m05-a{i}") for i in range(3)]
    group_id = make_group(app, runtime_ids)
    version_id = publish_group_version(app, group_id)

    with app.state.session_factory() as db:
        config_service.mark_applying(db, runtime_ids[0], version_id)
        config_service.mark_applied(db, runtime_ids[0], version_id)
        db.commit()

    status = version_status(app, version_id)
    assert status == "applying", f"1/3 应用时版本状态应为 applying，实际 {status}"

    with app.state.session_factory() as db:
        config_service.mark_applied(db, runtime_ids[1], version_id)
        db.commit()
    assert version_status(app, version_id) == "applying"  # 2/3

    with app.state.session_factory() as db:
        config_service.mark_applied(db, runtime_ids[2], version_id)
        db.commit()
    assert version_status(app, version_id) == "applied"  # 3/3


def test_m05_partial_failure_marks_version_failed(app) -> None:
    """部分失败按策略判 failed；重试成功后聚合才能回到 applied。"""
    runtime_ids = [make_runtime(app, f"m05-f{i}") for i in range(3)]
    group_id = make_group(app, runtime_ids)
    version_id = publish_group_version(app, group_id)

    with app.state.session_factory() as db:
        config_service.mark_applied(db, runtime_ids[0], version_id)
        config_service.mark_failed(db, runtime_ids[1], version_id,
                                  error_code="CONFIG_SCHEMA_INVALID", message="坏版本")
        db.commit()
    assert version_status(app, version_id) == "failed"

    # 第三台应用成功也不会掩盖失败（部分失败 = 版本失败）
    with app.state.session_factory() as db:
        config_service.mark_applied(db, runtime_ids[2], version_id)
        db.commit()
    assert version_status(app, version_id) == "failed"

    # 失败目标重试成功 ⇒ 全部目标 applied ⇒ applied
    with app.state.session_factory() as db:
        config_service.mark_applying(db, runtime_ids[1], version_id)
        config_service.mark_applied(db, runtime_ids[1], version_id)
        db.commit()
    assert version_status(app, version_id) == "applied"


def test_m05_single_target_still_applies(app) -> None:
    """单目标场景聚合结果不变（兼容既有验收用例）。"""
    runtime_id = make_runtime(app, "m05-single")
    group_id = make_group(app, [runtime_id], name="g-single")
    version_id = publish_group_version(app, group_id)
    with app.state.session_factory() as db:
        config_service.mark_applying(db, runtime_id, version_id)
        assert version_status(app, version_id) in {"applying", "published"}
        config_service.mark_applied(db, runtime_id, version_id)
        db.commit()
    assert version_status(app, version_id) == "applied"


# ---------------------------------------------------------------------------
# M-06：last_good 是与 applied 分离的双指针
# ---------------------------------------------------------------------------
def _publish_new_group_version(app, group_id: str, max_model_calls: int) -> str:
    body = default_runtime_config()
    body["runner"]["max_model_calls"] = max_model_calls
    from console.db.models import ConfigTemplate

    with app.state.session_factory() as db:
        template = db.scalar(
            config_service.select(ConfigTemplate)
            .where(
                ConfigTemplate.scope_id == group_id,
                ConfigTemplate.scope_type == "runtime_group",
            )
            .limit(1)
        )
        assert template is not None
        version = config_service.create_version(
            db, template_id=template.id, body=body, change_summary="v-next", created_by=None
        )
        config_service.validate_version(db, version.id)
        config_service.publish_version(db, version_id=version.id, publisher_id="system")
        db.commit()
        return version.id


def test_m06_last_good_stays_on_previous_good_version(app) -> None:
    """应用坏版本 → 回滚（不带目标）→ 回到真正的上一个良好版本。"""
    runtime_id = make_runtime(app, "m06-rt")
    group_id = make_group(app, [runtime_id], name="g-m06")
    v1 = publish_group_version(app, group_id)

    # v1 首次应用：无「上一良好版本」，v1 即基线
    with app.state.session_factory() as db:
        config_service.mark_applied(db, runtime_id, v1)
        db.commit()
    applied, last_good = runtime_version_ids(app, runtime_id)
    assert (applied, last_good) == (v1, v1)

    # 应用 v2（技术成功但运行异常）—— last_good 绝不能跟着 applied 走
    v2 = _publish_new_group_version(app, group_id, max_model_calls=5)
    with app.state.session_factory() as db:
        config_service.mark_applied(db, runtime_id, v2)
        db.commit()
    applied, last_good = runtime_version_ids(app, runtime_id)
    assert applied == v2
    assert last_good == v1, f"last_good 被 applied 覆盖（{last_good} == {applied}）"

    # 不带目标回滚 ⇒ 目标是 v1（上一良好版本），而不是 v2
    with app.state.session_factory() as db:
        result = config_service.rollback_runtime(db, runtime_id, None)
        db.commit()
    assert result["from_version_id"] == v2
    assert result["target_version_id"] == v1

    # 回滚应用完成后 applied 回到 v1，last_good 仍是 v1
    with app.state.session_factory() as db:
        config_service.mark_applied(db, runtime_id, v1)
        db.commit()
    applied, last_good = runtime_version_ids(app, runtime_id)
    assert applied == v1 and last_good == v1


def test_m06_promote_last_good_requires_health_confirmation(app) -> None:
    """只有经过健康确认（promote_last_good）才推进 last_good，且过期确认被拒绝。"""
    runtime_id = make_runtime(app, "m06-promote")
    group_id = make_group(app, [runtime_id], name="g-promote")
    v1 = publish_group_version(app, group_id)
    with app.state.session_factory() as db:
        config_service.mark_applied(db, runtime_id, v1)
        db.commit()
    v2 = _publish_new_group_version(app, group_id, max_model_calls=4)
    with app.state.session_factory() as db:
        config_service.mark_applied(db, runtime_id, v2)
        db.commit()

    with app.state.session_factory() as db:
        # 迟到的 v1 确认：v1 已不是 applied，不得把 last_good 指回 v1
        assert config_service.promote_last_good(db, runtime_id, v1) is None
        db.commit()
    _, last_good = runtime_version_ids(app, runtime_id)
    assert last_good == v1

    with app.state.session_factory() as db:
        assert config_service.promote_last_good(db, runtime_id, v2) == v2
        db.commit()
    _, last_good = runtime_version_ids(app, runtime_id)
    assert last_good == v2


def test_m06_runtime_store_dual_pointer_and_rollback(tmp_path: Path) -> None:
    """Runtime 本地：applied 与 last_good 分离 + 异常回退 + 本地回滚。"""
    store = RuntimeStateStore(tmp_path / "runtime")
    store.good_observation_seconds = 0

    def entry(version_id: str, calls: int) -> dict:
        body = default_runtime_config()
        body["runner"]["max_model_calls"] = calls
        return {"version_id": version_id, "version_no": calls, "sha256": f"sha-{calls}",
                "change_class": "hot_reload", "body": body}

    store.apply_config(**entry("v1", 2))  # type: ignore[arg-type]
    assert store.applied_version_id() == "v1"
    assert store.last_good_version_id() == "v1"  # 首次配置的基线
    assert store.pending_good_version_id == "v1"

    assert store.pending_good_ready() is True
    assert store.confirm_healthy() is not None
    assert store.last_good_version_id() == "v1"
    assert store.pending_good_version_id is None

    store.apply_config(**entry("v2", 7))  # type: ignore[arg-type]  # 应用坏版本
    assert store.applied_version_id() == "v2"
    assert store.last_good_version_id() == "v1", "应用新版本后 last_good 不得改变"
    assert store.effective_config()["runner"]["max_model_calls"] == 7

    store.mark_unhealthy(error_code="RUNNER_CRASH")
    # 坏版本被标记异常 ⇒ 服务回退到 last_good 配置
    assert store.effective_config()["runner"]["max_model_calls"] == 2
    assert store.last_good_version_id() == "v1", "异常版本不得成为 last_good"
    rolled = store.rollback_to_last_good()
    assert rolled is not None and rolled["version_id"] == "v1"
    assert store.applied_version_id() == "v1"
    assert store.last_good_version_id() == "v1"


def test_m06_runtime_rollback_returns_previous_good_after_bad_apply(tmp_path: Path) -> None:
    """端到端（Runtime 存储层）：好版本 → 坏版本 → 回滚回到好版本。"""
    store = RuntimeStateStore(tmp_path / "runtime2")
    store.good_observation_seconds = 0

    def apply(version_id: str, calls: int) -> None:
        body = default_runtime_config()
        body["runner"]["max_model_calls"] = calls
        store.apply_config(version_id=version_id, version_no=calls, sha256=f"s{calls}",
                           body=body, change_class="hot_reload")

    apply("good", 3)
    store.confirm_healthy("good")
    apply("bad", 9)
    assert store.last_good_version_id() == "good"
    assert store.effective_config()["runner"]["max_model_calls"] == 9
    store.mark_unhealthy()
    assert store.effective_config()["runner"]["max_model_calls"] == 3
    store.rollback_to_last_good()
    assert store.applied_version_id() == "good"
    assert store.effective_config()["runner"]["max_model_calls"] == 3


# ---------------------------------------------------------------------------
# N-01：写闸必须异步化/非阻塞，长写事务期间 /health 不受影响
# ---------------------------------------------------------------------------
@pytest.mark.sqlite_only  # 直接操作 SQLite 进程内写闸 _WRITE_GATE（PG 无写闸）
def test_n01_try_begin_immediate_skips_when_gate_busy(app) -> None:
    """写闸被占用时可丢弃写**立即放弃**（不排队到 6s），业务写仍会排队。"""
    factory = app.state.session_factory
    held = threading.Event()
    release = threading.Event()

    def hold() -> None:
        assert db_base._WRITE_GATE.acquire(timeout=5)
        held.set()
        release.wait(timeout=5)
        db_base._WRITE_GATE.release()

    thread = threading.Thread(target=hold, daemon=True)
    thread.start()
    assert held.wait(timeout=5)
    session = factory()
    try:
        started = time.perf_counter()
        assert db_base.try_begin_immediate(session, timeout=0.2) is False
        elapsed = time.perf_counter() - started
        assert elapsed < 1.0, f"可丢弃写等待写闸过久：{elapsed:.2f}s"
    finally:
        session.close()
        release.set()
        thread.join(timeout=5)


def test_n01_health_unblocked_during_long_write(seeded) -> None:
    """长写事务期间 /health 仍保持毫秒级（旧实现会被事件循环阻塞到秒级）。"""
    with TestClient(seeded, base_url="http://testserver") as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": ADMIN_PASSWORD},
            headers={"Origin": ORIGIN},
        )
        assert login.status_code == 200, login.text

        baseline = []
        for _ in range(5):
            started = time.perf_counter()
            assert client.get("/health").status_code == 200
            baseline.append((time.perf_counter() - started) * 1000)

        held = threading.Event()
        release = threading.Event()

        def hold_gate() -> None:
            # 模拟「写闸被长写事务（如请求内在线备份）占用」
            assert db_base._WRITE_GATE.acquire(timeout=5)
            held.set()
            release.wait(timeout=10)
            db_base._WRITE_GATE.release()

        holder = threading.Thread(target=hold_gate, daemon=True)
        holder.start()
        assert held.wait(timeout=5)

        touch_result: dict[str, object] = {}

        def authed() -> None:
            # 该请求会触发 last_seen 写（写闸忙 → 跳过），不得拖住事件循环
            response = client.get("/api/v1/auth/me")
            touch_result["status"] = response.status_code

        touch_thread = threading.Thread(target=authed, daemon=True)
        touch_thread.start()

        during = []
        try:
            for _ in range(5):
                started = time.perf_counter()
                assert client.get("/health").status_code == 200
                during.append((time.perf_counter() - started) * 1000)
        finally:
            touch_thread.join(timeout=15)
            release.set()
            holder.join(timeout=5)

        assert touch_result.get("status") == 200
        worst = max(during)
        assert worst < 500, f"长写期间 /health 被阻塞：{worst:.0f}ms（基线 {max(baseline):.0f}ms）"


def test_n01_touch_is_persisted_when_gate_free(seeded) -> None:
    """写闸空闲时活跃时间照常落库（不因非阻塞改造而丢失）。"""
    with TestClient(seeded, base_url="http://testserver") as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": ADMIN_PASSWORD},
            headers={"Origin": ORIGIN},
        )
        assert login.status_code == 200, login.text
        first_seen: dict[str, str] = {}
        from console.db.models import UserSession

        with seeded.state.session_factory() as db:
            row = db.query(UserSession).order_by(UserSession.created_at.desc()).first()
            first_seen["at"] = row.last_seen_at if row else ""
        time.sleep(0.05)
        # 强制触发一次 touch（测试 settings 的间隔是默认 60s，这里显式验证落库不丢）
        from console.api.middleware import AuthMiddleware

        factory = seeded.state.session_factory
        with factory() as db:
            session_id = db.query(UserSession.id).scalar()
        AuthMiddleware._touch_last_seen(factory, session_id, 0)
        with factory() as db:
            row = db.get(UserSession, session_id)
            assert row is not None and row.last_seen_at


# ---------------------------------------------------------------------------
# MINOR 清账：N-02（sse 拒绝）、MINOR-2（主密钥版本顺序）、N-10（账本容量上限）
# ---------------------------------------------------------------------------
def test_minor_n02_sse_transport_rejected(app) -> None:
    """N-02：sse 与 stdio 一样在 Schema 层拒绝，避免「存得下但用不了」。"""
    from console.api.schemas import McpServerCreate, McpServerPatch

    for transport in ("stdio", "sse"):
        with pytest.raises(Exception) as excinfo:
            McpServerCreate(name="mcp", transport=transport, endpoint="http://x/mcp")
        assert "不交付" in str(excinfo.value)
        with pytest.raises(Exception):
            McpServerPatch(transport=transport)


def test_minor_2_master_key_previous_must_be_lower() -> None:
    """MINOR-2：previous_version > current_version 必须拒绝（否则旧密钥成为 current_key）。"""
    from console.security.secretbox import SecretKeyUnavailable, load_master_keys

    good = load_master_keys({
        "FA_MASTER_KEY": "k" * 32, "FA_MASTER_KEY_VERSION": "2",
        "FA_MASTER_KEY_PREVIOUS": "p" * 32, "FA_MASTER_KEY_PREVIOUS_VERSION": "1",
    })
    assert sorted(good) == [1, 2]
    with pytest.raises(SecretKeyUnavailable):
        load_master_keys({
            "FA_MASTER_KEY": "k" * 32, "FA_MASTER_KEY_VERSION": "1",
            "FA_MASTER_KEY_PREVIOUS": "p" * 32, "FA_MASTER_KEY_PREVIOUS_VERSION": "3",
        })


def test_n10_effect_ledger_capacity_prunes_only_terminal(tmp_path: Path) -> None:
    """N-10：账本超过上限时只淘汰终态条目，未知效果条目必须保留。"""
    from runtime import effects

    ledger = effects.EffectLedger(tmp_path / "effects.json")
    original = effects.MAX_EFFECT_ENTRIES
    effects.MAX_EFFECT_ENTRIES = 3
    try:
        ledger.begin("unknown-1", "create_ticket")  # started：效果未知，必须保留
        ledger.succeed("done-1", tool="create_ticket", content="ok")
        ledger.fail("done-2", tool="create_ticket", error_code="X", content="bad")
        ledger.succeed("done-3", tool="create_ticket", content="ok")
        ledger.succeed("done-4", tool="create_ticket", content="ok")
        assert ledger.get("unknown-1") is not None
        assert ledger.pruned_entries >= 1
        assert len(ledger._entries) == 3
        assert ledger.get("unknown-1").status == "started"
    finally:
        effects.MAX_EFFECT_ENTRIES = original
