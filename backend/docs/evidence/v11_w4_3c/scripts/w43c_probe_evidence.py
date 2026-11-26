"""W4-3c 证据探针：A-3（% 插值 → 泄漏）与 A-1/A-2（等锁超时 / 释放日志真实性）前后对照。

输出 ``w43c_evidence.json``：每条结论都是**布尔断言**，不打印任何口令原文。

用法：
    python w43c_probe_evidence.py <fixed_tree> <baseline_tree> <out_json>
环境：FA_TEST_PG_URL（必填）
"""

from __future__ import annotations

import json
import os
import select
import subprocess
import sys
import time
import uuid
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

ADMIN_URL = os.environ["FA_TEST_PG_URL"]
PY = sys.executable
RUNNER = Path(__file__).with_name("w43c_runner.py")
LOCK_KEY = 0x46414D4947524154

engine = create_engine(ADMIN_URL, future=True)


def _admin_password() -> str:
    return make_url(ADMIN_URL).password or ""


def _schema_dsn(schema: str, extra_options: str = "") -> str:
    options = f"-csearch_path={schema}"
    if extra_options:
        options += f" {extra_options}"
    return make_url(ADMIN_URL).update_query_dict(
        {"options": options, "sslmode": "disable"}
    ).render_as_string(hide_password=False)


def _create_schema() -> str:
    name = "w43c_" + uuid.uuid4().hex[:10]
    with engine.begin() as conn:
        conn.exec_driver_sql(f'CREATE SCHEMA "{name}"')
    return name


def _drop_schema(name: str) -> None:
    with engine.begin() as conn:
        conn.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{name}" CASCADE')


def _fa_tables(schema: str) -> int:
    with engine.connect() as conn:
        return int(
            conn.execute(
                text(
                    "SELECT count(*) FROM information_schema.tables "
                    "WHERE table_schema = :s AND table_name LIKE 'fa_%'"
                ),
                {"s": schema},
            ).scalar_one()
        )


def _runner(tree: str, mode: str, dsn: str, password: str, schema: str) -> dict:
    proc = subprocess.run(
        [PY, str(RUNNER), tree, mode, dsn, password, schema],
        capture_output=True,
        text=True,
        timeout=300,
        env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"},
    )
    line = (proc.stdout or "").strip().splitlines()
    if not line:
        return {"parse_error": True, "stderr_tail": (proc.stderr or "")[-300:]}
    try:
        return json.loads(line[-1])
    except json.JSONDecodeError:
        return {"parse_error": True, "raw_tail": (proc.stdout or "")[-300:]}


def case_a3(tree: str, label: str) -> dict:
    """A-3：演练脚本 / e2e harness 用「含 % 的 DSN」迁移。"""
    out: dict[str, dict] = {}
    for mode in ("drill", "harness"):
        schema = _create_schema()
        try:
            dsn = _schema_dsn(schema)
            assert "%" in dsn
            res = _runner(tree, mode, dsn, _admin_password(), schema)
            res["fa_tables"] = _fa_tables(schema)
            out[mode] = res
        finally:
            _drop_schema(schema)
    return {"tree": tree, "label": label, "cases": out}


