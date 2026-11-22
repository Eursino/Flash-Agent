"""DEF-017 B-1 证据探针：新库「首访」config:effective / config:diff 并发懒初始化竞态。

缺陷现象（审查方受控复现）：全新数据库里第一次打开 Runtime「配置」tab，前端
``onTabChange`` 并发发出 ``GET /runtimes/{id}/config:diff`` 与
``GET /runtimes/{id}/config:effective``；两条 GET 都走
``runtime_layers(..., ensure_defaults=True)``，首次命中时懒创建公司默认模板
（模板 + 版本 + 校验 + 发布 + assignment，全是写操作）。并发下一条赢、另一条
``IntegrityError`` → 统一错误处理映射成 500「数据库错误」，重试才 200。

本探针**真起 uvicorn**（真实 TCP，非 in-process TestClient）+ Alembic 迁移后的真实
SQLite，按轮次把库「打回首访状态」（删掉全局配置链与 Runtime 指针），再并发打两条
GET，记录每轮状态码 / 错误码 / request_id，最后统计 500 次数与全局模板数量。

用法::

    .venv/bin/python scripts/probes/probe_def017r2_first_hit_race.py \
        --rounds 100 --out docs/evidence/def017r2/probe_first_hit_race.json

本脚本不做断言（便于对任意 commit 复跑对照），结论全部落 JSON。
"""

from __future__ import annotations

import argparse
import json
import shutil
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import uvicorn

#: DEF-012：脚本以「直接执行」方式运行时 ``sys.path[0]`` 是 ``<repo>/scripts``，
#: 不含仓库根；引导必须早于任何 ``console.*`` 导入（tests/test_script_entrypoints.py
#: 的 AST 不变式会静态检查这一条）。
SCRIPT_ROOT = Path(__file__).resolve().parents[2]
if str(SCRIPT_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPT_ROOT))

ADMIN_PASSWORD = "AdminPassw0rd!2026"
ORIGIN = "http://localhost:5173"
RUNTIME_ID = "rt-def017r2-race"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Server:
    def __init__(self, app: Any) -> None:
        self.port = free_port()
        self.server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="critical")
        )
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def start(self) -> None:
        self.thread.start()
        deadline = time.time() + 20
        while not self.server.started and time.time() < deadline:
            time.sleep(0.05)

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


def reset_to_first_visit(app: Any) -> None:
    """把配置链打回「从未懒初始化」状态（等价于全新库首访）。"""
    from sqlalchemy import text

    with app.state.session_factory() as db:
        db.execute(text("DELETE FROM fa_canary_releases"))
        db.execute(
            text(
                "UPDATE fa_runtimes SET desired_version_id = NULL, applied_version_id = NULL, "
                "last_good_version_id = NULL, applied_config_json = NULL"
            )
        )
        db.execute(text("DELETE FROM fa_config_assignments"))
        db.execute(text("DELETE FROM fa_config_versions"))
        db.execute(text("DELETE FROM fa_config_templates"))
        db.commit()


def config_counts(app: Any) -> dict[str, int]:
    from sqlalchemy import func, select

    from console.db.models import ConfigTemplate, ConfigVersion

    with app.state.session_factory() as db:
        global_templates = db.scalar(
            select(func.count())
            .select_from(ConfigTemplate)
            .where(ConfigTemplate.scope_type == "global")
        )
        templates = db.scalar(select(func.count()).select_from(ConfigTemplate))
        versions = db.scalar(select(func.count()).select_from(ConfigVersion))
    return {
        "global_templates": int(global_templates or 0),
        "templates": int(templates or 0),
        "versions": int(versions or 0),
    }


