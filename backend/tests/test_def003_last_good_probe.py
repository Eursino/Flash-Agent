"""DEF-003 回归：last_good 提升前必须**主动探测** Provider 可达性。

缺陷（阶段三测试 R1，P1）：不可达 Provider 的配置（``http://127.0.0.1:9/v1``）在设备
5s 观察窗后即被推进为 ``last_good``，坏配置被固化成回滚基线 —— 之后回滚也会回到坏版本。

修复：``config_service.promote_last_good()`` 在推进前按**目标版本真实 body** 解析出
Provider，主动 ``GET {base_url}/models``；探测失败保持上一 last_good、置
``LAST_GOOD_PROBE_FAILED`` 并返回 None。``FA_LAST_GOOD_PROBE=0`` 可显式关闭（E2E 用）。

本用例用真实本地 HTTP 服务取证：不可达端口 = 拒绝连接；可达端口 = 200。
"""

from __future__ import annotations

import threading
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from console.db.models import ConfigAssignment, Runtime
from console.services import config_service, provider_health
from shared.protocols.config_schema import default_runtime_config


def now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def make_runtime(app, name: str = "rt-def003") -> str:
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


def body_with_provider(base_url: str, model: str = "mock-small") -> dict:
    body = default_runtime_config()
    body["provider"] = {**body["provider"], "base_url": base_url, "model": model}
    return body