def _spawn_migrate(tree: str, dsn: str) -> subprocess.Popen:
    return subprocess.Popen(
        [
            PY,
            str(Path(tree) / "scripts" / "migrate_and_bootstrap.py"),
            "--database-url",
            dsn,
            "--admin-username",
            "admin",
            "--admin-password",
            "W43c-ev-" + uuid.uuid4().hex,
        ],
        cwd=tree,
        env={
            **{k: v for k, v in os.environ.items() if k != "PYTHONPATH"},
            "FA_ALLOW_INSECURE_PG": "1",
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _hold_lock():
    raw = engine.raw_connection()
    cur = raw.cursor()
    cur.execute("SELECT pg_advisory_lock(%s)", (LOCK_KEY,))
    return raw, cur


def case_a2(tree: str, label: str) -> dict:
    """A-2：持锁者不释放 → 等待方是否**静默** hang（5s 内零输出且仍存活）。"""
    schema = _create_schema()
    dsn = _schema_dsn(schema)
    raw, cur = _hold_lock()
    proc = _spawn_migrate(tree, dsn)
    try:
        deadline = time.time() + 5
        out_chunks: list[str] = []
        while time.time() < deadline:
            ready, _, _ = select.select([proc.stdout], [], [], 0.2)
            if ready:
                line = proc.stdout.readline()
                if line:
                    out_chunks.append(line)
        stdout_so_far = "".join(out_chunks)
        result = {
            "tree": tree,
            "label": label,
            "still_running_after_5s": proc.poll() is None,
            "output_within_5s": stdout_so_far.strip(),
            "silent_hang": proc.poll() is None and not stdout_so_far.strip(),
            "has_wait_log": "开始获取迁移锁" in stdout_so_far,
        }
    finally:
        proc.kill()
        proc.wait(timeout=30)
        cur.execute("SELECT pg_advisory_unlock(%s)", (LOCK_KEY,))
        cur.close()
        raw.close()
        _drop_schema(schema)
    return result


def case_a1(tree: str, label: str) -> dict:
    """A-1：取锁失败（statement_timeout 打断）时是否**谎报**「已释放迁移锁」。"""
    schema = _create_schema()
    dsn = _schema_dsn(schema, "-cstatement_timeout=500")
    raw, cur = _hold_lock()
    try:
        proc = _spawn_migrate(tree, dsn)
        stdout, stderr = proc.communicate(timeout=120)
        result = {
            "tree": tree,
            "label": label,
            "returncode": proc.returncode,
            "claims_release": "已释放迁移锁" in stdout,
            "claims_acquire": "已取得迁移锁" in stdout,
            "has_wait_log": "开始获取迁移锁" in stdout,
            "has_timeout_diagnosis": "等待迁移锁超时" in stderr,
            "stdout_tail": stdout.strip()[-400:],
            "stderr_tail": stderr.strip()[-400:],
            "fa_tables": _fa_tables(schema),
        }
    finally:
        cur.execute("SELECT pg_advisory_unlock(%s)", (LOCK_KEY,))
        cur.close()
        raw.close()
        _drop_schema(schema)
    return result


def main() -> int:
    fixed, baseline, out_path = sys.argv[1], sys.argv[2], sys.argv[3]
    report = {
        "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "a3": {"baseline": case_a3(baseline, "baseline@aa84b5c"), "fixed": case_a3(fixed, "fixed")},
        "a2": {"baseline": case_a2(baseline, "baseline@aa84b5c"), "fixed": case_a2(fixed, "fixed")},
        "a1": {"baseline": case_a1(baseline, "baseline@aa84b5c"), "fixed": case_a1(fixed, "fixed")},
    }
    Path(out_path).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    summary = {
        "a3_baseline_errors": {
            m: (v.get("error_type"), v.get("error_is_interpolation"), v.get("error_contains_password"))
            for m, v in report["a3"]["baseline"]["cases"].items()
        },
        "a3_fixed_ok": {m: (v.get("ok"), v.get("fa_tables")) for m, v in report["a3"]["fixed"]["cases"].items()},
        "a2_baseline_silent_hang": report["a2"]["baseline"]["silent_hang"],
        "a2_fixed_has_wait_log": report["a2"]["fixed"]["has_wait_log"],
        "a2_fixed_silent_hang": report["a2"]["fixed"]["silent_hang"],
        "a1_baseline_claims_release": report["a1"]["baseline"]["claims_release"],
        "a1_fixed_claims_release": report["a1"]["fixed"]["claims_release"],
        "a1_fixed_has_timeout_diagnosis": report["a1"]["fixed"]["has_timeout_diagnosis"],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
