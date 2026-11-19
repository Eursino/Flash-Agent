"""N-01 探针：写事务持有期间 /health 是否被事件循环阻塞（前后对照）。

背景
----
C-02 引入的进程内写闸是**同步** threading.Lock。若在 ASGI 事件循环线程里同步等待
（旧实现：``AuthMiddleware.dispatch`` 直接调用同步 ``_touch_last_seen``，以及 403 审计
``_record_denied``），长写事务期间整个事件循环停摆 ⇒ 只读请求与 ``/health`` 一起排队。

本探针用一个 2s 的 ``BEGIN IMMEDIATE`` 写事务模拟「长写」（如请求内在线备份），
并把 ``session_touch_interval_seconds`` 设为 0 强制每个已认证请求触发会话 touch，
然后测量：

1. ``/health`` 基线 p50/p95（无写事务）；
2. 写事务持有期间 ``/health`` 的 p50/p95；
3. 同一时刻一个已认证 API 请求（会触发 touch）的耗时。

判定：``/health`` 在写事务期间 p95 接近基线（< 200ms）即视为「事件循环未被阻塞」。

用法::

    .venv/bin/python scripts/probes/probe_write_gate_hol.py --label before \
        --out docs/evidence/n01_write_gate_hol_before.json

脚本不修改业务代码，每次使用全新临时库，可原样重跑。
"""

from __future__ import annotations

import argparse
import json
import socket
import sqlite3
import statistics
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import uvicorn

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

ADMIN_PASSWORD = "ProbeAdminPassw0rd!2026"
ORIGIN = "http://localhost:5173"
HOLD_SECONDS = 2.0
BASELINE_SAMPLES = 40
DURING_SAMPLES = 12


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return ordered[index]


def summarize(values_ms: list[float]) -> dict[str, float]:
    return {
        "n": len(values_ms),
        "p50": round(statistics.median(values_ms), 3) if values_ms else 0.0,
        "p95": round(percentile(values_ms, 95), 3),
        "max": round(max(values_ms), 3) if values_ms else 0.0,
        "min": round(min(values_ms), 3) if values_ms else 0.0,
    }


def upgrade_database(database_url: str) -> None:
    from alembic import command
    from alembic.config import Config as AlembicConfig

    cfg = AlembicConfig(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "console" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", database_url)
    command.upgrade(cfg, "head")


def build_app(database_url: str, backup_dir: Path):
    from console.config import Settings
    from console.db.bootstrap import bootstrap
    from console.main import create_app

    settings = Settings(
        env="test",
        database_url=database_url,
        backup_dir=str(backup_dir),
        session_secret="probe-secret-key-with-at-least-32-chars",
        cookie_secure=False,
        allowed_origins=ORIGIN,
        login_rate_limit_window=300,
        login_rate_limit_max=50,
        bootstrap_admin_username="admin",
        bootstrap_admin_password=ADMIN_PASSWORD,
        # 关键：0 = 每个已认证请求都触发一次 last_seen 写入
        session_touch_interval_seconds=0,
        control_enabled=False,
    )
    app = create_app(settings)
    with app.state.session_factory() as session:
        bootstrap(session, admin_username="admin", admin_password=ADMIN_PASSWORD)
        session.commit()
    return app


class Server:
    def __init__(self, app: Any) -> None:
        self.port = free_port()
        self.server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="critical")
        )
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def start(self) -> None:
        self.thread.start()
        deadline = time.time() + 30
        while not self.server.started and time.time() < deadline:
            time.sleep(0.05)

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


def timed_get(client: httpx.Client, url: str) -> tuple[float, int]:
    started = time.perf_counter()
    response = client.get(url)
    return (time.perf_counter() - started) * 1000.0, response.status_code