def publish_runtime_version(app, runtime_id: str, body: dict, name: str) -> tuple[str, str]:
    with app.state.session_factory() as db:
        template = config_service.create_template(
            db, name=name, scope_type="runtime", scope_id=runtime_id, body=body, created_by=None
        )
        version = config_service.create_version(
            db, template_id=template.id, body=body, change_summary=name, created_by=None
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


def seed_last_good(app, runtime_id: str, version_id: str) -> None:
    with app.state.session_factory() as db:
        runtime = db.get(Runtime, runtime_id)
        runtime.last_good_version_id = version_id
        db.add(runtime)
        assignment = config_service.ensure_assignment(db, runtime_id)
        assignment.last_good_version_id = version_id
        db.add(assignment)
        db.commit()


def last_good_of(app, runtime_id: str) -> tuple[str | None, str | None]:
    with app.state.session_factory() as db:
        runtime = db.get(Runtime, runtime_id)
        assignment = db.query(ConfigAssignment).filter(
            ConfigAssignment.runtime_id == runtime_id
        ).one_or_none()
        return (
            runtime.last_good_version_id,
            assignment.last_error_code if assignment else None,
        )


class _ModelsHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 契约
        body = b'{"object":"list","data":[{"id":"mock-small"}]}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):  # noqa: A002 - 与基类签名一致
        return


@pytest.fixture()
def reachable_provider():
    """真实本地 OpenAI 兼容端点（真实 socket，不是 mock 函数）。"""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ModelsHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/v1"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture()
def live_probe(monkeypatch):
    """启用主动探测（其余用例在 tests/conftest.py 里默认关闭）。"""
    monkeypatch.setenv("FA_LAST_GOOD_PROBE", "1")
    provider_health.clear_cache()
    yield
    provider_health.clear_cache()


def test_unreachable_provider_is_not_promoted(app, live_probe) -> None:
    """发布不可达 v4 → 设备上报 last_good=v4 → 拒绝提升，保持上一 last_good 并告警。"""
    runtime_id = make_runtime(app)
    # 上一良好基线 v1：可达端点（这里只需是版本快照，last_good 已由历史观察确定）
    template_id, v1 = publish_runtime_version(
        app, runtime_id, body_with_provider("http://127.0.0.1:9/v1", "mock-small"), "v1"
    )
    with app.state.session_factory() as db:
        config_service.mark_applied(db, runtime_id, v1)
        db.commit()
    seed_last_good(app, runtime_id, v1)

    # 坏 v4：127.0.0.1:9 无人监听 → 连接被拒绝
    bad = body_with_provider("http://127.0.0.1:9/v1", "no-such-model")
    v4 = publish_next(app, template_id, bad, "v4-unreachable")
    with app.state.session_factory() as db:
        config_service.mark_applied(db, runtime_id, v4)
        db.commit()

    with app.state.session_factory() as db:
        promoted = config_service.promote_last_good(
            db, runtime_id, v4, reported_by_device=True
        )
        db.commit()
    assert promoted is None, "探测失败必须拒绝提升 last_good（DEF-003 复现点）"

    last_good, error_code = last_good_of(app, runtime_id)
    assert last_good == v1, "last_good 必须保持上一良好版本，不能被坏配置覆盖"
    assert error_code == "LAST_GOOD_PROBE_FAILED", "必须留下可观测的告警码"


def test_reachable_provider_is_promoted_and_warning_cleared(
    app, live_probe, reachable_provider
) -> None:
    """Provider 可达（真实 /v1/models 200）→ 允许提升；旧告警码被清除。"""
    runtime_id = make_runtime(app)
    template_id, v1 = publish_runtime_version(
        app, runtime_id, body_with_provider("http://127.0.0.1:9/v1"), "v1"
    )
    with app.state.session_factory() as db:
        config_service.mark_applied(db, runtime_id, v1)
        db.commit()
    seed_last_good(app, runtime_id, v1)

    with app.state.session_factory() as db:
        assignment = config_service.ensure_assignment(db, runtime_id)
        assignment.last_error_code = "LAST_GOOD_PROBE_FAILED"
        db.add(assignment)
        db.commit()

    v2 = publish_next(app, template_id, body_with_provider(reachable_provider), "v2-good")
    with app.state.session_factory() as db:
        config_service.mark_applied(db, runtime_id, v2)
        db.commit()
    with app.state.session_factory() as db:
        promoted = config_service.promote_last_good(
            db, runtime_id, v2, reported_by_device=True
        )
        db.commit()
    assert promoted == v2
    last_good, error_code = last_good_of(app, runtime_id)
    assert last_good == v2
    assert error_code is None, "探测恢复后必须清除 LAST_GOOD_PROBE_FAILED 告警码"


def test_probe_can_be_disabled_explicitly(app, monkeypatch) -> None:
    """``FA_LAST_GOOD_PROBE=0`` 显式关闭探测（E2E/离线单测），行为回到修复前。"""
    monkeypatch.setenv("FA_LAST_GOOD_PROBE", "0")
    provider_health.clear_cache()
    runtime_id = make_runtime(app)
    template_id, v1 = publish_runtime_version(
        app, runtime_id, body_with_provider("http://127.0.0.1:9/v1"), "v1"
    )
    with app.state.session_factory() as db:
        config_service.mark_applied(db, runtime_id, v1)
        db.commit()
    seed_last_good(app, runtime_id, v1)
    v2 = publish_next(app, template_id, body_with_provider("http://127.0.0.1:9/v1"), "v2")
    with app.state.session_factory() as db:
        config_service.mark_applied(db, runtime_id, v2)
        db.commit()
        assert config_service.promote_last_good(
            db, runtime_id, v2, reported_by_device=True
        ) == v2
        db.commit()


def test_probe_uses_target_version_body_not_latest_published(app, live_probe) -> None:
    """探测的是**目标版本**的 Provider（DEF-001 同源数据：指针版本而非最新已发布）。"""
    runtime_id = make_runtime(app)
    template_id, v1 = publish_runtime_version(
        app, runtime_id, body_with_provider("http://127.0.0.1:9/v1", "model-v1"), "v1"
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ModelsHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        good_url = f"http://127.0.0.1:{server.server_address[1]}/v1"
        v2 = publish_next(app, template_id, body_with_provider(good_url, "model-v2"), "v2")
        # v3（最新已发布）是坏的：如果探测取错了源，就会拒绝提升 v2
        v3 = publish_next(app, template_id, body_with_provider("http://127.0.0.1:9/v1", "bad"), "v3")
        assert v3 != v2
        with app.state.session_factory() as db:
            config_service.mark_applied(db, runtime_id, v2)
            db.commit()
            assert config_service.promote_last_good(
                db, runtime_id, v2, reported_by_device=True
            ) == v2
            db.commit()
    finally:
        server.shutdown()
        server.server_close()
