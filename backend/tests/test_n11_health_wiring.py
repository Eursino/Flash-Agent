"""N-11 回归：把健康信号真正接入 last_good 决策链路。

对应第 3 轮审查报告（``docs/code_review_report_backend_20261119_3.md``）的 N-11：
``mark_unhealthy()`` / ``pending_good_ready()`` 在旧实现里没有生产调用方，导致
「应用成功但运行异常」的版本在观察窗口到期后仍会被推进为 last_good。

本文件的用例逐条覆盖新接线：

- ``test_n11_*_failure*``：运行期连续失败 ⇒ ``mark_unhealthy`` ⇒ 回退 last_good；
- ``test_n11_window_*``：窗口推进由 ``pending_good_ready()`` 判定，异常版本不推进；
- ``test_n11_resume_*``：窗口内重启/重连后复核 ``pending_good_*``；
- ``test_n11_components_*`` / ``test_n11_heartbeat_*``：心跳组件异常参与 Console 决策；
- ``test_n11_execute_*``：真实 ``POST /v1/execute`` 失败链路端到端接到存储层。
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from console.db.models import ConfigTemplate, Runtime, RuntimeGroup, RuntimeGroupMember
from console.services import config_service, runtime_service
from runtime.config_store import RuntimeStateStore
from runtime.control_client import RuntimeClientConfig, RuntimeControlClient
from shared.protocols.config_schema import default_runtime_config


# ---------------------------------------------------------------------------
# 通用夹具
# ---------------------------------------------------------------------------
def store_entry(version_id: str, calls: int, base_url: str = "http://mock-llm:8090/v1") -> dict:
    body = default_runtime_config()
    body["runner"]["max_model_calls"] = calls
    body["provider"]["base_url"] = base_url
    return {
        "version_id": version_id,
        "version_no": calls,
        "sha256": f"sha-{version_id}",
        "body": body,
        "change_class": "hot_reload",
    }


def make_store(tmp_path: Path, *, window: float = 0.0, threshold: int = 3) -> RuntimeStateStore:
    store = RuntimeStateStore(tmp_path / "runtime")
    store.good_observation_seconds = window
    store.health_failure_threshold = threshold
    return store


def make_client(store: RuntimeStateStore, tmp_path: Path, *, window: float) -> RuntimeControlClient:
    config = RuntimeClientConfig(
        state_dir=str(tmp_path / "runtime"),
        health_observation_seconds=window,
        heartbeat_interval_seconds=0.2,
    )
    return RuntimeControlClient(config, store=store)


def break_version(store: RuntimeStateStore, *, times: int = 3) -> str | None:
    code = None
    for _ in range(times):
        code = store.note_execution_result(success=False) or code
    return code


# ---------------------------------------------------------------------------
# 1) 存储层：连续失败接入 mark_unhealthy
# ---------------------------------------------------------------------------
def test_n11_consecutive_failures_mark_unhealthy_and_fall_back(tmp_path: Path) -> None:
    store = make_store(tmp_path, threshold=3)
    store.apply_config(**store_entry("v1", 2))  # type: ignore[arg-type]
    store.confirm_healthy()

    store.apply_config(**store_entry("v2", 7))  # type: ignore[arg-type]
    assert store.effective_config()["runner"]["max_model_calls"] == 7

    # 未达阈值：不标记，仍用新版本服务
    assert store.note_execution_result(success=False) is None
    assert store.note_execution_result(success=False) is None
    assert store.unhealthy_version_id is None
    assert store.effective_config()["runner"]["max_model_calls"] == 7

    # 达阈值：标记异常并立即回退 last_good，且不再有可推进的 pending
    assert store.note_execution_result(success=False) == "RUNNER_EXECUTION_FAILURES"
    assert store.unhealthy_version_id == "v2"
    assert store.pending_good_version_id is None
    assert store.effective_config()["runner"]["max_model_calls"] == 2
    assert store.last_good_version_id() == "v1"

    # 重复失败不会重复标记（幂等，返回 None）
    assert store.note_execution_result(success=False) is None


def test_n11_success_resets_streak_and_apply_resets_counter(tmp_path: Path) -> None:
    store = make_store(tmp_path, threshold=3)
    store.apply_config(**store_entry("v1", 2))  # type: ignore[arg-type]
    store.confirm_healthy()

    store.note_execution_result(success=False)
    store.note_execution_result(success=False)
    assert store.execution_failure_streak == 2

    store.note_execution_result(success=True)
    assert store.execution_failure_streak == 0
    assert break_version(store, times=2) is None  # 2 次失败仍不触发

    # 阈值 0 表示关闭该健康信号
    store.health_failure_threshold = 0
    store.apply_config(**store_entry("v2", 5))  # type: ignore[arg-type]
    assert break_version(store, times=5) is None
    assert store.unhealthy_version_id is None


# ---------------------------------------------------------------------------
# 2) 控制客户端：窗口推进改由 pending_good_ready() 判定
# ---------------------------------------------------------------------------
async def test_n11_window_promotes_healthy_version(tmp_path: Path) -> None:
    store = make_store(tmp_path, window=0.15)
    client = make_client(store, tmp_path, window=0.15)
    store.apply_config(**store_entry("v1", 2))  # type: ignore[arg-type]
    store.confirm_healthy()
    store.apply_config(**store_entry("v2", 3))  # type: ignore[arg-type]
    assert store.last_good_version_id() == "v1"

    await client._confirm_health_after_window("v2")

    assert store.last_good_version_id() == "v2"
    assert store.pending_good_version_id is None


async def test_n11_window_skips_unhealthy_version(tmp_path: Path) -> None:
    store = make_store(tmp_path, window=0.15)
    client = make_client(store, tmp_path, window=0.15)
    store.apply_config(**store_entry("v1", 2))  # type: ignore[arg-type]
    store.confirm_healthy()
    store.apply_config(**store_entry("v2", 5))  # type: ignore[arg-type]

    # 窗口内运行异常（连续失败达阈值）
    assert break_version(store, times=3) == "RUNNER_EXECUTION_FAILURES"
    await client._confirm_health_after_window("v2")

    assert store.last_good_version_id() == "v1", "异常版本不得成为 last_good"
    assert store.applied_version_id() == "v2"
    assert store.effective_config()["runner"]["max_model_calls"] == 2


# ---------------------------------------------------------------------------
# 3) 窗口内重启/重连后复核 pending_good_*
# ---------------------------------------------------------------------------
async def test_n11_resume_after_window_expired_promotes(tmp_path: Path) -> None:
    store = make_store(tmp_path, window=0.1)
    store.apply_config(**store_entry("v1", 2))  # type: ignore[arg-type]
    store.confirm_healthy()
    store.apply_config(**store_entry("v2", 4))  # type: ignore[arg-type]

    await asyncio.sleep(0.15)  # 模拟进程在窗口内重启，内存定时任务丢失
    restarted = make_client(store, tmp_path, window=0.1)
    await restarted._resume_pending_health()

    assert store.last_good_version_id() == "v2"
    assert store.pending_good_version_id is None


async def test_n11_resume_before_deadline_waits_then_promotes(tmp_path: Path) -> None:
    store = make_store(tmp_path, window=0.3)
    store.apply_config(**store_entry("v1", 2))  # type: ignore[arg-type]
    store.confirm_healthy()
    store.apply_config(**store_entry("v2", 4))  # type: ignore[arg-type]

    restarted = make_client(store, tmp_path, window=0.3)
    await restarted._resume_pending_health()
    assert store.last_good_version_id() == "v1", "窗口未到期前不得推进"

    await asyncio.sleep(0.6)
    assert store.last_good_version_id() == "v2"


async def test_n11_resume_does_not_promote_unhealthy_pending(tmp_path: Path) -> None:
    store = make_store(tmp_path, window=0.1)
    store.apply_config(**store_entry("v1", 2))  # type: ignore[arg-type]
    store.confirm_healthy()
    store.apply_config(**store_entry("v2", 4))  # type: ignore[arg-type]
    break_version(store, times=3)

    restarted = make_client(store, tmp_path, window=0.1)
    await restarted._resume_pending_health()

    assert store.last_good_version_id() == "v1"


# ---------------------------------------------------------------------------
# 4) 心跳组件信号
# ---------------------------------------------------------------------------
def test_n11_components_report_runner_unhealthy(tmp_path: Path) -> None:
    store = make_store(tmp_path, threshold=2)
    client = make_client(store, tmp_path, window=0.0)
    store.apply_config(**store_entry("v1", 2))  # type: ignore[arg-type]
    assert client._components()["runner"] == "ok"

    break_version(store, times=2)
    components = client._components()
    assert components["runner"] == "unhealthy"
    assert components["provider"] == "ok"


# ---------------------------------------------------------------------------
# 5) Console：组件异常不参与 last_good 推进
# ---------------------------------------------------------------------------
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


def make_group(app, runtime_id: str) -> str:
    group_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        db.add(RuntimeGroup(id=group_id, name=f"n11-{group_id[:6]}", description="",
                            created_at=now()))
        db.add(RuntimeGroupMember(group_id=group_id, runtime_id=runtime_id))
        db.commit()
    return group_id


def publish_version(app, group_id: str, max_model_calls: int, *, first: bool = False) -> str:
    body = default_runtime_config()
    body["runner"]["max_model_calls"] = max_model_calls
    with app.state.session_factory() as db:
        if first:
            template = config_service.create_template(
                db, name=f"n11-{group_id[:6]}", scope_type="runtime_group",
                scope_id=group_id, body=body, created_by=None,
            )
        else:
            template = db.query(ConfigTemplate).filter(
                ConfigTemplate.scope_id == group_id
            ).first()
        version = config_service.create_version(
            db, template_id=template.id, body=body, change_summary="n11", created_by=None,
        )
        config_service.validate_version(db, version.id)
        config_service.publish_version(db, version_id=version.id, publisher_id="system")
        db.commit()
        return version.id


def runtime_state(app, runtime_id: str) -> tuple[str | None, str | None, str]:
    with app.state.session_factory() as db:
        runtime = db.get(Runtime, runtime_id)
        return runtime.applied_version_id, runtime.last_good_version_id, runtime.status


def test_n11_heartbeat_component_error_blocks_last_good_promotion(app) -> None:
    runtime_id = make_runtime(app, "n11-hb")
    group_id = make_group(app, runtime_id)
    v1 = publish_version(app, group_id, 2, first=True)
    with app.state.session_factory() as db:
        config_service.mark_applied(db, runtime_id, v1)
        db.commit()
    assert runtime_state(app, runtime_id) == (v1, v1, "online")

    v2 = publish_version(app, group_id, 1)
    heartbeat = {
        "status": "online",
        "applied_version_id": v2,
        "last_good_version_id": v2,
        "components": {"provider": "ok", "runner": "unhealthy"},
    }
    with app.state.session_factory() as db:
        runtime_service.record_heartbeat(
            db, device_type="runtime", device_id=runtime_id, payload=heartbeat
        )
        db.commit()

    applied, last_good, status = runtime_state(app, runtime_id)
    assert last_good == v1, "组件异常时不得把 v2 推进为 last_good"
    assert applied == v2
    assert status == "degraded"

    # 组件恢复正常后，同一条心跳可以正常推进（守卫只在异常时生效）
    healthy_heartbeat = dict(heartbeat, components={"provider": "ok", "runner": "ok"})
    with app.state.session_factory() as db:
        runtime_service.record_heartbeat(
            db, device_type="runtime", device_id=runtime_id, payload=healthy_heartbeat
        )
        db.commit()
    applied, last_good, status = runtime_state(app, runtime_id)
    assert (applied, last_good, status) == (v2, v2, "online")


# ---------------------------------------------------------------------------
# 6) 端到端：真实 /v1/execute 失败链路接到存储层
# ---------------------------------------------------------------------------
def test_n11_execute_failures_mark_version_unhealthy(monkeypatch, tmp_path: Path) -> None:
    """provider 不可达 ⇒ 连续 3 次执行失败 ⇒ 当前版本标记异常并回退上一良好版本。"""
    from runtime.service import create_app

    monkeypatch.setenv("FA_RUNTIME_INTERNAL_TOKEN", "n11-token")
    monkeypatch.setenv("FA_CONFIG_HEALTH_FAILURE_THRESHOLD", "3")
    monkeypatch.delenv("FA_MOCK_MCP_URL", raising=False)
    monkeypatch.delenv("FA_PROVIDER_BASE_URL", raising=False)

    store = make_store(tmp_path, window=0.0, threshold=3)
    store.apply_config(**store_entry("v1", 2, "http://127.0.0.1:1/v1"))  # type: ignore[arg-type]
    store.confirm_healthy()
    store.apply_config(**store_entry("v2", 5, "http://127.0.0.1:1/v1"))  # type: ignore[arg-type]

    app = create_app(store=store, client=None, state_dir=str(tmp_path / "runtime"))
    payload = {
        "messages": [{"role": "user", "content": "ping"}],
        "mode": "direct",
        "timeout_seconds": 1,
    }
    with TestClient(app, raise_server_exceptions=False) as client:
        for _ in range(2):
            response = client.post(
                "/v1/execute", json=payload, headers={"X-Runtime-Token": "n11-token"}
            )
            assert response.status_code == 200, response.text
            assert response.json()["succeeded"] is False
        assert store.unhealthy_version_id is None, "2 次失败未达阈值不应标记"
        assert store.execution_failure_streak == 2

        response = client.post(
            "/v1/execute", json=payload, headers={"X-Runtime-Token": "n11-token"}
        )
        assert response.status_code == 200, response.text
        assert response.json()["succeeded"] is False

    assert store.unhealthy_version_id == "v2"
    assert store.pending_good_version_id is None
    assert store.effective_config()["runner"]["max_model_calls"] == 2
    assert store.config_summary()["execution_failure_streak"] == 3