class WriteHolder(threading.Thread):
    """在独立连接上持有 BEGIN IMMEDIATE N 秒（模拟请求内的长写事务/在线备份）。"""

    def __init__(self, db_file: Path, seconds: float) -> None:
        super().__init__(daemon=True)
        self.db_file = db_file
        self.seconds = seconds
        self.holding = threading.Event()
        self.done = threading.Event()
        self.error: str | None = None

    def run(self) -> None:
        connection = sqlite3.connect(str(self.db_file), timeout=30, check_same_thread=False)
        try:
            connection.execute("PRAGMA busy_timeout=30000")
            connection.execute("BEGIN IMMEDIATE")
            self.holding.set()
            time.sleep(self.seconds)
            connection.commit()
        except Exception as exc:  # noqa: BLE001
            self.error = f"{type(exc).__name__}: {exc}"
        finally:
            connection.close()
            self.done.set()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--label", default="current")
    parser.add_argument("--out", default="")
    parser.add_argument("--hold-seconds", type=float, default=HOLD_SECONDS)
    args = parser.parse_args()

    workdir = Path(tempfile.mkdtemp(prefix="n01-hol-"))
    db_file = workdir / "console.db"
    database_url = f"sqlite:///{db_file}"
    upgrade_database(database_url)
    app = build_app(database_url, workdir / "backups")
    server = Server(app)
    server.start()

    result: dict[str, Any] = {"label": args.label, "hold_seconds": args.hold_seconds}
    try:
        with httpx.Client(base_url=server.url, timeout=30.0) as client:
            login = client.post(
                "/api/v1/auth/login",
                json={"username": "admin", "password": ADMIN_PASSWORD},
                headers={"Origin": ORIGIN},
            )
            if login.status_code != 200:
                raise SystemExit(f"login failed: {login.status_code} {login.text[:300]}")
            csrf = login.json()["data"]["csrf_token"]

            # --- 基线：无写事务 ---
            baseline: list[float] = []
            for _ in range(BASELINE_SAMPLES):
                elapsed, status = timed_get(client, "/health")
                assert status == 200, status
                baseline.append(elapsed)
            # 已认证请求基线（触发 touch）
            authed_baseline: list[float] = []
            for _ in range(5):
                started = time.perf_counter()
                response = client.get("/api/v1/auth/me")
                authed_baseline.append((time.perf_counter() - started) * 1000.0)
                assert response.status_code == 200, response.text

            # --- 写事务持有期间 ---
            holder = WriteHolder(db_file, args.hold_seconds)
            holder.start()
            holder.holding.wait(timeout=10)
            if holder.error:
                raise SystemExit(f"holder failed: {holder.error}")

            # 关键：并发起一个「会触发 last_seen 写入」的已认证请求，让它卡在写闸/写锁上；
            # 与此同时测量 /health —— 若事件循环被该同步等待阻塞，/health 会被拖慢。
            touch_box: dict[str, Any] = {}

            def _touch() -> None:
                started = time.perf_counter()
                try:
                    response = client.get("/api/v1/auth/me")
                    touch_box.update(
                        elapsed_ms=(time.perf_counter() - started) * 1000.0,
                        status=response.status_code,
                    )
                except Exception as exc:  # noqa: BLE001
                    touch_box.update(elapsed_ms=(time.perf_counter() - started) * 1000.0,
                                     status=None, error=f"{type(exc).__name__}: {exc}")

            touch_thread = threading.Thread(target=_touch, daemon=True)
            touch_thread.start()
            time.sleep(0.15)  # 让 touch 请求先进入写闸等待

            during: list[float] = []
            during_status: list[int] = []
            deadline = time.time() + max(0.5, args.hold_seconds - 0.2)
            while time.time() < deadline and len(during) < DURING_SAMPLES:
                elapsed, status = timed_get(client, "/health")
                during.append(elapsed)
                during_status.append(status)

            touch_thread.join(timeout=args.hold_seconds + 15)
            holder.done.wait(timeout=args.hold_seconds + 10)
            touch_elapsed = float(touch_box.get("elapsed_ms") or 0.0)
            touch_status = touch_box.get("status")

            # 写事务结束后的恢复确认
            time.sleep(0.2)
            after: list[float] = []
            for _ in range(10):
                elapsed, _status = timed_get(client, "/health")
                after.append(elapsed)

        result.update(
            {
                "health_baseline_ms": summarize(baseline),
                "health_during_write_ms": summarize(during),
                "health_after_write_ms": summarize(after),
                "authed_baseline_ms": summarize(authed_baseline),
                "authed_during_write_ms": {"n": 1, "value": round(touch_elapsed, 3),
                                           "status": touch_status},
                "health_during_status": during_status,
                "holder_error": holder.error,
            }
        )
        baseline_p95 = result["health_baseline_ms"]["p95"]
        during_p95 = result["health_during_write_ms"]["p95"]
        result["baseline_p95_ms"] = baseline_p95
        result["during_p95_ms"] = during_p95
        result["p95_inflation_x"] = round(during_p95 / baseline_p95, 1) if baseline_p95 else None
        result["verdict"] = "PASS" if during_p95 < 200.0 else "STALLED"
    finally:
        server.stop()

    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"[written] {out}")
    return 0 if result.get("verdict") == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