def fire_concurrent(client: httpx.Client, paths: list[str]) -> list[dict[str, Any]]:
    """同时发出多条 GET（每条一个线程 + 同一个起跑线），与前端 onTabChange 同序。"""
    barrier = threading.Barrier(len(paths))
    results: list[dict[str, Any] | None] = [None] * len(paths)

    def worker(index: int, path: str) -> None:
        barrier.wait(timeout=10)
        try:
            response = client.get(path, timeout=30)
        except Exception as exc:  # noqa: BLE001 - 探针记录所有失败
            results[index] = {"path": path, "status": None, "transport_error": repr(exc)}
            return
        entry: dict[str, Any] = {
            "path": path,
            "status": response.status_code,
            "request_id": response.headers.get("x-request-id"),
        }
        try:
            payload = response.json()
        except Exception:  # noqa: BLE001
            payload = None
        if isinstance(payload, dict):
            data = payload.get("data")
            if isinstance(data, dict):
                entry["has_layers"] = "layers" in data
                entry["layer_count"] = len(data.get("layers") or [])
                if "changes" in data:
                    entry["change_count"] = len(data.get("changes") or {})
                if "sha256" in data:
                    entry["sha256"] = data["sha256"]
                if "body" in data:
                    entry["body_keys"] = sorted((data.get("body") or {}).keys())
            error = payload.get("error")
            if isinstance(error, dict):
                entry["error_code"] = error.get("code")
                entry["error_message"] = error.get("message")
            if payload.get("request_id"):
                entry["request_id"] = payload["request_id"]
        results[index] = entry

    threads = [
        threading.Thread(target=worker, args=(index, path), daemon=True)
        for index, path in enumerate(paths)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    return [item or {"path": "", "status": None, "missing": True} for item in results]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[2]))
    parser.add_argument("--rounds", type=int, default=100)
    parser.add_argument("--out", default="")
    parser.add_argument("--keep", action="store_true", help="保留临时库（调试用）")
    args = parser.parse_args()

    root = Path(args.root).resolve()
    sys.path.insert(0, str(root))

    from alembic import command
    from alembic.config import Config

    from console.config import Settings
    from console.db.bootstrap import bootstrap
    from console.db.models import Runtime
    from console.main import create_app

    workdir = Path(tempfile.mkdtemp(prefix="fa-def017r2-probe-"))
    (workdir / "backups").mkdir(parents=True, exist_ok=True)
    db_url = f"sqlite:///{workdir / 'console.db'}"
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "console" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "head")

    settings = Settings(
        env="probe",
        database_url=db_url,
        backup_dir=str(workdir / "backups"),
        session_secret="probe-secret-key-with-at-least-32-chars",
        session_ttl_seconds=3600,
        cookie_secure=False,
        allowed_origins=ORIGIN,
        login_rate_limit_window=60,
        login_rate_limit_max=20,
        bootstrap_admin_username="admin",
        bootstrap_admin_password=ADMIN_PASSWORD,
        db_fs_guard_enabled=False,
    )
    app = create_app(settings)
    now = "2026-01-01T00:00:00Z"
    with app.state.session_factory() as db:
        bootstrap(db, admin_username="admin", admin_password=ADMIN_PASSWORD)
        db.add(
            Runtime(
                id=RUNTIME_ID,
                node_id=None,
                name=RUNTIME_ID,
                status="online",
                runtime_version="0.1.0",
                protocol_version="1.0",
                capabilities_json="[]",
                created_at=now,
                updated_at=now,
            )
        )
        db.commit()

    effective_path = f"/api/v1/runtimes/{RUNTIME_ID}/config:effective"
    diff_path = f"/api/v1/runtimes/{RUNTIME_ID}/config:diff"

    report: dict[str, Any] = {
        "root": str(root),
        "rounds": args.rounds,
        "runtime_id": RUNTIME_ID,
        "db": str(workdir / "console.db"),
        "initial_counts": config_counts(app),
        "rounds_detail": [],
    }
    server = Server(app)
    server.start()
    try:
        with httpx.Client(base_url=server.url, timeout=30) as client:
            login = client.post(
                "/api/v1/auth/login",
                json={"username": "admin", "password": ADMIN_PASSWORD},
                headers={"Origin": ORIGIN},
            )
            report["login_status"] = login.status_code
            assert login.status_code == 200, login.text

            for index in range(args.rounds):
                # 第 1 轮用「真·全新库」，其余轮次把配置链打回首访状态（幂等初始化竞态的触发条件）
                if index > 0:
                    reset_to_first_visit(app)
                results = fire_concurrent(client, [diff_path, effective_path])
                entry = {
                    "round": index + 1,
                    "fresh_db": index == 0,
                    "results": results,
                }
                report["rounds_detail"].append(entry)
                statuses = [item.get("status") for item in results]
                if any(status != 200 for status in statuses):
                    print(f"round {index + 1}: statuses={statuses} {results}", flush=True)
                else:
                    print(f"round {index + 1}: statuses={statuses}", flush=True)

            # 首访修复后应只有一份全局模板/版本（幂等）
            report["final_counts"] = config_counts(app)
            # 串行重试（审查方报告的「重试 200」）
            report["serial_retry"] = [
                {"path": effective_path, "status": client.get(effective_path).status_code},
                {"path": diff_path, "status": client.get(diff_path).status_code},
            ]
    finally:
        server.stop()
        if not args.keep:
            shutil.rmtree(workdir, ignore_errors=True)

    rounds = report["rounds_detail"]
    failures = [
        {"round": item["round"], "results": item["results"]}
        for item in rounds
        if any(result.get("status") != 200 for result in item["results"])
    ]
    status_histogram: dict[str, int] = {}
    for item in rounds:
        for result in item["results"]:
            key = str(result.get("status"))
            status_histogram[key] = status_histogram.get(key, 0) + 1
    report["summary"] = {
        "rounds_total": len(rounds),
        "requests_total": len(rounds) * 2,
        "status_histogram": status_histogram,
        "rounds_with_failure": len(failures),
        "failures": failures[:20],
        "final_counts": report.get("final_counts"),
        "serial_retry": report.get("serial_retry"),
    }
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2), flush=True)

    if args.out:
        out_path = Path(args.out)
        if not out_path.is_absolute():
            out_path = root / out_path
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"wrote {out_path}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
