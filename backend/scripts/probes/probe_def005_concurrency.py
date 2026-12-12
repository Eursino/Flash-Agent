"""DEF-005（P0）取证探针：12 并发写是否在写闸预算内排队成功。

复刻阶段三测试 R1 的场景（报告 §8.2 DEF-005）：
- 8 个线程循环 ``POST /api/v1/runtimes/{id}/tests``（L1~L4）
- 2 个线程循环创建/删除 Provider 预设
- 1 个线程循环创建/删除 Secret
- 1 个线程循环创建/校验/发布配置版本
- 第 8s 再并发 10 个 Provider 创建
- 期间每 0.5s 请求 ``/ready``，并统计 Console 日志里的 ``database is locked``

输出：JSON 摘要（HTTP 状态码分布、503 数、locked 行数、/ready 观测、耗时）。
用法：
    python scripts/probes/probe_def005_concurrency.py --out /tmp/def005.json --seconds 14
旧实现（修复前）用独立 worktree + ``PYTHONPATH=<worktree>`` 跑同一脚本对照。
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import statistics
import sys
import tempfile
import threading
import time
import uuid
from collections import Counter, defaultdict
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _migrate(db_url: str) -> None:
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "console" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "head")


def _seed(db_url: str) -> None:
    from console.db.bootstrap import bootstrap
    from console.db.base import create_db_engine, create_session_factory
    from console.db.models import Runtime

    engine = create_db_engine(db_url)
    factory = create_session_factory(engine)
    with factory() as db:
        bootstrap(db, admin_username="admin", admin_password="AdminPassw0rd!2026")
        db.add(
            Runtime(
                id="probe-rt-1",
                node_id=None,
                name="probe-rt-1",
                status="online",
                runtime_version="0.1.0",
                protocol_version="1.0",
                capabilities_json="[]",
                created_at="2026-11-21T00:00:00Z",
                updated_at="2026-11-21T00:00:00Z",
            )
        )
        db.commit()
    engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--seconds", type=float, default=14.0)
    parser.add_argument("--label", default="")
    args = parser.parse_args()

    workdir = Path(tempfile.mkdtemp(prefix="fa-def005-", dir=os.environ.get("FA_PROBE_TMPDIR", "/dev/shm")))
    # Secret 路径要参与并发写（测试员场景含 1 个 Secret 线程）：主密钥由外部注入。
    os.environ.setdefault("FA_MASTER_KEY", "def005-probe-master-key-32-chars!")
    db_path = workdir / "console.db"
    db_url = f"sqlite:///{db_path}"
    log_path = workdir / "console.log"

    _migrate(db_url)
    _seed(db_url)

    from console.config import Settings
    from console.main import create_app

    port = _free_port()
    settings = Settings(
        env="test",
        database_url=db_url,
        backup_dir=str(workdir / "backups"),
        session_secret="def005-probe-secret-key-at-least-32-chars",
        session_ttl_seconds=3600,
        cookie_secure=False,
        allowed_origins="http://localhost:5173",
        db_fs_guard_enabled=False,
    )
    (workdir / "backups").mkdir(exist_ok=True)
    app = create_app(settings)

    import logging

    import uvicorn

    log_file = open(log_path, "w", encoding="utf-8")
    handler = logging.StreamHandler(log_file)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(logging.INFO)
    server = uvicorn.Server(
        uvicorn.Config(
            app, host="127.0.0.1", port=port, log_config=None, access_log=False
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    old_stderr = sys.stderr
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        deadline = time.time() + 30
        client = httpx.Client(base_url=base, timeout=30.0)
        while time.time() < deadline:
            try:
                if client.get("/ready").status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.2)
        else:
            print("console 未能 ready", file=old_stderr)
            return 2

        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "AdminPassw0rd!2026"},
        )
        if login.status_code != 200:
            print(f"login failed {login.status_code}: {login.text[:200]}", file=old_stderr)
            return 2
        csrf = login.json()["data"]["csrf_token"]
        client.headers["X-CSRF-Token"] = csrf

        results: dict[str, Counter] = defaultdict(Counter)
        errors: dict[str, list[str]] = defaultdict(list)
        lock = threading.Lock()
        stop_at = time.time() + args.seconds
        ready_samples: list[tuple[int, str]] = []

        def record(name: str, status: int, text: str = "") -> None:
            with lock:
                results[name][status] += 1
                if status >= 500 and len(errors[name]) < 5:
                    errors[name].append(text[:300])

        def test_worker(index: int) -> None:
            levels = ["health", "provider", "mcp", "agent_e2e"]
            i = 0
            while time.time() < stop_at:
                payload = {
                    "level": levels[(index + i) % len(levels)],
                    "prompt": "probe",
                    "timeout_seconds": 8,
                }
                try:
                    response = client.post(
                        "/api/v1/runtimes/probe-rt-1/tests",
                        json=payload,
                        headers={"Idempotency-Key": f"probe-{index}-{i}-{uuid.uuid4()}"},
                    )
                    record("tests", response.status_code, response.text)
                except httpx.HTTPError as exc:
                    record("tests", -1, str(exc))
                i += 1

        def provider_worker(index: int) -> None:
            i = 0
            while time.time() < stop_at:
                name = f"probe-provider-{index}-{i}-{uuid.uuid4().hex[:6]}"
                try:
                    created = client.post(
                        "/api/v1/provider-presets",
                        json={
                            "name": name,
                            "base_url": "http://127.0.0.1:9/v1",
                            "model_id": "probe-model",
                        },
                    )
                    record("providers", created.status_code, created.text)
                    if created.status_code == 201:
                        preset_id = created.json()["data"]["id"]
                        deleted = client.delete(f"/api/v1/provider-presets/{preset_id}")
                        record("providers", deleted.status_code, deleted.text)
                except httpx.HTTPError as exc:
                    record("providers", -1, str(exc))
                i += 1

        def secret_worker() -> None:
            i = 0
            while time.time() < stop_at:
                name = f"probe-secret-{i}-{uuid.uuid4().hex[:6]}"
                try:
                    created = client.post(
                        "/api/v1/secrets", json={"name": name, "value": "s3cret"}
                    )
                    record("secrets", created.status_code, created.text)
                    if created.status_code == 201:
                        secret_id = created.json()["data"]["id"]
                        deleted = client.delete(f"/api/v1/secrets/{secret_id}")
                        record("secrets", deleted.status_code, deleted.text)
                except httpx.HTTPError as exc:
                    record("secrets", -1, str(exc))
                i += 1

        config_body = {
            "schema_version": "1.0",
            "runner": {"engine": "flash", "mode": "fast_tool", "max_model_calls": 2,
                       "max_tool_rounds": 1, "max_recovery_calls": 0,
                       "finalize_on_exhaustion": False, "timeout_seconds": 60},
            "provider": {"base_url": "http://127.0.0.1:9/v1", "model": "probe-model"},
            "tools": {"allowed": [], "denied": [], "max_tools_per_request": 16},
        }

        def config_worker() -> None:
            i = 0
            while time.time() < stop_at:
                try:
                    created = client.post(
                        "/api/v1/config-templates",
                        json={
                            "name": f"probe-tpl-{i}-{uuid.uuid4().hex[:6]}",
                            "scope_type": "global",
                            "body": config_body,
                        },
                    )
                    record("configs", created.status_code, created.text)
                    if created.status_code == 201:
                        template_id = created.json()["data"]["id"]
                        version = client.post(
                            "/api/v1/config-versions",
                            json={"template_id": template_id, "body": config_body,
                                  "change_summary": "probe"},
                        )
                        record("configs", version.status_code, version.text)
                        if version.status_code == 201:
                            version_id = version.json()["data"]["id"]
                            validated = client.post(
                                f"/api/v1/config-versions/{version_id}/validate"
                            )
                            record("configs", validated.status_code, validated.text)
                            published = client.post(
                                f"/api/v1/config-versions/{version_id}/publish"
                            )
                            record("configs", published.status_code, published.text)
                except httpx.HTTPError as exc:
                    record("configs", -1, str(exc))
                i += 1

        def burst() -> None:
            time.sleep(max(0.0, (stop_at - 6.0) - time.time()))
            def one(index: int) -> None:
                try:
                    response = client.post(
                        "/api/v1/provider-presets",
                        json={
                            "name": f"probe-burst-{index}-{uuid.uuid4().hex[:6]}",
                            "base_url": "http://127.0.0.1:9/v1",
                            "model_id": "probe-model",
                        },
                    )
                    record("burst", response.status_code, response.text)
                except httpx.HTTPError as exc:
                    record("burst", -1, str(exc))

            threads = [threading.Thread(target=one, args=(i,)) for i in range(10)]
            for item in threads:
                item.start()
            for item in threads:
                item.join()

        threads = [threading.Thread(target=test_worker, args=(i,)) for i in range(8)]
        threads += [threading.Thread(target=provider_worker, args=(i,)) for i in range(2)]
        threads.append(threading.Thread(target=secret_worker))
        threads.append(threading.Thread(target=config_worker))
        burst_thread = threading.Thread(target=burst)

        started = time.time()
        for item in threads:
            item.start()
        burst_thread.start()
        while time.time() < stop_at:
            check_started = time.perf_counter()
            try:
                ready = client.get("/ready")
                ready_samples.append(
                    (ready.status_code, f"{ready.text[:120]} {int((time.perf_counter() - check_started) * 1000)}ms")
                )
            except httpx.HTTPError as exc:
                ready_samples.append((-1, str(exc)))
            time.sleep(0.3)
        for item in threads:
            item.join()
        burst_thread.join()
        elapsed = time.time() - started
        client.close()
    finally:
        server.should_exit = True
        thread.join(timeout=15)
        sys.stderr = old_stderr
        log_file.flush()
        log_file.close()

    log_text = log_path.read_text(encoding="utf-8", errors="replace")
    locked_lines = [line for line in log_text.splitlines() if "database is locked" in line]
    busy_ready = [item for item in ready_samples if item[0] != 200]

    def summary(counter: Counter) -> dict:
        return {
            "total": sum(counter.values()),
            "by_status": {str(code): count for code, count in sorted(counter.items())},
            "http_5xx": sum(count for code, count in counter.items() if code >= 500),
            "http_503": counter.get(503, 0),
        }

    ready_latencies = []
    for _, text in ready_samples:
        if text.rstrip().endswith("ms"):
            try:
                ready_latencies.append(int(text.rsplit(" ", 1)[-1].rstrip("ms")))
            except ValueError:
                pass

    payload = {
        "label": args.label,
        "python": sys.version.split()[0],
        "root": str(ROOT),
        "seconds": elapsed,
        "per_endpoint": {name: summary(counter) for name, counter in results.items()},
        "sample_5xx": errors,
        "database_is_locked_lines": len(locked_lines),
        "database_is_locked_samples": locked_lines[:3],
        "ready": {
            "samples": len(ready_samples),
            "non_200": busy_ready[:5],
            "p50_ms": statistics.median(ready_latencies) if ready_latencies else None,
            "max_ms": max(ready_latencies) if ready_latencies else None,
        },
        "workdir": str(workdir),
        "log_path": str(log_path),
    }
    Path(args.out).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({
        "out": args.out,
        "elapsed": round(elapsed, 1),
        "503_total": sum(item["http_503"] for item in payload["per_endpoint"].values()),
        "5xx_total": sum(item["http_5xx"] for item in payload["per_endpoint"].values()),
        "database_is_locked": len(locked_lines),
        "ready_non_200": len(busy_ready),
        "per_endpoint": {k: v["by_status"] for k, v in payload["per_endpoint"].items()},
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
