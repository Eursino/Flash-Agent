"""DEF-005 复现/验收探针：12 并发写（8 测试派发 + 2 Provider + 1 Secret + 1 配置）+ /ready 采样。

这是测试报告 §4 / §8.2 DEF-005 的**同一场景**（真实 uvicorn + 真实 HTTP）：
- 12 个并发写线程：8×L1~L4 测试派发、2×Provider 创建/删除、1×Secret 创建/删除、
  1×配置草稿+校验+发布；
- 第 8s 起再并发 10 路 Provider 创建（突发写）；
- 期间每 0.5s 请求 ``/ready``。

验收口径：
- HTTP 503 ``DB_BUSY`` == 0；
- 日志 ``database is locked`` == 0；
- 全部写请求成功（2xx/4xx 业务拒绝不算失败，5xx 才算）。

用法::

    .venv/bin/python scripts/probes/probe_writegate_12w.py \
        --label before --out docs/evidence/test_r1_r2/def005_before.json

脚本不改业务代码，每次全新临时库，可原样重跑（修复前后对照）。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import socket
import statistics
import sys
import tempfile
import threading
import time
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

ORIGIN = "http://localhost:5173"
ADMIN_PASSWORD = "AdminPassw0rd!2026"
RUN_SECONDS = 40.0
BURST_AT = 8.0
BURST_WIDTH = 10
READY_INTERVAL = 0.5


class CaptureHandler(logging.Handler):
    """收集写闸/锁竞争相关日志（``database is locked`` / 写闸超时 / 控制面失败）。"""

    PATTERNS = (
        "database is locked",
        "database is busy",
        "write gate timeout",
        "store control message failed",
        "control plane tick failed",
        "apply ack failed",
    )

    def __init__(self) -> None:
        super().__init__()
        self.hits: Counter[str] = Counter()
        self.samples: list[str] = []
        self.lock = threading.Lock()

    def emit(self, record: logging.LogRecord) -> None:  # noqa: D102
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001
            return
        for pattern in self.PATTERNS:
            if pattern in message:
                with self.lock:
                    self.hits[pattern] += 1
                    if len(self.samples) < 8:
                        self.samples.append(message[:300])
                break


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _percentiles(values: list[float]) -> dict[str, float]:
    if not values:
        return {"n": 0}
    ordered = sorted(values)
    n = len(ordered)

    def pick(ratio: float) -> float:
        return round(ordered[min(n - 1, max(0, int(n * ratio) - 1))] * 1000.0, 3)

    return {
        "n": n,
        "p50_ms": pick(0.50),
        "p95_ms": pick(0.95),
        "max_ms": round(ordered[-1] * 1000.0, 3),
        "mean_ms": round(statistics.fmean(ordered) * 1000.0, 3),
    }


def _error_code(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except Exception:  # noqa: BLE001
        return ""
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            return str(error.get("code") or "")
    return ""


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--label", default="current")
    parser.add_argument("--out", default="")
    parser.add_argument("--seconds", type=float, default=RUN_SECONDS)
    parser.add_argument("--control", default="1", help="1=控制面开启（与生产一致）")
    args = parser.parse_args()

    os.environ.setdefault("FA_MASTER_KEY", "probe-master-key-for-stress-only")
    os.environ.setdefault("FA_MASTER_KEY_VERSION", "1")

    import faulthandler

    dump_after = int(args.seconds + 45)
    faulthandler.dump_traceback_later(dump_after, repeat=True, exit=False)

    import uvicorn
    from alembic import command
    from alembic.config import Config

    from console.config import Settings
    from console.db.bootstrap import bootstrap
    from console.main import create_app
    from shared.protocols.config_schema import default_runtime_config

    workdir = Path(tempfile.mkdtemp(prefix="fa-wg12-", dir=str(Path("/dev/shm"))))
    db_file = workdir / "console.db"
    database_url = f"sqlite:///{db_file}"
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "console" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", database_url)
    command.upgrade(cfg, "head")
    (workdir / "backups").mkdir(exist_ok=True)

    settings = Settings(
        env="test",
        database_url=database_url,
        backup_dir=str(workdir / "backups"),
        session_secret="probe-secret-key-with-at-least-32-chars",
        session_ttl_seconds=3600,
        cookie_secure=False,
        allowed_origins=ORIGIN,
        login_rate_limit_window=60,
        login_rate_limit_max=200,
        bootstrap_admin_username="admin",
        bootstrap_admin_password=ADMIN_PASSWORD,
        db_fs_guard_enabled=False,
        control_enabled=args.control == "1",
        control_tick_interval_seconds=0.5,
    )
    app = create_app(settings)
    with app.state.session_factory() as session:
        bootstrap(session, admin_username="admin", admin_password=ADMIN_PASSWORD)
        session.commit()

    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(200):
        if server.started:
            break
        time.sleep(0.05)
    base = f"http://127.0.0.1:{port}"

    capture = CaptureHandler()
    logging.getLogger().addHandler(capture)
    logging.getLogger("flashagent").setLevel(logging.DEBUG)

    stop = threading.Event()
    lock = threading.Lock()
    records: list[dict[str, Any]] = []
    ready_lat: list[float] = []
    ready_status: Counter[str] = Counter()
    ready_busy_timeout: set[str] = set()
    control_plane_errors: list[str] = []

    def call(client: httpx.Client, op: str, method: str, path: str, **kwargs: Any) -> httpx.Response | None:
        started = time.perf_counter()
        try:
            response = client.request(method, path, **kwargs)
        except Exception as exc:  # noqa: BLE001
            with lock:
                records.append({"op": op, "status": -1, "code": type(exc).__name__,
                                "error": str(exc)[:200], "ms": None})
            return None
        elapsed = time.perf_counter() - started
        with lock:
            records.append({
                "op": op,
                "status": response.status_code,
                "code": _error_code(response),
                "ms": round(elapsed * 1000.0, 2),
                "path": path,
                "body": response.text[:200] if response.status_code >= 400 else "",
            })
        return response

    request_timeout = float(os.environ.get("WG12_HTTP_TIMEOUT", "15"))
    with httpx.Client(base_url=base, timeout=request_timeout, headers={"Origin": ORIGIN}) as base_client:
        login = base_client.post(
            "/api/v1/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD}
        )
        login.raise_for_status()
        csrf = login.json()["data"]["csrf_token"]
        headers = {"X-CSRF-Token": csrf, "Origin": ORIGIN}
        cookies = dict(base_client.cookies)

        runtime = base_client.post("/api/v1/runtimes", json={"name": "wg12-rt"}, headers=headers)
        if runtime.status_code != 201:
            raise SystemExit(f"runtime create failed {runtime.status_code}: {runtime.text[:300]}")
        runtime_id = runtime.json()["data"]["id"]

        templates = base_client.get("/api/v1/config-templates?limit=50", headers=headers)
        templates.raise_for_status()
        payload = templates.json()
        items = payload.get("items") or (payload.get("data") or {}).get("items") or []
        global_template = next(
            (item for item in items if item["scope_type"] == "global"), items[0] if items else None
        )
        if global_template is None:
            created_template = base_client.post(
                "/api/v1/config-templates",
                json={
                    "name": "wg12-global",
                    "scope_type": "global",
                    "scope_id": "",
                    "body": default_runtime_config(),
                },
                headers=headers,
            )
            if created_template.status_code != 201:
                raise SystemExit(
                    f"config template create failed {created_template.status_code}: "
                    f"{created_template.text[:300]}"
                )
            global_template = created_template.json()["data"]
        template_id = global_template["id"]

        def client() -> httpx.Client:
            return httpx.Client(base_url=base, timeout=request_timeout, cookies=cookies)

        def test_worker(worker: int) -> None:
            levels = ["health", "provider", "mcp", "agent_e2e"]
            step = 0
            with client() as http:
                while not stop.is_set():
                    level = levels[step % len(levels)]
                    call(
                        http, "test-create", "POST", f"/api/v1/runtimes/{runtime_id}/tests",
                        json={"level": level},
                        headers={**headers, "Idempotency-Key": f"wg12-{worker}-{step}-{uuid.uuid4()}"},
                    )
                    step += 1
                    time.sleep(0.2)

        def provider_worker(worker: int) -> None:
            step = 0
            with client() as http:
                while not stop.is_set():
                    created = call(
                        http, "provider-create", "POST", "/api/v1/provider-presets",
                        json={
                            "name": f"wg12-prov-{worker}-{step}",
                            "base_url": "http://mock-llm:8090/v1",
                            "model_id": "mock-small",
                        },
                        headers=headers,
                    )
                    if created is not None and created.status_code == 201:
                        preset_id = created.json()["data"]["id"]
                        call(http, "provider-delete", "DELETE",
                             f"/api/v1/provider-presets/{preset_id}", headers=headers)
                    step += 1
                    time.sleep(0.1)

        def secret_worker() -> None:
            step = 0
            with client() as http:
                while not stop.is_set():
                    created = call(
                        http, "secret-create", "POST", "/api/v1/secrets",
                        json={"name": f"wg12-secret-{step}", "value": "s3cr3t-value"},
                        headers=headers,
                    )
                    if created is not None and created.status_code == 201:
                        secret_id = created.json()["data"]["id"]
                        call(http, "secret-delete", "DELETE",
                             f"/api/v1/secrets/{secret_id}", headers=headers)
                    step += 1
                    time.sleep(0.2)

        def config_worker() -> None:
            step = 0
            with client() as http:
                while not stop.is_set():
                    body = default_runtime_config()
                    body["runner"]["max_tool_rounds"] = 1 + (step % 3)
                    created = call(
                        http, "config-create", "POST", "/api/v1/config-versions",
                        json={"template_id": template_id, "body": body,
                              "change_summary": f"wg12-{step}"},
                        headers=headers,
                    )
                    if created is not None and created.status_code == 201:
                        version_id = created.json()["data"]["id"]
                        call(http, "config-validate", "POST",
                             f"/api/v1/config-versions/{version_id}/validate", headers=headers)
                        call(http, "config-publish", "POST",
                             f"/api/v1/config-versions/{version_id}/publish", headers=headers)
                    step += 1
                    time.sleep(0.3)

        def ready_worker() -> None:
            with client() as http:
                while not stop.is_set():
                    started = time.perf_counter()
                    try:
                        response = http.get("/ready")
                    except Exception:  # noqa: BLE001
                        with lock:
                            ready_status["transport-error"] += 1
                        continue
                    with lock:
                        ready_lat.append(time.perf_counter() - started)
                        ready_status[str(response.status_code)] += 1
                        busy = (response.json().get("database") or {}).get("busy_timeout")
                        if busy is not None:
                            ready_busy_timeout.add(str(busy))
                    time.sleep(READY_INTERVAL)

        def burst_worker(index: int) -> None:
            time.sleep(BURST_AT)
            with client() as http:
                call(
                    http, "burst-provider-create", "POST", "/api/v1/provider-presets",
                    json={
                        "name": f"wg12-burst-{index}-{uuid.uuid4().hex[:6]}",
                        "base_url": "http://mock-llm:8090/v1",
                        "model_id": "mock-small",
                    },
                    headers=headers,
                )

        workers: list[threading.Thread] = []
        workers += [threading.Thread(target=test_worker, args=(i,), daemon=True) for i in range(8)]
        workers += [threading.Thread(target=provider_worker, args=(i,), daemon=True) for i in range(2)]
        workers.append(threading.Thread(target=secret_worker, daemon=True))
        workers.append(threading.Thread(target=config_worker, daemon=True))
        sampler = threading.Thread(target=ready_worker, daemon=True)
        burst = [threading.Thread(target=burst_worker, args=(i,), daemon=True) for i in range(BURST_WIDTH)]

        started = time.perf_counter()
        sampler.start()
        for worker in workers:
            worker.start()
        for item in burst:
            item.start()
        time.sleep(args.seconds)
        stop.set()
        for worker in workers + [sampler] + burst:
            worker.join(timeout=30)
        duration = time.perf_counter() - started

        try:
            post = base_client.post("/api/v1/nodes", json={"name": "wg12-after"}, headers=headers)
            after_status = post.status_code
        except Exception as exc:  # noqa: BLE001
            after_status = f"error:{type(exc).__name__}"

    server.should_exit = True
    thread.join(timeout=20)

    with lock:
        snapshot = list(records)

    status_by_op: dict[str, Counter[str]] = {}
    fail_detail: list[dict[str, Any]] = []
    for item in snapshot:
        key = item["op"]
        status_by_op.setdefault(key, Counter())[str(item["status"])] += 1
        if item["status"] == -1 or item["status"] >= 400:
            fail_detail.append(item)

    db_busy = sum(1 for item in snapshot if item["code"] == "DB_BUSY")
    http_5xx = sum(1 for item in snapshot if isinstance(item["status"], int) and item["status"] >= 500)
    lock_hits = capture.hits.get("database is locked", 0)
    result = {
        "label": args.label,
        "scenario": "12 并发写 + 8s 后 10 路 Provider 突发 + /ready 0.5s 采样",
        "duration_seconds": round(duration, 2),
        "workers": {"test": 8, "provider": 2, "secret": 1, "config": 1},
        "burst_width": BURST_WIDTH,
        "control_plane_enabled": args.control == "1",
        "total_requests": len(snapshot),
        "status_by_op": {op: dict(counter) for op, counter in sorted(status_by_op.items())},
        "db_busy_503": db_busy,
        "http_5xx": http_5xx,
        "client_timeouts": sum(
            1 for item in snapshot
            if item["code"] in {"ReadTimeout", "ConnectTimeout", "ReadError", "ConnectError"}
        ),
        "log_hits": dict(capture.hits),
        "log_samples": capture.samples,
        "failures": fail_detail[:20],
        "ready": {
            "status_counts": dict(ready_status),
            "latency": _percentiles(ready_lat),
            "busy_timeout_reported": sorted(ready_busy_timeout),
        },
        "post_stress_single_write_status": after_status,
        "pass": db_busy == 0 and http_5xx == 0 and lock_hits == 0 and after_status in (200, 201)
        and not any(item["status"] == -1 for item in snapshot),
        "server_errors": control_plane_errors,
    }

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({k: v for k, v in result.items() if k not in {"failures", "log_samples"}},
                     indent=2, ensure_ascii=False))
    return 0 if result["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
