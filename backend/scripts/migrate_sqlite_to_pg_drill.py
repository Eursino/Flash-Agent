"""SQLite → PostgreSQL 迁移演练（v1.1 W4-1 证据脚本，可重复执行）。

做什么
------
1. 构造**样本 SQLite 库**（Alembic 建表到 head + 造数）：users/roles/nodes/runtimes/
   config_templates/config_versions/config_assignments/secrets/provider_presets/profiles/
   profile_artifacts/channels/skills/…/metric_samples(1200 行)/audit_events(300 行)；
   刻意包含：空串 JSON（§5.4 兜底）、unicode、嵌套 JSON、BLOB 密文、多版本配置、自增 ID。
2. 在 PG 上建一个**一次性临时库**（演练结束 DROP），按设计 §7 的阶段跑
   ``scripts/migrate_sqlite_to_pg.py``：
   - ``--dry-run`` 不写库；
   - 严格模式遇到空串 JSON → **必须失败**（R3 fail-closed）；
   - ``--allow-empty-json`` 正式迁移 → 7 项校验全绿；
   - 故意改源库 1 行 → ``--verify-only`` **必须抓出**（可证伪）；还原后重新全绿；
   - ``--rollback`` → 目标库清空、schema 保留；
   - ``--fail-after 5`` 模拟中断 → ``--resume`` 续传 → 行数与一次跑完全等（幂等）；
   - 再次 ``--resume`` → 全部跳过、行数不变（不重复）。
3. 独立复核（不经工具）：``fa_secrets`` 密文/随机数字节与源库逐字节相等。
4. 输出 JSON 报告（默认 ``docs/evidence/v11_w4_1/drill_report.json``），任一场景不符合预期 → 退出码 1。

用法
----
    python scripts/migrate_sqlite_to_pg_drill.py \
        --pg-url "$FA_TEST_PG_URL" \
        --workdir /tmp/fa-w4-drill \
        --report docs/evidence/v11_w4_1/drill_report.json

``--pg-url`` 需要 **createdb 权限**（演练期间新建/删除临时库，绝不触碰生产库）。
口径与 ``scripts/backup_restore_drill.py``（W3-4）一致：临时库 + 演练后清理。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shared.protocols.urls import redact_url, redact_urls  # noqa: E402

TOOL = ROOT / "scripts" / "migrate_sqlite_to_pg.py"
DEFAULT_REPORT = ROOT / "docs" / "evidence" / "v11_w4_1" / "drill_report.json"

#: 演练库里的行数（metric_samples 超过默认 batch_size 的一半，覆盖分批 INSERT + 序列对齐）。
METRIC_ROWS = 1200
AUDIT_ROWS = 300


def utc_now() -> str:
    import datetime as _dt

    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ts(offset_seconds: int = 0) -> str:
    import datetime as _dt

    base = _dt.datetime(2026, 11, 1, tzinfo=_dt.timezone.utc)
    return (base + _dt.timedelta(seconds=offset_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class _SampleWriter:
    """把 ``exec_driver_sql`` 包成 ``execute/executemany`` 的最小门面。

    演练样本库的建库/篡改一律走 SQLAlchemy（不直接用 sqlite3 驱动），与
    ``console/db/`` 的方言收敛口径一致；返回值是 SQLAlchemy 的结果对象，
    ``fetchone/fetchall`` 语义不变。
    """

    def __init__(self, connection: Any) -> None:
        self._connection = connection

    def execute(self, sql: str, params: Sequence[Any] = ()) -> Any:
        if params:
            return self._connection.exec_driver_sql(sql, tuple(params))
        return self._connection.exec_driver_sql(sql)

    def executemany(self, sql: str, rows: Sequence[Sequence[Any]]) -> Any:
        return self._connection.exec_driver_sql(sql, [tuple(row) for row in rows])


def sample_engine(path: Path):
    from sqlalchemy import create_engine

    return create_engine(f"sqlite:///{path}")


def sample_connection(path: Path):
    """打开样本库的写连接（返回 ``(engine, connection, writer)``，由调用方 commit）。"""
    engine = sample_engine(path)
    connection = engine.connect()
    return engine, connection, _SampleWriter(connection)


# ---------------------------------------------------------------------------
# PG 临时库
# ---------------------------------------------------------------------------


def pg_admin_connect(pg_url: str):
    import psycopg
    from sqlalchemy.engine import make_url

    url = make_url(pg_url)
    kwargs: dict[str, Any] = {
        "host": url.host,
        "port": url.port,
        "user": url.username,
        "password": url.password,
        "dbname": "postgres",
        "connect_timeout": 10,
    }
    sslmode = url.query.get("sslmode")
    if sslmode:
        kwargs["sslmode"] = str(sslmode)
    connection = psycopg.connect(**kwargs)
    connection.autocommit = True
    return connection


def create_database(pg_url: str, name: str, created: list[str]) -> str:
    from sqlalchemy.engine import make_url

    admin = pg_admin_connect(pg_url)
    try:
        with admin.cursor() as cur:
            cur.execute(f'CREATE DATABASE "{name}"')
        created.append(name)
    finally:
        admin.close()
    return make_url(pg_url).set(database=name).render_as_string(hide_password=False)


def drop_database(pg_url: str, name: str) -> None:
    admin = pg_admin_connect(pg_url)
    try:
        with admin.cursor() as cur:
            cur.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    finally:
        admin.close()


# ---------------------------------------------------------------------------
# 样本 SQLite 库
# ---------------------------------------------------------------------------


def build_sample_sqlite(path: Path) -> dict[str, Any]:
    """Alembic 建表到 head + 造数；返回源库事实（行数/密文 sha 等）。"""
    from alembic import command

    sys.path.insert(0, str(ROOT / "scripts"))
    from migrate_and_bootstrap import alembic_config  # noqa: PLC0415

    if path.exists():
        path.unlink()
    url = f"sqlite:///{path}"
    command.upgrade(alembic_config(url), "head")

    secrets_fixture = {
        "sec-provider-openai": {
            "encrypted_value": os.urandom(48),
            "nonce": os.urandom(12),
            "key_version": 1,
        },
        "sec-channel-wecom": {
            "encrypted_value": os.urandom(48),
            "nonce": os.urandom(12),
            "key_version": 2,
        },
        "sec-mcp-token": {
            "encrypted_value": os.urandom(32),
            "nonce": os.urandom(12),
            "key_version": 1,
        },
    }
    bodies = {
        "SOUL": "# SOUL\n角色：FlashAgent 控制台助手\n包含 emoji 🚀 与换行\n",
        "AGENTS": "## AGENTS\n- 逐字保留：缩进两个空格\n  - 子项\n",
    }

    engine, connection, cur = sample_connection(path)
    now = ts()

    # users / roles / user_roles（含一条空串 permissions_json：§5.4 兜底样本）
    cur.executemany(
        'INSERT INTO fa_users (id, username, display_name, password_hash, status,'
        " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
        [
            ("u-admin", "admin", "管理员", "$argon2id$v=19$m=65536,t=3,p=4$abc$def", "active",
             now, now),
            ("u-viewer", "viewer", "只读用户", "$argon2id$v=19$m=65536,t=3,p=4$ghi$jkl", "active",
             now, now),
            ("u-ops", "ops", "运维", "$argon2id$v=19$m=65536,t=3,p=4$mno$pqr", "locked",
             now, now),
        ],
    )
    cur.executemany(
        "INSERT INTO fa_roles (id, code, name, permissions_json, created_at) VALUES (?,?,?,?,?)",
        [
            ("r-admin", "admin", "管理员", '["*"]', now),
            ("r-viewer", "viewer", "只读", '["audit:read","config:read"]', now),
            ("r-legacy", "legacy", "历史角色", "[]", now),
        ],
    )
    cur.executemany(
        "INSERT INTO fa_user_roles (user_id, role_id, scope_type, scope_id) VALUES (?,?,?,?)",
        [
            ("u-admin", "r-admin", "global", ""),
            ("u-viewer", "r-viewer", "global", ""),
            ("u-ops", "r-legacy", "global", ""),
        ],
    )

    # nodes / runtimes
    cur.executemany(
        "INSERT INTO fa_nodes (id, name, host_label, status, version, protocol_version,"
        " capabilities_json, last_seen_at, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        [
            ("n-1", "node-a", "host-a", "online", "1.0.0", "1", '["docker","gpu"]',
             now, now, now),
            ("n-2", "node-b", "host-b", "degraded", "1.0.0", "1", "[]", now, now, now),
        ],
    )
    cur.executemany(
        "INSERT INTO fa_runtimes (id, node_id, name, status, runtime_version, protocol_version,"
        " capabilities_json, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
        [
            ("rt-1", "n-1", "runtime-a", "online", "1.0.0", "1", '["llm","tools"]', now, now),
            ("rt-2", "n-2", "runtime-b", "degraded", "1.0.0", "1", '["llm"]', now, now),
        ],
    )

    # config templates / versions（多版本 + 未发布草稿）
    cur.execute(
        "INSERT INTO fa_config_templates (id, name, scope_type, scope_id, schema_version,"
        " body_json, created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (
            "tpl-1",
            "默认模板",
            "global",
            "",
            "1.0",
            '{"model": {"name": "gpt-4o-mini"}, "limits": {"max_tokens": 4096}, "beta": true}',
            "u-admin",
            now,
            now,
        ),
    )
    version_bodies = [
        '{"model": {"name": "gpt-4o-mini", "temperature": 0.2}}',
        '{"model": {"name": "gpt-4o", "temperature": 0.1, "note": "中文键值"}, "技能": ["a"]}',
        '{"model": {"name": "claude-sonnet"}, "limits": {"max_tokens": 8192}}',
    ]
    for index, body in enumerate(version_bodies, start=1):
        cur.execute(
            "INSERT INTO fa_config_versions (id, template_id, version_no, status, schema_version,"
            " body_json, body_sha256, change_summary, created_by, created_at, published_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                f"cv-{index}",
                "tpl-1",
                index,
                "published" if index < 3 else "validated",
                "1.0",
                body,
                sha256_text(body),
                f"第 {index} 版",
                "u-admin",
                now,
                now if index < 3 else None,
            ),
        )
    cur.execute(
        'UPDATE fa_runtimes SET desired_version_id = ?, applied_version_id = ?,'
        " last_good_version_id = ? WHERE id = ?",
        ("cv-3", "cv-2", "cv-1", "rt-1"),
    )
    # 空串 JSON 样本（设计 §5.4 / R3）：`fa_runtimes.applied_config_json` 无 CHECK，
    # v1.0 历史库里确实可能出现 ''（「没有已应用配置」的空串写法）。严格模式必须拒绝，
    # `--allow-empty-json` 兜底成 '{}' 并计入 preflight 报告。
    cur.execute(
        'UPDATE fa_runtimes SET applied_config_json = \'\' WHERE id = ?', ("rt-2",)
    )
    cur.executemany(
        "INSERT INTO fa_config_assignments (id, runtime_id, desired_version_id,"
        " applied_version_id, last_good_version_id, reconcile_status, updated_at)"
        " VALUES (?,?,?,?,?,?,?)",
        [
            ("ca-1", "rt-1", "cv-3", "cv-2", "cv-1", "drift", now),
            ("ca-2", "rt-2", "cv-3", None, None, "pending", now),
        ],
    )

    # secrets（BLOB 密文，不可解密；演练只比字节）
    cur.executemany(
        "INSERT INTO fa_secrets (id, name, encrypted_value, nonce, key_version, algorithm,"
        " rotated_at, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
        [
            (
                secret_id,
                secret_id.removeprefix("sec-"),
                payload["encrypted_value"],
                payload["nonce"],
                payload["key_version"],
                "AES-256-GCM",
                None if payload["key_version"] == 1 else now,
                now,
                now,
            )
            for secret_id, payload in secrets_fixture.items()
        ],
    )
    cur.execute(
        "INSERT INTO fa_provider_presets (id, name, base_url, model_id, provider_kind,"
        " options_json, secret_ref_id, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (
            "pp-1",
            "openai",
            "https://api.openai.com/v1",
            "gpt-4o-mini",
            "openai_compatible",
            '{"timeout_s": 30, "retries": 2}',
            "sec-provider-openai",
            now,
            now,
        ),
    )

    # profiles + artifacts（body 逐字保留 + sha256 一致性）
    cur.executemany(
        "INSERT INTO fa_profiles (id, name, slug, description, created_by, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?)",
        [
            ("p-1", "默认档案", "default", "默认 profile", "u-admin", now, now),
            ("p-2", "运维档案", "ops", "", "u-ops", now, now),
        ],
    )
    artifact_rows = []
    for profile_id, kind, body in (
        ("p-1", "SOUL", bodies["SOUL"]),
        ("p-1", "AGENTS", bodies["AGENTS"]),
        ("p-2", "SOUL", "# SOUL ops\n"),
    ):
        artifact_rows.append(
            (
                f"pa-{profile_id}-{kind}",
                profile_id,
                kind,
                "",
                1,
                sha256_text(body),
                body,
                "u-admin",
                now,
            )
        )
    cur.executemany(
        "INSERT INTO fa_profile_artifacts (id, profile_id, kind, path, version, sha256, body,"
        " created_by, created_at, status, published_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        [row + ("published", now) for row in artifact_rows],
    )

    # channels（settings_json 对象 + secret 引用）
    cur.executemany(
        "INSERT INTO fa_channels (id, name, channel_type, settings_json, secret_ref_id,"
        " created_at, updated_at, runtime_id) VALUES (?,?,?,?,?,?,?,?)",
        [
            (
                "ch-wecom",
                "企业微信",
                "wecom",
                '{"corp_id": "ww123", "agent_id": 100001, "tls": false}',
                "sec-channel-wecom",
                now,
                now,
                "rt-1",
            ),
            ("ch-web", "Web 通道", "web", "{}", None, now, now, None),
        ],
    )

    # skills 线（labels_json 数组 / 版本 / 文件 / 依赖 / 绑定 / 快照）
    cur.executemany(
        "INSERT INTO fa_skills (id, name, display_name, description, risk_level, status,"
        " labels_json, owner_id, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        [
            ("sk-1", "http-tool", "HTTP 工具", "调用外部 HTTP", "business_write", "active",
             '["network","tool"]', "u-admin", now, now),
            ("sk-2", "doc-reader", "文档读取", "只读文档", "read_only", "active", "[]", "u-admin",
             now, now),
        ],
    )
    cur.executemany(
        "INSERT INTO fa_skill_versions (id, skill_id, version, status, entry_rel_path,"
        " manifest_sha256, file_count, total_bytes, changelog, created_by, created_at,"
        " published_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            ("skv-1", "sk-1", 1, "published", "SKILL.md", "a" * 64, 2, 120, "首版", "u-admin",
             now, now),
            ("skv-2", "sk-2", 1, "draft", "SKILL.md", "b" * 64, 1, 40, "", "u-admin", now, None),
        ],
    )
    cur.executemany(
        "INSERT INTO fa_skill_files (id, skill_version_id, rel_path, sha256, body, size_bytes,"
        " content_kind) VALUES (?,?,?,?,?,?,?)",
        [
            ("skf-1", "skv-1", "SKILL.md", sha256_text("# http-tool\n"), "# http-tool\n", 12,
             "doc"),
            ("skf-2", "skv-1", "scripts/run.py", sha256_text("print('ok')\n"), "print('ok')\n", 12,
             "script"),
            ("skf-3", "skv-2", "SKILL.md", sha256_text("# doc-reader\n"), "# doc-reader\n", 13,
             "doc"),
        ],
    )
    cur.execute(
        "INSERT INTO fa_skill_dependencies (id, skill_version_id, depends_on_skill_id,"
        " version_constraint, optional) VALUES (?,?,?,?,?)",
        ("skd-1", "skv-1", "sk-2", ">=1.0", 1),
    )
    cur.executemany(
        "INSERT INTO fa_skill_bindings (id, profile_id, skill_id, version_policy,"
        " pinned_version_id, priority, enabled, created_by, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        [
            ("skb-1", "p-1", "sk-1", "pinned", "skv-1", 100, 1, "u-admin", now, now),
            ("skb-2", "p-2", "sk-2", "follow_published", None, 200, 0, "u-ops", now, now),
        ],
    )
    cur.executemany(
        "INSERT INTO fa_config_skill_snapshots (config_version_id, skill_id, skill_version_id,"
        " manifest_sha256, resolved_at) VALUES (?,?,?,?,?)",
        [
            ("cv-2", "sk-1", "skv-1", "a" * 64, now),
            ("cv-3", "sk-2", "skv-2", "b" * 64, now),
        ],
    )

    # metric_samples（自增 ID + 浮点 + 分批写入）
    metric_rows = [
        (
            "rt-1" if index % 2 == 0 else "rt-2",
            ts(index * 60),
            index % 17,
            index % 900,
            index % 1200,
            index % 2400,
            round(index * 1.5, 3),
            index,
            index % 5,
            ts(index * 60),
        )
        for index in range(METRIC_ROWS)
    ]
    cur.executemany(
        "INSERT INTO fa_metric_samples (runtime_id, bucket_start, sample_count, ttft_p95_ms,"
        " ttfv_p95_ms, total_p95_ms, model_calls_avg, success_count, error_count, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        metric_rows,
    )

    # audit_events（条数 + 最早/最晚时间；detail_json 对象）
    audit_rows = [
        (
            f"au-{index}",
            "u-admin" if index % 3 else None,
            "user" if index % 3 else "system",
            f"drill.action.{index % 7}",
            "runtime",
            "rt-1",
            f"req-{index:05d}",
            "10.0.0.1",
            None,
            None,
            json.dumps({"index": index, "path": f"/api/v1/x/{index}", "ok": index % 2 == 0}),
            "success",
            ts(index),
        )
        for index in range(AUDIT_ROWS)
    ]
    cur.executemany(
        "INSERT INTO fa_audit_events (id, actor_id, actor_type, action, target_type, target_id,"
        " request_id, ip_address, before_sha256, after_sha256, detail_json, outcome, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        audit_rows,
    )
    connection.commit()

    facts: dict[str, Any] = {}
    for (table,) in cur.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'fa\\_%' ESCAPE '\\'"
        " ORDER BY name"
    ).fetchall():
        facts[table] = int(cur.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
    secrets_index = {
        row[0]: hashlib.sha256(bytes(row[1]) + b"\x00" + bytes(row[2])).hexdigest()
        for row in cur.execute("SELECT id, encrypted_value, nonce FROM fa_secrets").fetchall()
    }
    empty_json = cur.execute(
        "SELECT COUNT(*) FROM fa_runtimes WHERE applied_config_json = ''"
    ).fetchone()[0]
    connection.close()
    engine.dispose()

    return {
        "path": str(path),
        "size_bytes": path.stat().st_size,
        "rows": facts,
        "total_rows": sum(facts.values()),
        "non_empty_tables": sum(1 for value in facts.values() if value),
        "secrets_sha256": secrets_index,
        "empty_string_json_rows": int(empty_json),
        "artifact_bodies_sha256": {
            kind: sha256_text(body) for kind, body in bodies.items()
        },
    }


# ---------------------------------------------------------------------------
# 场景执行
# ---------------------------------------------------------------------------


class Scenario:
    def __init__(self, report: dict[str, Any]) -> None:
        self.report = report
        self.checks: list[dict[str, Any]] = report["checks"]
        self.passed = True

    def check(self, name: str, passed: bool, detail: Any = None) -> None:
        ok = bool(passed)
        self.passed = self.passed and ok
        self.checks.append({"check": name, "passed": ok, "detail": detail})
        print(f"[{'PASS' if ok else 'FAIL'}] {name}", flush=True)
        if not ok and detail is not None:
            print(f"        detail: {json.dumps(detail, ensure_ascii=False)[:800]}", flush=True)


def run_tool(
    source: str,
    target: str,
    *extra: str,
    report_path: Path | None = None,
    timeout: int = 600,
) -> dict[str, Any]:
    command = [sys.executable, str(TOOL), "--source", source, "--target", target, *extra]
    if report_path is not None:
        command += ["--report", str(report_path)]
    started = time.monotonic()
    completed = subprocess.run(  # noqa: S603 - 固定 argv，无 shell
        command, capture_output=True, text=True, timeout=timeout, cwd=str(ROOT)
    )
    payload: dict[str, Any] = {
        "argv_tail": [
            "--source", redact_url(source), "--target", redact_url(target), *extra
        ],
        "exit_code": completed.returncode,
        "seconds": round(time.monotonic() - started, 3),
        "stdout_tail": redact_urls(completed.stdout[-4000:]),
        "stderr_tail": redact_urls(completed.stderr[-4000:]),
    }
    if report_path is not None and report_path.exists():
        try:
            payload["tool_report"] = json.loads(report_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            payload["tool_report"] = None
    return payload


def verify_checks(tool_report: dict[str, Any]) -> dict[str, bool]:
    """工具报告（``--report`` 的 JSON 本体）→ {校验名: 是否通过}。"""
    verify = (tool_report or {}).get("verify") or {}
    return {check["name"]: bool(check["passed"]) for check in verify.get("checks", [])}


def verify_all_green(tool_report: dict[str, Any]) -> bool:
    checks = verify_checks(tool_report)
    return len(checks) == 7 and all(checks.values())


def target_row_counts(target_url: str, tables: Sequence[str]) -> dict[str, int]:
    import psycopg
    from sqlalchemy.engine import make_url

    url = make_url(target_url)
    kwargs: dict[str, Any] = {
        "host": url.host,
        "port": url.port,
        "user": url.username,
        "password": url.password,
        "dbname": url.database,
    }
    if url.query.get("sslmode"):
        kwargs["sslmode"] = str(url.query["sslmode"])
    counts: dict[str, int] = {}
    with psycopg.connect(**kwargs) as connection:
        with connection.cursor() as cur:
            cur.execute(
                "SELECT table_name FROM information_schema.tables"
                " WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
            )
            present = {row[0] for row in cur.fetchall()}
            for table in tables:
                if table not in present:
                    counts[table] = -1
                    continue
                cur.execute(f'SELECT COUNT(*) FROM "{table}"')
                counts[table] = int(cur.fetchone()[0])
    return counts


def read_secret_digests(target_url: str) -> dict[str, str]:
    import psycopg
    from sqlalchemy.engine import make_url

    url = make_url(target_url)
    kwargs: dict[str, Any] = {
        "host": url.host,
        "port": url.port,
        "user": url.username,
        "password": url.password,
        "dbname": url.database,
    }
    if url.query.get("sslmode"):
        kwargs["sslmode"] = str(url.query["sslmode"])
    digests: dict[str, str] = {}
    with psycopg.connect(**kwargs) as connection:
        with connection.cursor() as cur:
            cur.execute("SELECT id, encrypted_value, nonce FROM fa_secrets")
            for secret_id, cipher, nonce in cur.fetchall():
                digests[secret_id] = hashlib.sha256(
                    bytes(cipher) + b"\x00" + bytes(nonce)
                ).hexdigest()
    return digests


def scenario_sequence(
    scenario: Scenario,
    source_url: str,
    target_url: str,
    source_path: Path,
    workdir: Path,
    facts: dict[str, Any],
) -> None:
    tables = list(facts["rows"])
    artifacts = workdir / "reports"
    artifacts.mkdir(parents=True, exist_ok=True)

    # ---- S1 dry-run：不写库 ----
    run = run_tool(
        source_url,
        target_url,
        "--dry-run",
        "--allow-empty-json",
        report_path=artifacts / "s1_dryrun.json",
    )
    scenario.report["scenarios"]["s1_dry_run"] = run
    dry = run.get("tool_report") or {}
    scenario.check("S1 dry-run 退出码 0", run["exit_code"] == 0, run.get("stderr_tail"))
    scenario.check(
        "S1 dry-run 报告 36 张表 / 与源库行数一致",
        len((dry.get("dry_run") or {}).get("would_copy", [])) == len(tables)
        and sum(entry["rows"] for entry in (dry.get("dry_run") or {}).get("would_copy", []))
        == facts["total_rows"],
        {"tables": len(tables), "rows": facts["total_rows"]},
    )
    scenario.check(
        "S1 dry-run 未在目标库建表",
        (dry.get("target") or {}).get("empty") is True,
        (dry.get("target") or {}),
    )

    # ---- S2 严格模式：空串 JSON fail-closed（R3） ----
    run = run_tool(source_url, target_url, report_path=artifacts / "s2_strict.json")
    scenario.report["scenarios"]["s2_strict_empty_json"] = run
    strict = run.get("tool_report") or {}
    json_check = next(
        (
            check
            for check in (strict.get("preflight") or {}).get("checks", [])
            if check["check"] == "source_json_valid"
        ),
        {},
    )
    scenario.check("S2 严格模式遇空串 JSON 必须失败（退出码 1）", run["exit_code"] == 1,
                   run.get("stdout_tail"))
    scenario.check("S2 失败原因是 source_json_valid 而非其他", json_check.get("passed") is False,
                   json_check)

    # ---- S3 正式迁移（--allow-empty-json --fresh） ----
    run = run_tool(
        source_url,
        target_url,
        "--allow-empty-json",
        "--fresh",
        report_path=artifacts / "s3_migrate.json",
    )
    scenario.report["scenarios"]["s3_migrate"] = run
    report = run.get("tool_report") or {}
    checks = verify_checks(report)
    scenario.check("S3 迁移退出码 0", run["exit_code"] == 0, run.get("stderr_tail"))
    scenario.check(
        "S3 7 项校验全绿",
        len(checks) == 7 and all(checks.values()),
        checks,
    )
    scenario.check(
        "S3 copy 覆盖全部表且总行数与源库一致",
        (report.get("copy") or {}).get("rows") == facts["total_rows"],
        {
            "copied_rows": (report.get("copy") or {}).get("rows"),
            "source_rows": facts["total_rows"],
        },
    )
    empty_json_columns = (report.get("source", {}).get("json_columns") or {})
    scenario.check(
        "S3 空串 JSON 按 §5.4 兜底并计入 preflight 报告",
        facts["empty_string_json_rows"] > 0
        and (empty_json_columns.get("fa_runtimes.applied_config_json") or {}).get(
            "empty_string"
        )
        == facts["empty_string_json_rows"],
        empty_json_columns.get("fa_runtimes.applied_config_json"),
    )
    sequences = report.get("sequences") or []
    scenario.check(
        "S3 sequences 对齐 fa_metric_samples.id（nextval > max(id)）",
        bool(sequences)
        and all(entry["nextval"] > int(entry["max_id"] or 0) for entry in sequences),
        sequences,
    )
    counts_after_migrate = target_row_counts(target_url, tables)
    scenario.check(
        "S3 逐表行数与源库一致（独立复核，不经工具）",
        counts_after_migrate == facts["rows"],
        {
            "mismatch": {
                table: (facts["rows"][table], counts_after_migrate.get(table))
                for table in tables
                if facts["rows"][table] != counts_after_migrate.get(table)
            }
        },
    )

    # ---- S4 密文逐字节无损（独立复核） ----
    digests = read_secret_digests(target_url)
    scenario.check(
        "S4 Secret 密文/随机数字节与源库完全相同（主密钥未参与）",
        digests == facts["secrets_sha256"],
        {"source": facts["secrets_sha256"], "target": digests},
    )

    # ---- S5 verify-only 复核 ----
    run = run_tool(
        source_url,
        target_url,
        "--verify-only",
        "--allow-empty-json",
        report_path=artifacts / "s5_verify_only.json",
    )
    scenario.report["scenarios"]["s5_verify_only"] = run
    scenario.check(
        "S5 --verify-only 退出码 0 且 7 项全绿",
        run["exit_code"] == 0 and verify_all_green(run.get("tool_report") or {}),
        verify_checks(run.get("tool_report") or {}),
    )

    # ---- S6 可证伪：改源库 1 行 → verify 必须抓出 ----
    tampered_value = '{"corp_id": "ww999", "agent_id": 100001, "tls": true}'
    original_value = '{"corp_id": "ww123", "agent_id": 100001, "tls": false}'
    tamper_engine, tamper_conn, tamper_cur = sample_connection(source_path)
    tamper_cur.execute(
        "UPDATE fa_channels SET settings_json = ? WHERE id = 'ch-wecom'", (tampered_value,)
    )
    tamper_conn.commit()
    tamper_conn.close()
    tamper_engine.dispose()
    run = run_tool(
        source_url,
        target_url,
        "--verify-only",
        "--allow-empty-json",
        report_path=artifacts / "s6_tampered.json",
    )
    scenario.report["scenarios"]["s6_tampered_source"] = run
    tampered_checks = verify_checks(run.get("tool_report") or {})
    fingerprint_check = next(
        (
            check
            for check in (run.get("tool_report") or {}).get("verify", {}).get("checks", [])
            if check["name"] == "content_fingerprint"
        ),
        {},
    )
    mismatch_tables = [
        entry.get("table") for entry in (fingerprint_check.get("detail") or {}).get("mismatches", [])
    ]
    scenario.check("S6 改源库 1 行后 verify 失败（退出码 1）", run["exit_code"] == 1,
                   run.get("stdout_tail"))
    scenario.check(
        "S6 报错项是 content_fingerprint 且命中 fa_channels",
        tampered_checks.get("content_fingerprint") is False and "fa_channels" in mismatch_tables,
        {"content_fingerprint": tampered_checks.get("content_fingerprint"),
         "tables": mismatch_tables},
    )
    tamper_engine, tamper_conn, tamper_cur = sample_connection(source_path)
    tamper_cur.execute(
        "UPDATE fa_channels SET settings_json = ? WHERE id = 'ch-wecom'", (original_value,)
    )
    tamper_conn.commit()
    tamper_conn.close()
    tamper_engine.dispose()
    run = run_tool(
        source_url,
        target_url,
        "--verify-only",
        "--allow-empty-json",
        report_path=artifacts / "s6_restored.json",
    )
    scenario.report["scenarios"]["s6_restored"] = run
    scenario.check("S6 还原后 verify 重新 7 项全绿", run["exit_code"] == 0
                   and verify_all_green(run.get("tool_report") or {}),
                   verify_checks(run.get("tool_report") or {}))

    # ---- S7 rollback 还原 ----
    # W4-1 R1 MINOR-3：--rollback 必须显式 --yes（清空 36 张表的破坏性操作）。
    run = run_tool(
        source_url,
        target_url,
        "--rollback",
        "--yes",
        report_path=artifacts / "s7_rollback.json",
    )
    scenario.report["scenarios"]["s7_rollback"] = run
    rollback = (run.get("tool_report") or {}).get("rollback") or {}
    counts_after_rollback = target_row_counts(target_url, tables)
    scenario.check("S7 --rollback 退出码 0", run["exit_code"] == 0, run.get("stderr_tail"))
    scenario.check(
        "S7 回退后逐表 0 行、元数据表已删除、schema/alembic head 保留",
        all(value == 0 for value in counts_after_rollback.values())
        and rollback.get("metadata_table_present") is False
        and rollback.get("alembic_head") == (report.get("code_head")),
        {"counts": {k: v for k, v in counts_after_rollback.items() if v},
         "rollback": {k: rollback.get(k) for k in ("metadata_table_present", "alembic_head")}},
    )

    # ---- S8 中断 + resume 幂等 ----
    run = run_tool(
        source_url,
        target_url,
        "--allow-empty-json",
        "--fail-after",
        "5",
        report_path=artifacts / "s8_interrupted.json",
    )
    scenario.report["scenarios"]["s8_interrupted"] = run
    interrupted_report = run.get("tool_report") or {}
    copied_tables = [
        entry["table"] for entry in (interrupted_report.get("copy") or {}).get("tables", [])
    ]
    partial = target_row_counts(target_url, tables)
    scenario.check("S8 故障注入退出码 3（模拟中断）", run["exit_code"] == 3, run.get("stdout_tail"))
    scenario.check(
        "S8 中断时只有已提交的 5 张表落库（单表事务：已提交表完整、其余 0 行）",
        len(copied_tables) == 5
        and all(partial[table] == facts["rows"][table] for table in copied_tables)
        and all(partial[table] == 0 for table in tables if table not in copied_tables),
        {
            "copied": {table: partial[table] for table in copied_tables},
            "zero_tables": len([t for t in tables if t not in copied_tables]),
            "non_zero_unexpected": {
                table: partial[table]
                for table in tables
                if table not in copied_tables and partial[table] != 0
            },
        },
    )
    run = run_tool(
        source_url,
        target_url,
        "--allow-empty-json",
        "--resume",
        report_path=artifacts / "s8_resume.json",
    )
    scenario.report["scenarios"]["s8_resume"] = run
    resumed_report = run.get("tool_report") or {}
    resumed_checks = verify_checks(resumed_report)
    skipped = resumed_report.get("copy", {}).get("skipped_resumed", [])
    counts_resumed = target_row_counts(target_url, tables)
    scenario.check("S8 --resume 退出码 0", run["exit_code"] == 0, run.get("stderr_tail"))
    scenario.check(
        "S8 resume 跳过已完成 5 张表（幂等：不重复搬运）",
        len(skipped) == 5,
        [entry.get("table") for entry in skipped],
    )
    scenario.check(
        "S8 resume 后逐表行数与一次跑完完全一致（不丢不重）",
        counts_resumed == facts["rows"],
        {
            "mismatch": {
                table: (facts["rows"][table], counts_resumed.get(table))
                for table in tables
                if facts["rows"][table] != counts_resumed.get(table)
            }
        },
    )
    scenario.check("S8 resume 后 7 项校验全绿",
                   resumed_checks and all(resumed_checks.values()), resumed_checks)

    # ---- S9 再次 resume：全部跳过、行数不变（第二次幂等） ----
    run = run_tool(
        source_url,
        target_url,
        "--allow-empty-json",
        "--resume",
        report_path=artifacts / "s9_resume_again.json",
    )
    scenario.report["scenarios"]["s9_resume_again"] = run
    again_report = run.get("tool_report") or {}
    counts_again = target_row_counts(target_url, tables)
    scenario.check(
        "S9 重复 --resume 全部跳过（copy 表数 0）且行数不变",
        run["exit_code"] == 0
        and len(again_report.get("copy", {}).get("tables", [])) == 0
        and len(again_report.get("copy", {}).get("skipped_resumed", [])) == len(tables)
        and counts_again == facts["rows"],
        {
            "copied": len(again_report.get("copy", {}).get("tables", [])),
            "skipped": len(again_report.get("copy", {}).get("skipped_resumed", [])),
        },
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SQLite → PostgreSQL 迁移演练（W4-1）")
    parser.add_argument(
        "--pg-url",
        default=(os.environ.get("FA_TEST_PG_URL") or "").strip(),
        help="PG 管理 DSN（需 createdb 权限；默认 FA_TEST_PG_URL）",
    )
    parser.add_argument("--workdir", default="", help="演练工作目录（默认临时目录）")
    parser.add_argument("--report", default=str(DEFAULT_REPORT), help="JSON 报告输出路径")
    parser.add_argument("--keep-database", action="store_true", help="保留演练临时库（排障用）")
    args = parser.parse_args(argv)

    if not args.pg_url:
        print("需要 --pg-url（或 FA_TEST_PG_URL）：演练要新建/删除临时库", file=sys.stderr)
        return 2

    workdir = Path(
        args.workdir or (Path(os.environ.get("TMPDIR", "/tmp")) / f"fa-w4-drill-{os.getpid()}")
    )
    workdir.mkdir(parents=True, exist_ok=True)
    source_path = workdir / "flash_agent_console.db"

    tag = uuid.uuid4().hex[:10]
    database = f"fa_w4_drill_{tag}"
    created: list[str] = []
    report: dict[str, Any] = {
        "tool": "migrate_sqlite_to_pg_drill",
        "version": "v1.1-w4-1",
        "started_at": utc_now(),
        "workdir": str(workdir),
        "source_url": redact_url(f"sqlite:///{source_path}"),
        "target_url": redact_url(args.pg_url),
        "target_database": database,
        "checks": [],
        "scenarios": {},
    }
    scenario = Scenario(report)
    target_url = ""
    try:
        facts = build_sample_sqlite(source_path)
        report["sample"] = {key: value for key, value in facts.items() if key != "rows"}
        report["sample"]["per_table_rows"] = facts["rows"]
        scenario.check(
            "样本 SQLite 库构造完成（含 8 张核心业务表 + metric_samples/audit_events）",
            facts["total_rows"] > METRIC_ROWS + AUDIT_ROWS
            and all(
                facts["rows"][table] > 0
                for table in (
                    "fa_users",
                    "fa_runtimes",
                    "fa_channels",
                    "fa_profiles",
                    "fa_skills",
                    "fa_config_versions",
                    "fa_secrets",
                    "fa_audit_events",
                )
            ),
            {"total_rows": facts["total_rows"], "non_empty_tables": facts["non_empty_tables"]},
        )

        target_url = create_database(args.pg_url, database, created)
        report["target_database"] = database
        scenario.check("临时 PG 库创建成功（演练后 DROP）", True, {"database": database})

        scenario_sequence(
            scenario,
            f"sqlite:///{source_path}",
            target_url,
            source_path,
            workdir,
            facts,
        )
    except Exception as exc:  # noqa: BLE001 - 演练失败要把原因写进报告
        message = redact_urls(f"{type(exc).__name__}: {exc}")
        report["error"] = message
        print(f"[drill] ERROR {message}", file=sys.stderr, flush=True)
        scenario.passed = False
    finally:
        if not args.keep_database:
            for name in created:
                try:
                    drop_database(args.pg_url, name)
                except Exception as exc:  # noqa: BLE001 - 清理失败只记录
                    report.setdefault("cleanup_errors", []).append(
                        redact_urls(f"{name}: {type(exc).__name__}: {exc}")
                    )
        report["dropped_databases"] = [] if args.keep_database else list(created)

    report["finished_at"] = utc_now()
    report["ok"] = scenario.passed
    report["passed"] = sum(1 for check in report["checks"] if check["passed"])
    report["failed"] = sum(1 for check in report["checks"] if not check["passed"])
    path = Path(args.report)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str) + "\n",
                    encoding="utf-8")
    print(f"[report] {path}")
    print(
        f"[summary] ok={report['ok']} passed={report['passed']} failed={report['failed']} "
        f"source_rows={report.get('sample', {}).get('total_rows')}"
    )
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
