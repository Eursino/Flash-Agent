"""R3 独立探针：N-01 写闸是否阻塞事件循环（before/after 同参数对照）。

自写实现（不复用开发方 probe 逻辑）：
1. 临时库 + alembic head + bootstrap admin；
2. uvicorn 真实 HTTP；
3. 独立连接 BEGIN IMMEDIATE 持有 N 秒（模拟请求内长写事务/在线备份）；
4. 并发发一个已认证请求（session_touch_interval_seconds=0 强制触发 last_seen 写）；
5. 在此期间高频 GET /health，统计 p50/p95。

判定：during p95 < 200ms 且不随 hold 时长线性增长 ⇒ 事件循环未被阻塞。
用法： python probe_hol_r3.py --root <代码树> --label before --hold 2 --out x.json
"""
from __future__ import annotations

import argparse
import json
import os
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


def pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((q / 100.0) * (len(ordered) - 1)))))
    return ordered[idx]


def summary(values: list[float]) -> dict:
    return {
        "n": len(values),
        "p50": round(statistics.median(values), 3) if values else 0.0,
        "p95": round(pct(values, 95), 3),
        "min": round(min(values), 3) if values else 0.0,
        "max": round(max(values), 3) if values else 0.0,
    }


def upgrade(root: Path, database_url: str) -> None:
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "console" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", database_url)
    command.upgrade(cfg, "head")


def build_app(root: Path, database_url: str, backup_dir: Path):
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
        session_touch_interval_seconds=0,
        control_enabled=False,
    )
    app = create_app(settings)
    with app.state.session_factory() as db:
        bootstrap(db, admin_username="admin", admin_password=ADMIN_PASSWORD)
        db.commit()
    return app


class Holder(threading.Thread):
    def __init__(self, db_file: Path, seconds: float) -> None:
        super().__init__(daemon=True)
        self.db_file = db_file
        self.seconds = seconds
        self.ready = threading.Event()
        self.done = threading.Event()
        self.error: str | None = None

    def run(self) -> None:
        conn = sqlite3.connect(str(self.db_file), timeout=30, check_same_thread=False)
        try:
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("BEGIN IMMEDIATE")
            self.ready.set()
            time.sleep(self.seconds)
            conn.commit()
        except Exception as exc:  # noqa: BLE001
            self.error = f"{type(exc).__name__}: {exc}"
        finally:
            conn.close()
            self.done.set()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("--label", default="current")
    parser.add_argument("--hold", type=float, default=2.0)
    parser.add_argument("--out", default="")
    args = parser.parse_args()

    root = Path(args.root).resolve()
    sys.path.insert(0, str(root))
    os.chdir(root)

    import httpx
    import uvicorn

    import console

    workdir = Path(tempfile.mkdtemp(prefix="r3-hol-"))
    db_file = workdir / "console.db"
    url = f"sqlite:///{db_file}"
    upgrade(root, url)
    app = build_app(root, url, workdir / "backups")

    port = free_port()
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="critical")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 30
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    base = f"http://127.0.0.1:{port}"

    result: dict = {
        "label": args.label, "code_root": str(root),
        "console_module": str(getattr(console, "__file__", "")),
        "hold_seconds": args.hold,
    }
    try:
        with httpx.Client(base_url=base, timeout=30.0) as client:
            login = client.post("/api/v1/auth/login",
                                json={"username": "admin", "password": ADMIN_PASSWORD},
                                headers={"Origin": ORIGIN})
            if login.status_code != 200:
                raise SystemExit(f"login failed {login.status_code} {login.text[:300]}")

            baseline = []
            for _ in range(40):
                t0 = time.perf_counter()
                r = client.get("/health")
                baseline.append((time.perf_counter() - t0) * 1000.0)
                assert r.status_code == 200, r.status_code

            holder = Holder(db_file, args.hold)
            holder.start()
            if not holder.ready.wait(timeout=10) or holder.error:
                raise SystemExit(f"holder failed: {holder.error}")

            touch_box: dict = {}

            def touch() -> None:
                t0 = time.perf_counter()
                try:
                    r = client.get("/api/v1/auth/me")
                    touch_box.update(ms=(time.perf_counter() - t0) * 1000.0,
                                     status=r.status_code)
                except Exception as exc:  # noqa: BLE001
                    touch_box.update(ms=(time.perf_counter() - t0) * 1000.0,
                                     status=None, error=f"{type(exc).__name__}: {exc}")

            touch_thread = threading.Thread(target=touch, daemon=True)
            touch_thread.start()
            time.sleep(0.15)

            during: list[float] = []
            during_status: list[int] = []
            hard_deadline = time.time() + max(0.6, args.hold - 0.2)
            while time.time() < hard_deadline:
                t0 = time.perf_counter()
                r = client.get("/health")
                during.append((time.perf_counter() - t0) * 1000.0)
                during_status.append(r.status_code)

            touch_thread.join(timeout=args.hold + 20)
            holder.done.wait(timeout=args.hold + 10)

            after = []
            time.sleep(0.2)
            for _ in range(10):
                t0 = time.perf_counter()
                client.get("/health")
                after.append((time.perf_counter() - t0) * 1000.0)

        result.update({
            "health_baseline_ms": summary(baseline),
            "health_during_ms": summary(during),
            "health_after_ms": summary(after),
            "touch_request_ms": round(touch_box.get("ms", 0.0), 3),
            "touch_status": touch_box.get("status"),
            "health_during_status": during_status,
            "holder_error": holder.error,
        })
        result["verdict"] = "PASS" if result["health_during_ms"]["p95"] < 200.0 else "STALLED"
    finally:
        server.should_exit = True
        thread.join(timeout=10)

    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.out:
        Path(args.out).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
