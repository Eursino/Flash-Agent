"""并发压测探针（C-01/C-02 验收）：真实 uvicorn + 真实 HTTP，16 读 + 1 写。

用法：
    .venv/bin/python scripts/probes/probe_concurrency.py --rounds 30

输出（stdout，同时写入 docs/evidence/concurrency_stress.json）：
- 读/写请求的分位数（p50/p90/p95/p99/max）
- 5xx 计数与错误码分布（必须为 0）
- 日志中 ``database is locked`` / ``IntegrityError`` 出现次数（必须为 0）

为什么用真实 HTTP 而不是进程内线程直接调 session：
进程内直接打数据库会绕过 FastAPI 线程池与连接池的真实行为，且 pysqlite 的
``sqlite3_step`` 忙等对同进程线程的调度影响远大于真实请求-响应模型。
"""

from __future__ import annotations

import argparse
import json
import logging
import socket
import statistics
import sys
import threading
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

ORIGIN = "http://localhost:5173"
ADMIN_PASSWORD = "AdminPassw0rd!2026"


class CaptureHandler(logging.Handler):
    """收集含 ``database is locked`` / ``IntegrityError`` 的日志。"""

    def __init__(self) -> None:
        super().__init__()
        self.hits: list[str] = []
        self.lock = threading.Lock()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001
            return
        if "database is locked" in message or "IntegrityError" in message:
            with self.lock:
                self.hits.append(message[:200])


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _percentiles(values: list[float]) -> dict[str, float]:
    if not values:
        return {}
    ordered = sorted(values)
    n = len(ordered)

    def pick(ratio: float) -> float:
        index = min(n - 1, max(0, int(n * ratio) - 1))
        return round(ordered[index], 4)

    return {
        "n": n,
        "p50": pick(0.50),
        "p90": pick(0.90),
        "p95": pick(0.95),
        "p99": pick(0.99),
        "max": round(ordered[-1], 4),
        "mean": round(statistics.fmean(ordered), 4),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--rounds", type=int, default=30, help="每个读线程的请求数")
    parser.add_argument("--readers", type=int, default=16)
    parser.add_argument("--writes", type=int, default=20, help="写线程的总写入次数")
    parser.add_argument("--out", default=str(ROOT / "docs/evidence/concurrency_stress.json"))
    args = parser.parse_args()

    import uvicorn
    from alembic import command
    from alembic.config import Config

    from console.config import Settings
    from console.db.bootstrap import bootstrap
    from console.db.base import create_db_engine, create_session_factory
    from console.main import create_app

    workdir = Path("/tmp/fa_conc_probe")
    workdir.mkdir(parents=True, exist_ok=True)
    db_file = workdir / "console.db"
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(db_file) + suffix)
        if candidate.exists():
            candidate.unlink()
    database_url = f"sqlite:///{db_file}"

    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "console" / "migrations"))
    config.set_main_option("sqlalchemy.url", database_url)
    command.upgrade(config, "head")

    settings = Settings(
        env="test",
        database_url=database_url,
        backup_dir=str(workdir / "backups"),
        session_secret="probe-secret-key-with-at-least-32-chars",
        session_ttl_seconds=3600,
        cookie_secure=False,
        allowed_origins=ORIGIN,
        login_rate_limit_window=60,
        login_rate_limit_max=50,
        bootstrap_admin_username="admin",
        bootstrap_admin_password=ADMIN_PASSWORD,
        control_enabled=False,
    )
    (workdir / "backups").mkdir(exist_ok=True)
    app = create_app(settings)
    engine = create_db_engine(database_url)
    factory = create_session_factory(engine)
    with factory() as session:
        bootstrap(session, admin_username="admin", admin_password=ADMIN_PASSWORD)
        session.commit()

    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)

    capture = CaptureHandler()
    logging.getLogger().addHandler(capture)

    read_lat: list[float] = []
    write_lat: list[float] = []
    statuses: dict[str, int] = {}
    errors: list[str] = []
    lock = threading.Lock()

    with httpx.Client(base_url=base, timeout=30.0, headers={"Origin": ORIGIN}) as client:
        login = client.post(
            "/api/v1/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD}
        )
        login.raise_for_status()
        csrf = login.json()["data"]["csrf_token"]
        headers = {"X-CSRF-Token": csrf, "Origin": ORIGIN}

        def reader(_index: int) -> None:
            for _ in range(args.rounds):
                started = time.perf_counter()
                try:
                    response = client.get("/api/v1/runtimes?limit=20", headers=headers)
                except Exception as exc:  # noqa: BLE001
                    with lock:
                        errors.append(f"read {type(exc).__name__}: {exc}")
                    return
                elapsed = time.perf_counter() - started
                with lock:
                    read_lat.append(elapsed)
                    statuses[str(response.status_code)] = statuses.get(str(response.status_code), 0) + 1

        def writer() -> None:
            for index in range(args.writes):
                started = time.perf_counter()
                try:
                    response = client.post(
                        "/api/v1/nodes",
                        json={"name": f"probe-node-{index}"},
                        headers=headers,
                    )
                except Exception as exc:  # noqa: BLE001
                    with lock:
                        errors.append(f"write {type(exc).__name__}: {exc}")
                    return
                elapsed = time.perf_counter() - started
                with lock:
                    write_lat.append(elapsed)
                    statuses[str(response.status_code)] = statuses.get(str(response.status_code), 0) + 1
                time.sleep(0.01)

        started_all = time.perf_counter()
        readers = [threading.Thread(target=reader, args=(i,), daemon=True) for i in range(args.readers)]
        write_thread = threading.Thread(target=writer, daemon=True)
        for item in readers:
            item.start()
        write_thread.start()
        for item in readers:
            item.join(timeout=180)
        write_thread.join(timeout=180)
        duration = time.perf_counter() - started_all

    server.should_exit = True
    thread.join(timeout=10)
    engine.dispose()

    read_stats = _percentiles(read_lat)
    write_stats = _percentiles(write_lat)
    server_errors = {code: count for code, count in statuses.items() if code.startswith("5")}
    result = {
        "readers": args.readers,
        "rounds_per_reader": args.rounds,
        "writes": args.writes,
        "duration_seconds": round(duration, 2),
        "read_latency_seconds": read_stats,
        "write_latency_seconds": write_stats,
        "status_counts": statuses,
        "http_5xx": server_errors,
        "transport_errors": errors[:5],
        "database_locked_log_hits": capture.hits[:5],
        "pass": (not server_errors) and (not errors) and (not capture.hits)
        and read_stats.get("p95", 99) < 1.0,
    }
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
