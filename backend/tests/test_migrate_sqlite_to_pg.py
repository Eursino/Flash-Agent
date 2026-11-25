"""SQLite → PostgreSQL 存量数据迁移工具（v1.1 W4-1 / 设计 §9.3 第 5 条）。

覆盖
----
1. 构造含「空串 JSON / BLOB 密文 / 自增 ID / 多版本配置」的 SQLite 库 → ``--dry-run``
   不写目标库；
2. 严格模式遇到空串 JSON **fail-closed**（设计 R3），``--allow-empty-json`` 放行并计数；
3. 正式迁移 → **7 项校验全绿**；Secret 密文与源库逐字节相等（工具不碰主密钥）；
4. **可证伪**：故意改源库 1 行 → ``--verify-only`` 必须红（且命中 content_fingerprint）；
5. ``--rollback`` 清空目标库但保留 schema（可再次迁移）；
6. ``--resume`` 幂等：中断后重跑不重复、不丢；重复 ``--resume`` 全部跳过。

这些用例都连**真实 PostgreSQL**（每个用例一个隔离 schema，结束 ``DROP SCHEMA CASCADE``），
所以标记 ``pg`` + ``pg_only``：SQLite 回归矩阵用 ``-m "not pg_only"`` 排除；
PG 全量矩阵（``FA_TEST_DB_DIALECT=postgres FA_TEST_PG_URL=...``）必须全绿。
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sqlite3
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from tests.conftest import ROOT, pg_url_for_schema

pytestmark = [pytest.mark.pg, pytest.mark.pg_only]

ADMIN_PASSWORD_HASH = "$argon2id$v=19$m=65536,t=3,p=4$testsalt$testhash"
NOW = "2026-11-01T00:00:00Z"
SECRET_ROWS = {
    "sec-1": (b"\x01\x02\x03" * 16, b"nonce-000001", 1),
    "sec-2": (bytes(range(32)), b"nonce-000002", 2),
}


def _load_tool() -> ModuleType:
    """``scripts/`` 不是包：按路径加载迁移工具模块（与 CLI 同一份代码）。"""
    spec = importlib.util.spec_from_file_location(
        "migrate_sqlite_to_pg", ROOT / "scripts" / "migrate_sqlite_to_pg.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclass(slots=True) 在 exec 期需要找到 cls.__module__（否则 AttributeError），
    # 因此必须先登记到 sys.modules 再执行模块体。
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


TOOL = _load_tool()


def _seed_sqlite(path: Path, *, empty_json: bool = True) -> dict[str, int]:
    """SQLite v1.0 形状源库 + 造数：8 张核心表 + metric_samples/audit_events。

    v1.1 W4-6 之后 Alembic 只产出 PostgreSQL DDL（SQLite 迁移分支已删除），因此源库
    改用**当前 ORM 元数据在 SQLite 上建表** —— 表/列形状与 v1.0 库一致（36 张 ``fa_*``
    表、JSON 列是 TEXT、密文列是 BLOB），这正是导入工具要面对的存量库形状。
    """
    import console.db.models  # noqa: F401  # 注册全部 fa_* 表
    from console.db.base import Base
    from sqlalchemy import create_engine

    url = f"sqlite:///{path}"
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    engine.dispose()
    # 源库必须「停在代码 head」（preflight: source_head_matches_code）；v1.0 库由
    # Alembic 在 SQLite 上 stamp 过，W4-6 后只能手工写入同一张元数据表。
    head = TOOL.code_alembic_head()
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA foreign_keys=ON")
    cur = connection.cursor()
    cur.execute(
        "CREATE TABLE IF NOT EXISTS alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)"
    )
    cur.execute("INSERT OR REPLACE INTO alembic_version (version_num) VALUES (?)", (head,))
    cur.executemany(
        "INSERT INTO fa_users (id, username, display_name, password_hash, status,"
        " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
        [
            ("u-1", "admin", "管理员", ADMIN_PASSWORD_HASH, "active", NOW, NOW),
            ("u-2", "viewer", "只读", ADMIN_PASSWORD_HASH, "active", NOW, NOW),
        ],
    )
    cur.executemany(
        "INSERT INTO fa_roles (id, code, name, permissions_json, created_at) VALUES (?,?,?,?,?)",
        [
            ("r-1", "admin", "管理员", '["*"]', NOW),
            ("r-2", "viewer", "只读", "[]", NOW),
        ],
    )
    cur.executemany(
        "INSERT INTO fa_user_roles (user_id, role_id, scope_type, scope_id) VALUES (?,?,?,?)",
        [("u-1", "r-1", "global", ""), ("u-2", "r-2", "global", "")],
    )
    cur.execute(
        "INSERT INTO fa_nodes (id, name, status, capabilities_json, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?)",
        ("n-1", "node-a", "online", '["docker"]', NOW, NOW),
    )
    cur.execute(
        "INSERT INTO fa_runtimes (id, node_id, name, status, capabilities_json,"
        " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
        ("rt-1", "n-1", "runtime-a", "online", '["llm"]', NOW, NOW),
    )
    cur.execute(
        "INSERT INTO fa_config_templates (id, name, scope_type, scope_id, body_json,"
        " created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
        ("tpl-1", "默认模板", "global", "", '{"model": {"name": "gpt-4o-mini"}}', "u-1", NOW, NOW),
    )
    for index, body in enumerate(
        (
            '{"model": {"name": "gpt-4o-mini", "temperature": 0.2}}',
            '{"model": {"name": "gpt-4o"}, "技能": ["a", "b"], "note": "中文"}',
        ),
        start=1,
    ):
        cur.execute(
            "INSERT INTO fa_config_versions (id, template_id, version_no, status, body_json,"
            " body_sha256, change_summary, created_by, created_at, published_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                f"cv-{index}",
                "tpl-1",
                index,
                "published",
                body,
                hashlib.sha256(body.encode()).hexdigest(),
                f"v{index}",
                "u-1",
                NOW,
                NOW,
            ),
        )
    cur.execute(
        'UPDATE fa_runtimes SET desired_version_id = ?, applied_version_id = ? WHERE id = ?',
        ("cv-2", "cv-1", "rt-1"),
    )
    if empty_json:
        # 空串 JSON 样本（设计 §5.4 / R3）：`applied_config_json` 无 CHECK，
        # v1.0 历史库里确实可能存在 ''（「没有已应用配置」的空串写法）。
        cur.execute("UPDATE fa_runtimes SET applied_config_json = '' WHERE id = 'rt-1'")
    cur.execute(
        "INSERT INTO fa_config_assignments (id, runtime_id, desired_version_id,"
        " applied_version_id, reconcile_status, updated_at) VALUES (?,?,?,?,?,?)",
        ("ca-1", "rt-1", "cv-2", "cv-1", "in_sync", NOW),
    )
    cur.executemany(
        "INSERT INTO fa_secrets (id, name, encrypted_value, nonce, key_version, algorithm,"
        " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
        [
            (secret_id, secret_id, cipher, nonce, key_version, "AES-256-GCM", NOW, NOW)
            for secret_id, (cipher, nonce, key_version) in SECRET_ROWS.items()
        ],
    )
    cur.execute(
        "INSERT INTO fa_profiles (id, name, slug, description, created_by, created_at,"
        " updated_at) VALUES (?,?,?,?,?,?,?)",
        ("p-1", "默认档案", "default", "", "u-1", NOW, NOW),
    )
    body = "# SOUL\n角色：迁移演练\nunicode 🚀 与换行\n"
    cur.execute(
        "INSERT INTO fa_profile_artifacts (id, profile_id, kind, path, version, sha256, body,"
        " created_by, created_at, status, published_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            "pa-1",
            "p-1",
            "SOUL",
            "",
            1,
            hashlib.sha256(body.encode()).hexdigest(),
            body,
            "u-1",
            NOW,
            "published",
            NOW,
        ),
    )
    cur.execute(
        "INSERT INTO fa_channels (id, name, channel_type, settings_json, secret_ref_id,"
        " created_at, updated_at, runtime_id) VALUES (?,?,?,?,?,?,?,?)",
        (
            "ch-1",
            "企业微信",
            "wecom",
            '{"corp_id": "ww123", "agent_id": 100001}',
            "sec-1",
            NOW,
            NOW,
            "rt-1",
        ),
    )
    cur.execute(
        "INSERT INTO fa_skills (id, name, display_name, description, risk_level, status,"
        " labels_json, owner_id, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        ("sk-1", "http-tool", "HTTP 工具", "", "read_only", "active", '["tool"]', "u-1", NOW, NOW),
    )
    cur.execute(
        "INSERT INTO fa_skill_versions (id, skill_id, version, status, manifest_sha256,"
        " file_count, total_bytes, created_by, created_at, published_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        ("skv-1", "sk-1", 1, "published", "a" * 64, 1, 20, "u-1", NOW, NOW),
    )
    cur.execute(
        "INSERT INTO fa_skill_files (id, skill_version_id, rel_path, sha256, body, size_bytes,"
        " content_kind) VALUES (?,?,?,?,?,?,?)",
        ("skf-1", "skv-1", "SKILL.md", "b" * 64, "# http-tool\n", 12, "doc"),
    )
    cur.executemany(
        "INSERT INTO fa_metric_samples (runtime_id, bucket_start, sample_count, model_calls_avg,"
        " success_count, error_count, created_at) VALUES (?,?,?,?,?,?,?)",
        [
            ("rt-1", f"2026-11-01T00:{index:02d}:00Z", index, index * 1.5, index, 0, NOW)
            for index in range(40)
        ],
    )
    cur.executemany(
        "INSERT INTO fa_audit_events (id, actor_id, actor_type, action, target_type, target_id,"
        " detail_json, outcome, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
        [
            (
                f"au-{index}",
                "u-1",
                "user",
                "test.action",
                "runtime",
                "rt-1",
                json.dumps({"index": index}),
                "success",
                f"2026-11-01T00:00:{index:02d}Z",
            )
            for index in range(10)
        ],
    )
    connection.commit()
    counts = {
        row[0]: int(cur.execute(f'SELECT COUNT(*) FROM "{row[0]}"').fetchone()[0])
        for row in cur.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'fa\\_%' ESCAPE '\\'"
        ).fetchall()
    }
    connection.close()
    return counts


def _run_tool(tmp_path: Path, source_url: str, target_url: str, *extra: str) -> dict[str, Any]:
    report_path = tmp_path / f"report_{hashlib.sha256('|'.join(extra).encode()).hexdigest()[:8]}.json"
    argv = ["--source", source_url, "--target", target_url, "--report", str(report_path), *extra]
    exit_code = TOOL.main(argv)
    payload: dict[str, Any] = {"exit_code": exit_code}
    if report_path.exists():
        payload["report"] = json.loads(report_path.read_text(encoding="utf-8"))
    return payload


def _verify_map(report: dict[str, Any]) -> dict[str, bool]:
    return {check["name"]: bool(check["passed"]) for check in report["verify"]["checks"]}


def _target_counts(target_url: str, tables: list[str]) -> dict[str, int]:
    from sqlalchemy.engine import make_url

    import psycopg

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
    if url.query.get("options"):
        kwargs["options"] = str(url.query["options"])
    counts: dict[str, int] = {}
    with psycopg.connect(**kwargs) as connection:
        with connection.cursor() as cur:
            for table in tables:
                cur.execute(f'SELECT COUNT(*) FROM "{table}"')
                counts[table] = int(cur.fetchone()[0])
    return counts


@pytest.fixture()
def source_url(tmp_path: Path) -> str:
    path = tmp_path / "flash_agent_console.db"
    _seed_sqlite(path)
    return f"sqlite:///{path}"


@pytest.fixture()
def target_url(pg_schema: str) -> str:
    return pg_url_for_schema(pg_schema)


def test_dry_run_writes_nothing(source_url: str, target_url: str, tmp_path: Path) -> None:
    """``--dry-run``：只做 preflight/计划；目标库保持空（不建表、不写行）。"""
    result = _run_tool(tmp_path, source_url, target_url, "--dry-run", "--allow-empty-json")
    assert result["exit_code"] == 0, result
    report = result["report"]
    assert report["mode"] == "dry-run"
    assert report["target"]["empty"] is True
    would_copy = report["dry_run"]["would_copy"]
    assert len(would_copy) == len(report["source"]["per_table_rows"]) == 36
    assert sum(entry["rows"] for entry in would_copy) == report["source"]["rows"]
    assert report["copy"] == {}


def test_strict_empty_json_is_fail_closed(source_url: str, target_url: str, tmp_path: Path) -> None:
    """空串 JSON 在严格模式下必须拒绝（设计 R3：非法值默认 fail-closed）。"""
    result = _run_tool(tmp_path, source_url, target_url)
    assert result["exit_code"] == 1, result
    report = result["report"]
    json_check = next(
        check for check in report["preflight"]["checks"] if check["check"] == "source_json_valid"
    )
    assert json_check["passed"] is False
    assert json_check["detail"]["empty_string_columns"]["fa_runtimes.applied_config_json"][
        "empty_string"
    ] == 1
    assert json_check["detail"]["policy"] == "strict"


def test_migrate_all_seven_checks_green(source_url: str, target_url: str, tmp_path: Path) -> None:
    """一次完整迁移 → 7 项校验全绿 + 密文无损 + 序列对齐 + 逐表行数一致。"""
    result = _run_tool(tmp_path, source_url, target_url, "--allow-empty-json", "--fresh")
    assert result["exit_code"] == 0, result
    report = result["report"]

    assert report["verify"]["required"] == list(TOOL.VERIFY_CHECKS)
    assert report["verify"]["passed"] == 7
    assert _verify_map(report) == {name: True for name in TOOL.VERIFY_CHECKS}

    tables = list(report["source"]["per_table_rows"])
    assert _target_counts(target_url, tables) == report["source"]["per_table_rows"]

    # Secret：只比密文 sha256（工具不 import 加解密、不读主密钥）
    secret_check = next(
        check for check in report["verify"]["checks"] if check["name"] == "secret_ciphertext"
    )
    assert secret_check["detail"]["rows"] == len(SECRET_ROWS)
    assert secret_check["detail"]["mismatches"] == []

    # 自增 ID：序列 nextval > max(id)，且新写入不会撞主键
    sequence = report["sequences"][0]
    assert sequence["table"] == "fa_metric_samples"
    assert sequence["max_id"] == 40
    assert sequence["nextval"] == 41

    # 空串 JSON 按 §5.4 兜底成对象并在 preflight 计数
    assert report["source"]["json_columns"]["fa_runtimes.applied_config_json"][
        "empty_string"
    ] == 1


def test_tampered_source_row_is_detected(source_url: str, target_url: str, tmp_path: Path) -> None:
    """可证伪：改源库 1 行 → verify 必须红，并指出命中的表与列。"""
    assert _run_tool(
        tmp_path, source_url, target_url, "--allow-empty-json", "--fresh"
    )["exit_code"] == 0

    path = Path(source_url.removeprefix("sqlite:///"))
    connection = sqlite3.connect(path)
    connection.execute(
        "UPDATE fa_channels SET settings_json = ? WHERE id = 'ch-1'",
        ('{"corp_id": "ww999", "agent_id": 100001}',),
    )
    connection.commit()
    connection.close()

    result = _run_tool(tmp_path, source_url, target_url, "--verify-only", "--allow-empty-json")
    assert result["exit_code"] == 1
    checks = _verify_map(result["report"])
    assert checks["content_fingerprint"] is False
    fingerprint = next(
        check
        for check in result["report"]["verify"]["checks"]
        if check["name"] == "content_fingerprint"
    )
    mismatched = [entry["table"] for entry in fingerprint["detail"]["mismatches"]]
    assert "fa_channels" in mismatched
    # 只有内容指纹红：行数/主键集合/外键/Alembic head 都不受影响
    assert sum(1 for passed in checks.values() if not passed) == 1


def test_rollback_and_resume_are_idempotent(
    source_url: str, target_url: str, tmp_path: Path
) -> None:
    """rollback 可重复使用 schema；中断 + resume 不重复、不丢行。"""
    first = _run_tool(tmp_path, source_url, target_url, "--allow-empty-json", "--fresh")
    assert first["exit_code"] == 0
    table_names = list(first["report"]["source"]["per_table_rows"])
    expected = first["report"]["source"]["per_table_rows"]

    # rollback：清空数据 + 删除迁移元数据表，schema/alembic head 保留
    rollback = _run_tool(tmp_path, source_url, target_url, "--rollback")
    assert rollback["exit_code"] == 0
    assert rollback["report"]["rollback"]["ok"] is True
    assert rollback["report"]["rollback"]["metadata_table_present"] is False
    assert set(_target_counts(target_url, table_names).values()) == {0}

    # 中断：前 5 张表已提交（单表事务），其余 0 行
    interrupted = _run_tool(
        tmp_path, source_url, target_url, "--allow-empty-json", "--fail-after", "5"
    )
    assert interrupted["exit_code"] == 3
    copied = [entry["table"] for entry in interrupted["report"]["copy"]["tables"]]
    assert len(copied) == 5
    partial = _target_counts(target_url, table_names)
    assert all(partial[table] == expected[table] for table in copied)
    assert all(partial[table] == 0 for table in table_names if table not in copied)

    # resume：跳过 5 张已完成表，最终行数与一次跑完全等
    resumed = _run_tool(tmp_path, source_url, target_url, "--allow-empty-json", "--resume")
    assert resumed["exit_code"] == 0
    assert len(resumed["report"]["copy"]["skipped_resumed"]) == 5
    assert _target_counts(target_url, table_names) == expected
    assert resumed["report"]["verify"]["passed"] == 7

    # 再 resume：全部跳过、行数不变（第二次幂等）
    again = _run_tool(tmp_path, source_url, target_url, "--allow-empty-json", "--resume")
    assert again["exit_code"] == 0
    assert again["report"]["copy"]["tables"] == []
    assert len(again["report"]["copy"]["skipped_resumed"]) == len(table_names)
    assert _target_counts(target_url, table_names) == expected


def test_fresh_refuses_non_empty_target(source_url: str, target_url: str, tmp_path: Path) -> None:
    """``--fresh`` 防误覆盖：目标库非空时拒绝。"""
    assert _run_tool(
        tmp_path, source_url, target_url, "--allow-empty-json", "--fresh"
    )["exit_code"] == 0
    second = _run_tool(tmp_path, source_url, target_url, "--allow-empty-json", "--fresh")
    assert second["exit_code"] == 1
    assert "--fresh 要求目标库为空" in second["report"]["error"]


def test_tool_never_reads_master_key() -> None:
    """静态纪律：迁移工具不 import 任何加解密/密钥模块，也不读 FA_SECRET_KEY。"""
    source = (ROOT / "scripts" / "migrate_sqlite_to_pg.py").read_text(encoding="utf-8")
    for forbidden in (
        "console.security.crypto",
        "console.security.secrets",
        "decrypt",
        "FA_SECRET_KEY",
        "MASTER_KEY",
    ):
        assert forbidden not in source, f"迁移工具不应出现 {forbidden}"


def test_env_guardrails() -> None:
    """合法性校验：源必须是 sqlite URL、目标必须是 postgresql+psycopg;报错不回显口令。"""
    with pytest.raises(TOOL.UsageError):
        TOOL.validate_target_url("sqlite:///x.db")
    with pytest.raises(TOOL.UsageError):
        TOOL.validate_target_url("postgresql://user:pass@host/db")
    with pytest.raises(TOOL.UsageError):
        TOOL.validate_target_url("")
    with pytest.raises(TOOL.UsageError):
        TOOL.sqlite_path_from_url("/not/a/url")
    redacted = TOOL.redact_url("postgresql+psycopg://user:s3cret@host:5432/db")
    assert "s3cret" not in redacted
