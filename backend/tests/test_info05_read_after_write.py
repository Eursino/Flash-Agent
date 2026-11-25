"""INFO-05 回归：写请求返回后，资源必须**已经可见**（即建即 404 的读写一致性窗口）。

R2 现象：压测期 ``GET /tests/{id}`` 有 3/983 次在 ``POST`` 返回 202 之后立刻 404
（``TEST_RUN_NOT_FOUND``），稍后重试又正常。

根因（已查明）：``console/api/deps.py`` 的 ``get_db`` 是 **yield 依赖**，默认
``scope="request"`` —— FastAPI 先**把响应发给客户端**，之后才执行 ``yield`` 之后的
``db.commit()``。压测时提交要排写闸（本仓单写者 + busy 重试），响应与提交之间的窗口被
拉长到几十毫秒以上，客户端"先拿到 202、后读库"就会读不到。

修复：``Depends(get_db, scope="function")`` —— 提交在响应发出**之前**完成，
失败也会以 5xx 正确返回，而不是"已回 201、库里没有"。

本用例用**真实 uvicorn 服务 + 人为放慢 commit** 复现该窗口（TestClient 的 in-process
调用会等整个 ASGI 周期，测不出这个顺序）：

* 修复前（``scope="request"``）：POST 在 commit 完成前就返回 → 立刻 GET = 404；
* 修复后（``scope="function"``）：POST 返回时 commit 已完成 → 立刻 GET = 200。
"""

from __future__ import annotations

import socket
import sqlite3
import threading
import time
import uuid
from pathlib import Path

import httpx
import pytest
import uvicorn

from tests.conftest import ADMIN_PASSWORD, ORIGIN

COMMIT_DELAY_SECONDS = 1.0


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _LiveServer:
    """把 app 跑在真实 uvicorn 上（客户端能观察到"响应先到、提交后到"）。"""

    def __init__(self, app) -> None:
        self.port = _free_port()
        config = uvicorn.Config(
            app, host="127.0.0.1", port=self.port, log_level="warning", lifespan="off"
        )
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self) -> str:
        self.thread.start()
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if getattr(self.server, "started", False):
                return f"http://127.0.0.1:{self.port}"
            time.sleep(0.05)
        raise RuntimeError("uvicorn 未在 20s 内启动")

    def __exit__(self, *_exc) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=20)


@pytest.fixture()
def slow_commit(monkeypatch: pytest.MonkeyPatch):
    """把 commit 人为放慢（模拟压测时排在写闸后面的真实提交延迟）。"""
    # v1.1 W3-7：``GatedSession`` 是 SQLite 方言实现，已从 ``console.db.base`` 移出。
    from console.db.dialect.sqlite import GatedSession

    original = GatedSession.commit

    def slow_commit(self):  # noqa: ANN001 - 与父类同签名
        time.sleep(COMMIT_DELAY_SECONDS)
        return original(self)

    monkeypatch.setattr(GatedSession, "commit", slow_commit)
    return COMMIT_DELAY_SECONDS


def _login(base_url: str) -> tuple[httpx.Client, str]:
    client = httpx.Client(base_url=base_url, timeout=30)
    response = client.post(
        "/api/v1/auth/login",
        json={"username": "admin", "password": ADMIN_PASSWORD},
        headers={"Origin": ORIGIN},
    )
    assert response.status_code == 200, response.text
    return client, response.json()["data"]["csrf_token"]


def _create_runtime(app) -> str:
    from console.db.models import Runtime

    runtime_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        db.add(
            Runtime(
                id=runtime_id,
                node_id=None,
                name=f"rt-info05-{runtime_id[:8]}",
                status="online",
                runtime_version="0.1.0",
                protocol_version="1.0",
                capabilities_json="[]",
                created_at="2026-01-01T00:00:00Z",
                updated_at="2026-01-01T00:00:00Z",
            )
        )
        db.commit()
    return runtime_id


@pytest.mark.sqlite_only  # 用 sqlite3 直连库文件佐证落库 + uvicorn 真服务，SQLite 过渡期语义
def test_created_test_run_is_visible_immediately_after_202(seeded, slow_commit) -> None:
    app = seeded
    runtime_id = _create_runtime(app)
    db_path = Path(app.state.settings.database_url.replace("sqlite:///", ""))
    with _LiveServer(app) as base_url:
        client, csrf = _login(base_url)
        try:
            created = client.post(
                f"/api/v1/runtimes/{runtime_id}/tests",
                json={"level": "health"},
                headers={
                    "Origin": ORIGIN,
                    "X-CSRF-Token": csrf,
                    "Idempotency-Key": f"info05-{uuid.uuid4()}",
                },
            )
            assert created.status_code == 202, created.text
            run_id = created.json()["data"]["id"]

            # ① 立刻读详情：必须命中（修复前这里是 404）
            detail = client.get(f"/api/v1/tests/{run_id}", headers={"Origin": ORIGIN})
            assert detail.status_code == 200, (
                f"POST 已返回 202 但详情 404（读写一致性窗口复现）：{detail.text}"
            )
            assert detail.json()["data"]["id"] == run_id
        finally:
            client.close()

    # ② 独立连接佐证：响应返回时行已真正落库（不依赖 Console 自己的读路径）
    with sqlite3.connect(db_path) as conn:
        row = conn.execute("SELECT id FROM fa_test_runs WHERE id = ?", (run_id,)).fetchone()
    assert row is not None and row[0] == run_id


def test_get_db_commits_before_response_is_sent() -> None:
    """结构性不变式：会话依赖必须是 ``scope="function"``（提交先于响应）。

    守卫目的是防止有人把 ``scope`` 改回默认值（默认 ``"request"`` 会重新打开该窗口，
    而行为级用例需要人为放慢 commit 才能稳定复现，成本较高）。
    """
    from console.api.deps import DbSession

    metadata = DbSession.__metadata__[0]
    assert getattr(metadata, "dependency", None) is not None
    assert getattr(metadata, "scope", None) == "function", (
        "get_db 必须用 scope=\"function\"：否则 commit 在响应发出之后，"
        "压测下会重现 INFO-05（即建即 404）"
    )
