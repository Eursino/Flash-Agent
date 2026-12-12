"""R3 对抗探针：长写事务 + 高并发已认证请求时，/health 是否仍被拖慢。

动机：N-01 修复把 last_seen 写移入 ``run_in_threadpool``，但 /health 本身也是同步端点
（Starlette 默认把它放进同一个线程池 / anyio limiter，默认 40 tokens）。若在长写事务
期间有大量已认证请求各自占用线程池 0.2s（写闸超时），/health 可能被线程池排队拖慢。
本探针量化该残余风险：hold 2s 期间并发 40 个已认证请求，同时测 /health。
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

ADMIN_PASSWORD = "R3ProbeAdminPassw0rd!2026"
ORIGIN = "http://localhost:5173"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def summary(values: list[float]) -> dict:
    if not values:
        return {"n": 0}
    ordered = sorted(values)
    idx = min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))
    return {"n": len(values), "p50": round(statistics.median(values), 3),
            "p95": round(ordered[idx], 3), "max": round(max(values), 3)}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default="/opt/data/projects/flash-agent/backend/flash-agent-backend")
    parser.add_argument("--hold", type=float, default=2.0)
    parser.add_argument("--concurrency", type=int, default=40)
    parser.add_argument("--out", default="")
    args = parser.parse_args()

    root = Path(args.root).resolve()
    sys.path.insert(0, str(root))

    import httpx
    import uvicorn

    from alembic import command
    from alembic.config import Config as AlembicConfig
    from console.config import Settings
    from console.db.bootstrap import bootstrap
    from console.main import create_app

    workdir = Path(tempfile.mkdtemp(prefix="r3-holc-"))
    db_file = workdir / "console.db"
    url = f"sqlite:///{db_file}"
    cfg = AlembicConfig(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "console" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")

    settings = Settings(
        env="test", database_url=url, backup_dir=str(workdir / "backups"),
        session_secret="probe-secret-key-with-at-least-32-chars", cookie_secure=False,
        allowed_origins=ORIGIN, login_rate_limit_window=300, login_rate_limit_max=50,
        bootstrap_admin_username="admin", bootstrap_admin_password=ADMIN_PASSWORD,
        session_touch_interval_seconds=0, control_enabled=False,
    )
    app = create_app(settings)
    with app.state.session_factory() as db:
        bootstrap(db, admin_username="admin", admin_password=ADMIN_PASSWORD)
        db.commit()

    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="critical"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 30
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    base = f"http://127.0.0.1:{port}"

    result: dict = {"hold_seconds": args.hold, "concurrency": args.concurrency}
    try:
        with httpx.Client(base_url=base, timeout=30.0) as client:
            login = client.post("/api/v1/auth/login",
                                json={"username": "admin", "password": ADMIN_PASSWORD},
                                headers={"Origin": ORIGIN})
            assert login.status_code == 200, login.text
            baseline = []
            for _ in range(30):
                t0 = time.perf_counter()
                client.get("/health")
                baseline.append((time.perf_counter() - t0) * 1000.0)

            conn = sqlite3.connect(str(db_file), timeout=30, check_same_thread=False)
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("BEGIN IMMEDIATE")
            holding = True

            authed_results: list[dict] = []
            lock = threading.Lock()

            def authed_call() -> None:
                t0 = time.perf_counter()
                try:
                    r = client.get("/api/v1/auth/me")
                    entry = {"ms": (time.perf_counter() - t0) * 1000.0,
                             "status": r.status_code}
                except Exception as exc:  # noqa: BLE001
                    entry = {"ms": (time.perf_counter() - t0) * 1000.0, "status": None,
                             "error": type(exc).__name__}
                with lock:
                    authed_results.append(entry)

            workers = [threading.Thread(target=authed_call, daemon=True)
                       for _ in range(args.concurrency)]
            for w in workers:
                w.start()
            time.sleep(0.05)

            during = []
            deadline_during = time.time() + max(0.5, args.hold - 0.2)
            while time.time() < deadline_during:
                t0 = time.perf_counter()
                client.get("/health")
                during.append((time.perf_counter() - t0) * 1000.0)
            conn.commit()
            conn.close()
            for w in workers:
                w.join(timeout=30)
        result.update({
            "health_baseline_ms": summary(baseline),
            "health_during_ms": summary(during),
            "authed_ms": summary([x["ms"] for x in authed_results]),
            "authed_status": sorted({x.get("status") for x in authed_results}, key=str),
        })
        result["verdict"] = "PASS" if result["health_during_ms"]["p95"] < 200.0 else "SLOW"
    finally:
        server.should_exit = True
        thread.join(timeout=10)

    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.out:
        Path(args.out).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
