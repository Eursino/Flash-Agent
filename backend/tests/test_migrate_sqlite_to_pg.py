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
import shutil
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


def _pg_kwargs(target_url: str) -> dict[str, Any]:
    """PG 连接关键字（测试侧直连只用于核对目标库结果）。"""
    from sqlalchemy.engine import make_url

    url = make_url(target_url)
    kwargs: dict[str, Any] = {
        "host": url.host,
        "port": url.port,
        "user": url.username,
        "password": url.password,
        "dbname": url.database,
    }
    for key in ("sslmode", "options"):
        if url.query.get(key):
            kwargs[key] = str(url.query[key])
    return kwargs


def _target_counts(target_url: str, tables: list[str]) -> dict[str, int]:
    import psycopg

    counts: dict[str, int] = {}
    with psycopg.connect(**_pg_kwargs(target_url)) as connection:
        with connection.cursor() as cur:
            for table in tables:
                cur.execute(f'SELECT COUNT(*) FROM "{table}"')
                counts[table] = int(cur.fetchone()[0])
    return counts


def _target_usernames(target_url: str) -> list[str]:
    """目标库 ``fa_users.username``（证明 WAL 里已提交的行确实落了地）。"""
    import psycopg

    with psycopg.connect(**_pg_kwargs(target_url)) as connection:
        with connection.cursor() as cur:
            cur.execute("SELECT username FROM fa_users ORDER BY username")
            return [str(row[0]) for row in cur.fetchall()]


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
    # （W4-1 R1 MINOR-3：破坏性操作必须显式 --yes）
    rollback = _run_tool(tmp_path, source_url, target_url, "--rollback", "--yes")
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
        TOOL.validate_target_url("postgresql://user:xyzzy123@host/db")
    with pytest.raises(TOOL.UsageError):
        TOOL.validate_target_url("")
    with pytest.raises(TOOL.UsageError):
        TOOL.sqlite_path_from_url("/not/a/url")
    redacted = TOOL.redact_url("postgresql+psycopg://user:xyzzy123@host:5432/db")
    assert "xyzzy123" not in redacted


# ---------------------------------------------------------------------------
# W4-6 R1 fix
#   MAJOR-1（G7 逃生通道）：--upgrade-source 用冻结链把**真实 v1.0 源库**升到 head
#   m-1（假绿灯）：--dry-run 与正式迁移用同一套 schema-gap 判定
# ---------------------------------------------------------------------------

BASELINE_SQL = ROOT / "docs" / "sqlite_legacy" / "v1_0_baseline.sql"
BASELINE_TABLE_COUNT = 25


def _seed_v1_0_baseline(path: Path, *, stamp_head: str | None = None) -> None:
    """用归档的 v1.0 DDL（``docs/sqlite_legacy/v1_0_baseline.sql``）造存量库。

    这是**真实 v1.0 形状**（25 表、无 v1.1 新增列、无 ``alembic_version``），
    不是 ORM 按 head 建出来的"已经到 head"的夹具 —— 后者正是 R1 指出的覆盖漏洞。
    """
    connection = sqlite3.connect(path)
    try:
        connection.executescript(BASELINE_SQL.read_text(encoding="utf-8"))
        cur = connection.cursor()
        cur.execute(
            "INSERT INTO fa_users (id, username, display_name, password_hash, status,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            ("u-1", "admin", "管理员", ADMIN_PASSWORD_HASH, "active", NOW, NOW),
        )
        cur.execute(
            "INSERT INTO fa_roles (id, code, name, permissions_json, created_at)"
            " VALUES (?,?,?,?,?)",
            ("r-1", "admin", "管理员", '["*"]', NOW),
        )
        cur.execute(
            "INSERT INTO fa_user_roles (user_id, role_id, scope_type, scope_id)"
            " VALUES (?,?,?,?)",
            ("u-1", "r-1", "global", ""),
        )
        cur.execute(
            "INSERT INTO fa_nodes (id, name, host_label, status, version, protocol_version,"
            " capabilities_json, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ("n-1", "node-a", "", "online", "1.0.0", "1.0", '["docker"]', NOW, NOW),
        )
        cur.execute(
            "INSERT INTO fa_config_templates (id, name, scope_type, scope_id, schema_version,"
            " body_json, created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ("tpl-1", "默认模板", "global", "", "1.0", '{"model": {"name": "gpt-4o-mini"}}',
             "u-1", NOW, NOW),
        )
        body_json = '{"model": {"name": "gpt-4o-mini"}}'
        cur.execute(
            "INSERT INTO fa_config_versions (id, template_id, version_no, status,"
            " schema_version, body_json, body_sha256, change_summary, created_by,"
            " created_at, published_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                "cv-1",
                "tpl-1",
                1,
                "published",
                "1.0",
                body_json,
                hashlib.sha256(body_json.encode()).hexdigest(),
                "v1",
                "u-1",
                NOW,
                NOW,
            ),
        )
        cur.execute(
            "INSERT INTO fa_runtimes (id, node_id, name, status, runtime_version,"
            " protocol_version, capabilities_json, desired_version_id,"
            " applied_version_id, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("rt-1", "n-1", "runtime-a", "online", "1.0.0", "1.0", '["llm"]',
             "cv-1", "cv-1", NOW, NOW),
        )
        cur.execute(
            "INSERT INTO fa_config_assignments (id, runtime_id, desired_version_id,"
            " applied_version_id, reconcile_status, updated_at) VALUES (?,?,?,?,?,?)",
            ("ca-1", "rt-1", "cv-1", "cv-1", "in_sync", NOW),
        )
        cur.execute(
            "INSERT INTO fa_profiles (id, name, slug, description, created_by,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            ("p-1", "默认档案", "default", "", "u-1", NOW, NOW),
        )
        artifact_body = "# SOUL\n角色：v1.0 存量演练\n"
        cur.execute(
            "INSERT INTO fa_profile_artifacts (id, profile_id, kind, path, version, sha256,"
            " body, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                "pa-1",
                "p-1",
                "SOUL",
                "",
                1,
                hashlib.sha256(artifact_body.encode()).hexdigest(),
                artifact_body,
                "u-1",
                NOW,
            ),
        )
        cur.executemany(
            "INSERT INTO fa_metric_samples (runtime_id, bucket_start, sample_count,"
            " model_calls_avg, success_count, error_count, created_at)"
            " VALUES (?,?,?,?,?,?,?)",
            [("rt-1", f"2026-11-01T00:0{index}:00Z", index, index * 1.5, index, 0, NOW)
             for index in (0, 1)],
        )
        cur.executemany(
            "INSERT INTO fa_audit_events (id, actor_id, actor_type, action, target_type,"
            " target_id, detail_json, outcome, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            [
                (f"au-{index}", "u-1", "user", "test.action", "runtime", "rt-1",
                 json.dumps({"index": index}), "success", f"2026-11-01T00:00:0{index}Z")
                for index in (0, 1)
            ],
        )
        if stamp_head is not None:
            # 存量库被手工/半途 stamp 到 head（R1 形态 B）：schema 仍是 v1.0 形状。
            cur.execute(
                "CREATE TABLE IF NOT EXISTS alembic_version"
                " (version_num VARCHAR(32) NOT NULL PRIMARY KEY)"
            )
            cur.execute("INSERT INTO alembic_version (version_num) VALUES (?)", (stamp_head,))
        connection.commit()
    finally:
        connection.close()


def _fa_tables(path: Path) -> list[str]:
    connection = sqlite3.connect(path)
    try:
        return sorted(
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
                " AND name LIKE 'fa\\_%' ESCAPE '\\'"
            )
        )
    finally:
        connection.close()


def _alembic_version(path: Path) -> str | None:
    connection = sqlite3.connect(path)
    try:
        row = connection.execute("SELECT version_num FROM alembic_version").fetchone()
        return str(row[0]) if row else None
    except sqlite3.OperationalError:
        return None
    finally:
        connection.close()


def _user_version(path: Path) -> int:
    connection = sqlite3.connect(path)
    try:
        return int(connection.execute("PRAGMA user_version").fetchone()[0])
    finally:
        connection.close()


def _run_upgrade_source(
    tmp_path: Path, source_url: str, destination: Path, *extra: str
) -> dict[str, Any]:
    report_path = tmp_path / "upgrade_source_report.json"
    argv = [
        "--source",
        source_url,
        "--upgrade-source",
        "--upgrade-destination",
        str(destination),
        "--report",
        str(report_path),
        *extra,
    ]
    exit_code = TOOL.main(argv)
    payload: dict[str, Any] = {"exit_code": exit_code}
    if report_path.exists():
        payload["report"] = json.loads(report_path.read_text(encoding="utf-8"))
        report_path.unlink()
    return payload


def test_upgrade_source_upgrades_real_v1_0_copy_then_migrates_green(
    tmp_path: Path, target_url: str
) -> None:
    """MAJOR-1 端到端：真实 v1.0 源库 → --upgrade-source（只写副本）→ migrate → verify 7/7。"""
    source_path = tmp_path / "flash_agent_console.db"
    _seed_v1_0_baseline(source_path)
    before_hash = hashlib.sha256(source_path.read_bytes()).hexdigest()
    before_stat = source_path.stat()
    assert len(_fa_tables(source_path)) == BASELINE_TABLE_COUNT
    assert _alembic_version(source_path) is None

    destination = tmp_path / "flash_agent_console.upgraded.db"
    result = _run_upgrade_source(tmp_path, f"sqlite:///{source_path}", destination)
    assert result["exit_code"] == 0, result
    report = result["report"]
    upgrade = report["upgrade_source"]

    revisions = TOOL.frozen_upgrade_manifest()["revisions"]
    assert report["mode"] == "upgrade-source"
    assert upgrade["source_head"] is None
    assert [entry["revision"] for entry in upgrade["revisions_applied"]] == [
        entry["revision"] for entry in revisions
    ]
    assert upgrade["destination_head"] == TOOL.code_alembic_head() == report["frozen_head"]

    # 原库**逐字节未变**（sha256 + mtime），表数/mime 都还是 v1.0 形状
    assert upgrade["source_unchanged"] is True
    assert hashlib.sha256(source_path.read_bytes()).hexdigest() == before_hash
    assert source_path.stat().st_mtime_ns == before_stat.st_mtime_ns
    assert len(_fa_tables(source_path)) == BASELINE_TABLE_COUNT
    assert _alembic_version(source_path) is None

    # 副本升到 head：表数 = 计划 schema、alembic head、user_version 跟随 head
    assert sorted(_fa_tables(destination)) == sorted(TOOL.PlannedSchema().tables())
    assert _alembic_version(destination) == TOOL.code_alembic_head()
    assert _user_version(destination) == int(TOOL.code_alembic_head()[:4])

    # 冻结链回填/默认值按迁移语义生效（存量行不丢语义）
    connection = sqlite3.connect(destination)
    try:
        assert connection.execute(
            "SELECT status FROM fa_profile_artifacts WHERE id = 'pa-1'"
        ).fetchone()[0] == "published"  # 0005 回填
        assert connection.execute(
            "SELECT health_components_json FROM fa_runtimes WHERE id = 'rt-1'"
        ).fetchone()[0] == "{}"  # 0010 DEFAULT
        assert connection.execute(
            "SELECT apply_attempts FROM fa_config_assignments WHERE id = 'ca-1'"
        ).fetchone()[0] == 0  # 0010 DEFAULT
        assert connection.execute("SELECT COUNT(*) FROM fa_users").fetchone()[0] == 1
    finally:
        connection.close()

    # 副本可 dry-run（同一套 gap 判定：不再假绿灯）
    dry = _run_tool(tmp_path, f"sqlite:///{destination}", target_url, "--dry-run")
    assert dry["exit_code"] == 0, dry

    # 正式迁移 + 7 项校验
    migrated = _run_tool(tmp_path, f"sqlite:///{destination}", target_url, "--fresh")
    assert migrated["exit_code"] == 0, migrated
    assert migrated["report"]["verify"]["passed"] == 7
    assert _verify_map(migrated["report"]) == {name: True for name in TOOL.VERIFY_CHECKS}


def test_upgrade_source_refuses_overwrite_and_same_file(tmp_path: Path) -> None:
    """只允许写新副本：目标已存在或与源库同文件 → 退出码 2，绝不覆盖。"""
    source_path = tmp_path / "flash_agent_console.db"
    _seed_v1_0_baseline(source_path)
    existing = tmp_path / "already_there.db"
    existing.write_bytes(b"do-not-touch")

    overwrite = _run_upgrade_source(tmp_path, f"sqlite:///{source_path}", existing)
    assert overwrite["exit_code"] == 2
    assert existing.read_bytes() == b"do-not-touch"

    same_file = _run_upgrade_source(tmp_path, f"sqlite:///{source_path}", source_path)
    assert same_file["exit_code"] == 2
    assert _alembic_version(source_path) is None


@pytest.mark.parametrize("extra", [("--dry-run",), ("--target", "postgresql+psycopg://u:p@h/db")])
def test_upgrade_source_rejects_incompatible_options(tmp_path: Path, extra: tuple[str, ...]) -> None:
    """--upgrade-source 是离线动作：不连目标库、不与其他模式组合。"""
    source_path = tmp_path / "flash_agent_console.db"
    _seed_v1_0_baseline(source_path)
    result = _run_upgrade_source(
        tmp_path, f"sqlite:///{source_path}", tmp_path / "out.db", *extra
    )
    assert result["exit_code"] == 2
    assert not (tmp_path / "out.db").exists()


def test_dry_run_schema_gap_matches_formal_migrate(tmp_path: Path, target_url: str) -> None:
    """m-1：同一源库上 dry-run 与正式迁移的 schema-gap 判定必须一致（不再假绿灯）。

    R1 形态 B：v1.0 基线 + 手工 stamp 到 head —— 旧实现 dry-run ``exit 0``、
    正式迁移 ``exit 1``；修复后两者都 exit 1 且列出同一批缺列。
    """
    stale = tmp_path / "stale_stamped.db"
    _seed_v1_0_baseline(stale, stamp_head=TOOL.code_alembic_head())

    dry = _run_tool(tmp_path, f"sqlite:///{stale}", target_url, "--dry-run")
    formal = _run_tool(tmp_path, f"sqlite:///{stale}", target_url, "--fresh")
    assert dry["exit_code"] == 1, dry
    assert formal["exit_code"] == 1, formal

    for result in (dry, formal):
        gaps = result["report"]["preflight"]["schema_gaps"]
        gap_tables = {gap["table"] for gap in gaps}
        assert {"fa_config_versions", "fa_runtimes", "fa_profile_artifacts"} <= gap_tables
        assert "schema 不一致" in result["report"]["error"]
    assert dry["report"]["preflight"]["schema_gaps"] == formal["report"]["preflight"][
        "schema_gaps"
    ]


# ---------------------------------------------------------------------------
# W4-6 R2 fix
#   M-1（数据完整性）：源库 WAL 未 checkpoint → 静默迁移陈旧快照、verify 假绿
#   m-1：--upgrade-source 对「stamp 到 head 但 schema 仍 v1.0」的源库给 PASS
#   m-2：v1.0 JSON 形状违反 v1.1 CHECK 的存量行在 copy 阶段裸 psycopg 异常中断
# ---------------------------------------------------------------------------


def _checkpoint_sqlite(path: Path) -> None:
    """把测试自造写入的 WAL 合并回主库（迁移工具要求 ``-wal`` 为空才动源库）。"""
    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.commit()
    finally:
        connection.close()


def test_live_wal_source_fails_closed_then_migrates_every_committed_row(
    tmp_path: Path, target_url: str
) -> None:
    """M-1：``-wal`` 未 checkpoint 时三条入口都必须 fail-closed，checkpoint 后必须全量。

    复刻 R2 §6 M-1 探针：v1.0 源库在 WAL 模式下提交 1 行后**保持连接不关闭**
    （``-wal`` 非空）。旧实现的 ``--upgrade-source`` exit 0（副本缺该行），直接
    ``migrate`` 还 ``exit 0`` + verify 7/7 绿、PG 里没有 ``u-wal`` —— 静默丢行。
    """
    source_path = tmp_path / "flash_agent_console.db"
    _seed_v1_0_baseline(source_path)
    wal = Path(f"{source_path}-wal")
    assert not wal.exists() or wal.stat().st_size == 0

    writer = sqlite3.connect(source_path)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        # 关掉自动 checkpoint：模拟「console 还在跑」时 WAL 里攒着已提交帧
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(
            "INSERT INTO fa_users (id, username, display_name, password_hash, status,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            ("u-wal", "u-wal", "WAL 行", ADMIN_PASSWORD_HASH, "active", NOW, NOW),
        )
        writer.commit()
        assert wal.stat().st_size > 0, "本用例需要非空 -wal（未 checkpoint 的已提交帧）"

        # ① 正式迁移：不允许以陈旧快照「成功」
        migrate = _run_tool(tmp_path, f"sqlite:///{source_path}", target_url, "--fresh")
        assert migrate["exit_code"] == 1, migrate
        error = migrate["report"]["error"]
        assert "-wal" in error and "wal_checkpoint(TRUNCATE)" in error, error
        assert migrate["report"]["verify"] == {}  # 根本没走到 verify（禁止假绿）

        # ② dry-run 同样不许假绿
        dry = _run_tool(tmp_path, f"sqlite:///{source_path}", target_url, "--dry-run")
        assert dry["exit_code"] == 1, dry
        assert "wal_checkpoint(TRUNCATE)" in dry["report"]["error"]

        # ③ --upgrade-source 在复制之前就 fail-closed，且不留下半成品副本
        destination = tmp_path / "wal_source.upgraded.db"
        upgrade = _run_upgrade_source(tmp_path, f"sqlite:///{source_path}", destination)
        assert upgrade["exit_code"] == 1, upgrade
        assert "wal_checkpoint(TRUNCATE)" in upgrade["report"]["error"]
        assert not destination.exists()
    finally:
        writer.close()  # 关闭写连接（源库不再有活跃 writer）

    # 运维动作（工具文案要求的那一步）：独立连接上执行 TRUNCATE checkpoint
    _checkpoint_sqlite(source_path)

    assert not wal.exists() or wal.stat().st_size == 0
    # 原库未被工具改写（只读约束仍成立）
    assert _alembic_version(source_path) is None

    # ④ checkpoint 之后：同一份源库必须**全量**迁入（含 u-wal），verify 真绿
    destination = tmp_path / "wal_source.upgraded.db"
    upgrade = _run_upgrade_source(tmp_path, f"sqlite:///{source_path}", destination)
    assert upgrade["exit_code"] == 0, upgrade
    assert upgrade["report"]["source_wal"]["wal_bytes"] == 0
    assert upgrade["report"]["upgrade_source"]["schema_gaps"] == []

    migrated = _run_tool(tmp_path, f"sqlite:///{destination}", target_url, "--fresh")
    assert migrated["exit_code"] == 0, migrated
    assert migrated["report"]["verify"]["passed"] == 7
    assert _target_usernames(target_url) == ["admin", "u-wal"]


def test_upgrade_source_rejects_head_stamp_with_stale_v1_0_schema(tmp_path: Path) -> None:
    """m-1：stamp 到 head 但 schema 仍 v1.0 的源库 → ``--upgrade-source`` 必须红。

    旧实现只看 ``destination_head == frozen_head``：0 revision 跳过 → ``[PASS]``、
    exit 0（表=25 只是打印出来），到下一条 migrate 才失败。
    """
    stale = tmp_path / "stamped_head_v1_0.db"
    _seed_v1_0_baseline(stale, stamp_head=TOOL.code_alembic_head())
    destination = tmp_path / "stamped.upgraded.db"

    result = _run_upgrade_source(tmp_path, f"sqlite:///{stale}", destination)
    assert result["exit_code"] == 1, result
    error = result["report"]["error"]
    assert "PlannedSchema" in error and "alembic_version" in error, error

    upgrade = result["report"]["upgrade_source"]
    assert upgrade["destination_head"] == TOOL.code_alembic_head()  # head 确实在 head
    assert upgrade["revisions_applied"] == []  # 0 revision（旧实现的 PASS 路径）
    assert upgrade["schema_verified_against"] == "PlannedSchema"
    assert upgrade["source_unchanged"] is True

    gaps = upgrade["schema_gaps"]
    assert gaps, upgrade
    missing_tables = {gap["table"] for gap in gaps if gap.get("missing_table")}
    missing_columns = {gap["table"] for gap in gaps if gap.get("missing_columns")}
    assert missing_tables, gaps  # v1.1 新增表在 v1.0 schema 里不存在
    assert {"fa_config_versions", "fa_runtimes", "fa_profile_artifacts"} <= missing_columns


def test_preflight_rejects_json_shape_violating_v1_0_rows(
    tmp_path: Path, target_url: str
) -> None:
    """m-2：JSON 形状违反 v1.1 CHECK 的存量行 → preflight 拦截 + 列级修复指引。

    旧实现 fail-closed 但抛的是驱动原文：``CheckViolation: new row for relation
    "fa_nodes" violates check constraint ...``，运维不知道「该列在 v1.1 必须是数组」。
    """
    source_path = tmp_path / "flash_agent_console.db"
    _seed_v1_0_baseline(source_path)
    upgraded = tmp_path / "shape.upgraded.db"
    assert _run_upgrade_source(tmp_path, f"sqlite:///{source_path}", upgraded)[
        "exit_code"
    ] == 0

    # v1.0 允许 capabilities_json 是任意 JSON：自造对象形状（v1.1 要求 array）
    connection = sqlite3.connect(upgraded)
    try:
        connection.execute(
            "UPDATE fa_nodes SET capabilities_json = ? WHERE id = 'n-1'", ('{"cpu": 4}',)
        )
        connection.commit()
    finally:
        connection.close()
    _checkpoint_sqlite(upgraded)  # 形状闸门要看的是 JSON 形状，不是 WAL 状态

    blocked = _run_tool(tmp_path, f"sqlite:///{upgraded}", target_url, "--fresh")
    assert blocked["exit_code"] == 1, blocked
    report = blocked["report"]
    check = next(
        item for item in report["preflight"]["checks"] if item["check"] == "source_json_shape"
    )
    assert check["passed"] is False
    assert check["detail"]["enforced"] is True
    hit = check["detail"]["violating_columns"]["fa_nodes.capabilities_json"]
    assert hit["rows"] == 1
    assert hit["expected_shape"] == "array"
    assert "capabilities_json" in hit["hint"] and "array" in hit["hint"]

    # 拦在 preflight：没有裸驱动异常，目标库连 schema 都没建
    assert "CheckViolation" not in report["error"]
    assert "preflight 未通过" in report["error"]
    assert "target" not in report

    # 按指引清洗后重跑 → 7 项校验全绿（指引是可执行的）
    connection = sqlite3.connect(upgraded)
    try:
        connection.execute("UPDATE fa_nodes SET capabilities_json = '[]' WHERE id = 'n-1'")
        connection.commit()
    finally:
        connection.close()
    _checkpoint_sqlite(upgraded)

    fixed = _run_tool(tmp_path, f"sqlite:///{upgraded}", target_url, "--fresh")
    assert fixed["exit_code"] == 0, fixed
    assert fixed["report"]["verify"]["passed"] == 7
    assert fixed["report"]["source"]["json_columns"]["fa_nodes.capabilities_json"][
        "shape_violations"
    ] == 0


# ---------------------------------------------------------------------------
# W4-1 R1 fix（六 MINOR）+ W4-6 R3 fix（三 MINOR）：运维护栏加固
#   MINOR-1 / W4-6 MINOR-3：verify 排序口径（SQLite BINARY ↔ PG COLLATE "C"）
#   MINOR-2：preflight 体检走 immutable=1（不建 -wal/-shm，只读目录可用）
#   MINOR-3 / W4-6 MINOR-1：--rollback 二次确认 + 元数据/head 护栏 + WAL 闸门豁免
#   MINOR-4：追加式表整表替换 → 可操作文案（不再是裸驱动异常）
#   MINOR-5：--resume 比对源侧内容指纹（不只比行数）
#   MINOR-6：--rollback 清空全部 fa_ 表并把计划外/非 fa_ 残留如实报告
#   W4-6 MINOR-2：-wal stat 失败 → fail-closed（不再当 0 字节放行）
# ---------------------------------------------------------------------------


def _source_path(source_url: str) -> Path:
    return Path(source_url.removeprefix("sqlite:///"))


def _pg_execute(target_url: str, sql: str, params: tuple[Any, ...] = ()) -> None:
    import psycopg

    with psycopg.connect(**_pg_kwargs(target_url)) as connection:
        with connection.cursor() as cur:
            cur.execute(sql, params or None)
        connection.commit()


def _pg_scalar(target_url: str, sql: str, params: tuple[Any, ...] = ()) -> Any:
    import psycopg

    with psycopg.connect(**_pg_kwargs(target_url)) as connection:
        with connection.cursor() as cur:
            cur.execute(sql, params or None)
            row = cur.fetchone()
            return row[0] if row else None


def _pg_columns(target_url: str, table: str) -> set[str]:
    """目标库某表的列名集合（用于断言旧版元数据表已补列）。"""
    import psycopg

    with psycopg.connect(**_pg_kwargs(target_url)) as connection:
        with connection.cursor() as cur:
            cur.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = %s",
                (table,),
            )
            return {str(row[0]) for row in cur.fetchall()}


def _seed_mixed_case_pks(path: Path) -> None:
    """追加「大小写/标点」主键行：SQLite BINARY 序与 PG en_US.utf8 默认序不同。"""
    connection = sqlite3.connect(path)
    try:
        connection.executemany(
            "INSERT INTO fa_users (id, username, display_name, password_hash, status,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            [
                (pk, f"user-{pk}", "混合对象", ADMIN_PASSWORD_HASH, "active", NOW, NOW)
                for pk in ("U-3", "a-3", "Z-3", "_3")
            ],
        )
        connection.commit()
    finally:
        connection.close()


def test_verify_is_green_with_collation_sensitive_pks(
    tmp_path: Path, source_url: str, target_url: str
) -> None:
    """MINOR-1（= W4-6 R3 MINOR-3）：混合大小写/标点主键不再假红。

    复刻报告 §2 MINOR-1：``fa_users.id`` 追加 ``U-3 / a-3 / Z-3 / _3`` 后迁移。
    修复前 SQLite（BINARY）与 PG（en_US.utf8）的 ``ORDER BY pk`` 不同 → verify 的
    逐行 zip 错位，``content_fingerprint`` + ``pk_set_hash`` 假红而数据完全一致。
    """
    _seed_mixed_case_pks(_source_path(source_url))
    result = _run_tool(tmp_path, source_url, target_url, "--allow-empty-json", "--fresh")
    assert result["exit_code"] == 0, result
    assert _verify_map(result["report"]) == {name: True for name in TOOL.VERIFY_CHECKS}

    # 口径断言：两侧都按**逐字节**序（SQLite BINARY = PG COLLATE "C" = Python UTF-8 字节序）
    with TOOL.SqliteSource(source_url) as source, TOOL.PgTarget(target_url) as target:
        source_ids = [row[0] for row in source.iter_rows("fa_users", ("id",), ("id",))]
        target_ids = [row[0] for row in target.iter_rows("fa_users", ("id",), ("id",))]
    assert source_ids == target_ids
    assert set(source_ids) == {"u-1", "u-2", "U-3", "a-3", "Z-3", "_3"}
    assert source_ids == sorted(source_ids, key=lambda value: value.encode("utf-8"))


def _make_wal_mode_db(path: Path) -> None:
    """造一个「journal_mode=WAL 已持久化、当前无 -wal/-shm」的干净库。"""
    _seed_sqlite(path)
    connection = sqlite3.connect(path)
    try:
        assert connection.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.commit()
    finally:
        connection.close()
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{path}{suffix}")
        if sidecar.exists():
            sidecar.unlink()


def test_preflight_integrity_is_immutable(tmp_path: Path, source_url: str, target_url: str) -> None:
    """MINOR-2：preflight 的 integrity 走 ``mode=ro&immutable=1``，不产生 ``-wal/-shm``。

    修复前 ``verify_sqlite_source`` 只带 ``mode=ro``：打开 WAL 模式库必须建 ``-shm``
    （可写 ``-wal``），目录只读（0500）时直接 ``attempt to write a readonly database``
    → 迁移做不下去（报告 §2 MINOR-2）。
    """
    path = tmp_path / "wal_mode.db"
    _make_wal_mode_db(path)
    assert not Path(f"{path}-wal").exists() and not Path(f"{path}-shm").exists()

    report = TOOL.verify_sqlite_source(path)
    assert report["read_mode"] == "mode=ro&immutable=1"
    assert report["integrity"] == "ok"
    # 旧实现（mode=ro）会在这里留下 -shm —— 断言「不产生边车」即可证伪
    assert not Path(f"{path}-wal").exists()
    assert not Path(f"{path}-shm").exists()

    # 只读目录（0500）下同样可体检（immutable=1 不需要写 -shm）
    read_only = tmp_path / "ro_dir"
    read_only.mkdir()
    copy = read_only / "console.db"
    shutil.copy2(path, copy)
    if os.geteuid() == 0:  # root 无视 0500，无法证明只读场景
        pytest.skip("root 用户可以写 0500 目录，只读挂载场景无法在此环境复现")
    read_only.chmod(0o500)
    try:
        with pytest.raises(sqlite3.Error):
            # 证伪：同一份库用旧的 mode=ro 打开必然失败（需要建 -shm）
            probe = sqlite3.connect(f"file:{copy}?mode=ro", uri=True)
            try:
                probe.execute("PRAGMA integrity_check").fetchone()
            finally:
                probe.close()
        assert TOOL.verify_sqlite_source(copy)["integrity"] == "ok"
        assert not Path(f"{copy}-shm").exists()
    finally:
        read_only.chmod(0o700)


def test_rollback_requires_yes_and_migration_metadata(
    tmp_path: Path, source_url: str, target_url: str
) -> None:
    """MINOR-3：``--rollback`` 有二次确认 + 「这个库是本工具迁过的」护栏。"""
    assert _run_tool(
        tmp_path, source_url, target_url, "--allow-empty-json", "--fresh"
    )["exit_code"] == 0
    table_names = ["fa_users", "fa_audit_events"]
    before = _target_counts(target_url, table_names)
    assert before["fa_users"] > 0

    # ① 没有 --yes：exit 2，且目标库一行未动
    refused = _run_tool(tmp_path, source_url, target_url, "--rollback")
    assert refused["exit_code"] == 2, refused
    assert "--yes" in refused["report"]["error"]
    assert _target_counts(target_url, table_names) == before

    # ② 没有迁移元数据（非本工具迁移过的库）→ exit 1，数据仍在
    _pg_execute(target_url, f'DROP TABLE "{TOOL.MIGRATION_META_TABLE}"')
    blocked = _run_tool(tmp_path, source_url, target_url, "--rollback", "--yes")
    assert blocked["exit_code"] == 1, blocked
    assert "迁移元数据" in blocked["report"]["error"]
    assert _target_counts(target_url, table_names) == before

    # ③ --force-rollback（运维显式确认）→ 清空，且报告登记 forced
    forced = _run_tool(tmp_path, source_url, target_url, "--rollback", "--force-rollback")
    assert forced["exit_code"] == 0, forced
    assert forced["report"]["rollback_guards"]["forced"] is True
    assert forced["report"]["rollback"]["metadata_table_present"] is False
    assert set(_target_counts(target_url, table_names).values()) == {0}


def test_legacy_metadata_table_self_heals_source_head(
    tmp_path: Path, source_url: str, target_url: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """W4-1h R1 MINOR：旧版 ``_migrate_run``（无 ``source_head`` 列）不再抛裸 UndefinedColumn。

    旧版工具建的表只有 ``table_name/rows/sha256/done_at``。对这样的目标库跑
    ``--resume`` / ``--fresh`` / ``--rollback`` 时，工具必须自举 ``ADD COLUMN`` 或给出
    可操作文案，而不是把驱动异常（UndefinedColumn）直接喷给运维。
    """
    meta = TOOL.MIGRATION_META_TABLE
    assert _run_tool(
        tmp_path, source_url, target_url, "--allow-empty-json", "--fresh"
    )["exit_code"] == 0
    assert "source_head" in _pg_columns(target_url, meta)

    def _downgrade_metadata_table() -> None:
        """把元数据表还原成旧版结构（数据保留，只删列）。"""
        _pg_execute(target_url, f'ALTER TABLE "{meta}" DROP COLUMN source_head')
        capsys.readouterr()

    # ① --resume：自举补列 + 指纹一致 → 全部 skip，exit 0，stdout 明确说明补列
    _downgrade_metadata_table()
    resumed = _run_tool(tmp_path, source_url, target_url, "--allow-empty-json", "--resume")
    captured = capsys.readouterr()
    assert resumed["exit_code"] == 0, resumed
    assert "已幂等补列" in captured.out
    assert "UndefinedColumn" not in captured.out + captured.err
    assert "source_head" in _pg_columns(target_url, meta)
    assert resumed["report"]["copy"]["skipped_resumed"], resumed["report"]["copy"]
    assert resumed["report"]["verify"]["ok"] is True

    # ② --fresh：非空库优雅拒绝（文案是「非空/存在迁移元数据」，不是驱动异常）
    _downgrade_metadata_table()
    fresh = _run_tool(tmp_path, source_url, target_url, "--allow-empty-json", "--fresh")
    captured = capsys.readouterr()
    assert fresh["exit_code"] == 1, fresh
    assert "UndefinedColumn" not in captured.out + captured.err
    assert "source_head" not in fresh["report"]["error"]

    # ③ --rollback --yes：自举补列后正常清空并删元数据表
    _downgrade_metadata_table()
    rollback = _run_tool(tmp_path, source_url, target_url, "--rollback", "--yes")
    captured = capsys.readouterr()
    assert rollback["exit_code"] == 0, rollback
    assert "UndefinedColumn" not in captured.out + captured.err
    assert rollback["report"]["rollback"]["metadata_table_present"] is False


def test_rollback_clears_unplanned_fa_leftovers(
    tmp_path: Path, source_url: str, target_url: str
) -> None:
    """MINOR-6：计划外 ``fa_`` 表一并清空并登记；非 fa_ 残留不再「报 ok」。"""
    assert _run_tool(
        tmp_path, source_url, target_url, "--allow-empty-json", "--fresh"
    )["exit_code"] == 0

    # 目标库里手工造计划外的 fa_ 表 + 1 行（早期演练/其它来源的残留）
    _pg_execute(target_url, 'CREATE TABLE "fa_review_extra" (id text PRIMARY KEY)')
    _pg_execute(target_url, 'INSERT INTO "fa_review_extra" (id) VALUES (%s)', ("x-1",))

    result = _run_tool(tmp_path, source_url, target_url, "--rollback", "--yes")
    assert result["exit_code"] == 0, result
    rollback = result["report"]["rollback"]
    assert "fa_review_extra" in rollback["unplanned_fa_tables"]
    assert rollback["remaining_rows"] == {}
    assert rollback["ok"] is True
    assert _pg_scalar(target_url, 'SELECT COUNT(*) FROM "fa_review_extra"') == 0

    # 再来一轮：计划外**非 fa_** 表仍有数据 → 不再静默 ok
    assert _run_tool(
        tmp_path, source_url, target_url, "--allow-empty-json", "--fresh"
    )["exit_code"] == 0
    _pg_execute(target_url, 'CREATE TABLE "review_other" (id integer PRIMARY KEY)')
    _pg_execute(target_url, 'INSERT INTO "review_other" (id) VALUES (1)')
    leftover = _run_tool(tmp_path, source_url, target_url, "--rollback", "--yes")
    assert leftover["exit_code"] == 1, leftover
    rollback = leftover["report"]["rollback"]
    assert rollback["ok"] is False
    assert rollback["other_tables_with_rows"] == {"review_other": 1}
    # fa_ 表本身仍然全部清空（残留只影响 ok，不阻塞清空）
    assert rollback["remaining_rows"] == {}


def test_resume_recopies_table_whose_source_content_changed(
    tmp_path: Path, source_url: str, target_url: str
) -> None:
    """MINOR-5：源库改 1 行（行数不变）→ ``--resume`` 重迁该表，而非报「校验失败」。"""
    assert _run_tool(
        tmp_path, source_url, target_url, "--allow-empty-json", "--fresh"
    )["exit_code"] == 0

    path = _source_path(source_url)
    connection = sqlite3.connect(path)
    try:
        connection.execute("UPDATE fa_channels SET name = ? WHERE id = 'ch-1'", ("企业微信-改",))
        connection.commit()
    finally:
        connection.close()

    resumed = _run_tool(tmp_path, source_url, target_url, "--allow-empty-json", "--resume")
    assert resumed["exit_code"] == 0, resumed
    report = resumed["report"]
    assert [entry["table"] for entry in report["copy"]["resume_rejected"]] == ["fa_channels"]
    assert [entry["table"] for entry in report["copy"]["tables"]] == ["fa_channels"]
    assert len(report["copy"]["skipped_resumed"]) == 35
    assert report["verify"]["passed"] == 7
    # 目标库确实拿到了改写后的值（不是「跳过 + verify 红」）
    assert _pg_scalar(target_url, 'SELECT name FROM "fa_channels" WHERE id = %s', ("ch-1",)) == (
        "企业微信-改"
    )


def test_resume_on_append_only_table_points_to_rollback(
    tmp_path: Path, source_url: str, target_url: str
) -> None:
    """MINOR-4：追加式表需要整表替换时给可操作文案（不是裸 ``RaiseException``）。"""
    assert _run_tool(
        tmp_path, source_url, target_url, "--allow-empty-json", "--fresh"
    )["exit_code"] == 0
    audit_rows = _target_counts(target_url, ["fa_audit_events"])["fa_audit_events"]
    assert audit_rows > 0

    # 模拟「元数据缺失」：只删 fa_audit_events 的元数据行（审计数据本身不动）
    _pg_execute(
        target_url,
        f'DELETE FROM "{TOOL.MIGRATION_META_TABLE}" WHERE table_name = %s',
        ("fa_audit_events",),
    )

    result = _run_tool(tmp_path, source_url, target_url, "--allow-empty-json", "--resume")
    assert result["exit_code"] == 1, result
    error = result["report"]["error"]
    assert "fa_audit_events" in error
    assert "append-only" in error
    assert "--rollback --yes" in error
    # 不再是驱动原文（psycopg 的 RaiseException 包装）
    assert "RaiseException" not in error and "禁止 DELETE" in error
    # 零数据丢失：追加式表原样保留
    assert _target_counts(target_url, ["fa_audit_events"])["fa_audit_events"] == audit_rows

    # 可执行路径：--rollback --yes → --fresh 重迁 → 7/7
    assert _run_tool(tmp_path, source_url, target_url, "--rollback", "--yes")["exit_code"] == 0
    again = _run_tool(tmp_path, source_url, target_url, "--allow-empty-json", "--fresh")
    assert again["exit_code"] == 0, again
    assert again["report"]["verify"]["passed"] == 7
    assert "fa_audit_events" in again["report"]["preflight"]["append_only_tables"]


def test_rollback_works_while_source_wal_is_live(
    tmp_path: Path, source_url: str, target_url: str
) -> None:
    """W4-6 R3 MINOR-1：``-wal`` 非空时回滚必须可用（逃生通道），迁移仍 fail-closed。"""
    assert _run_tool(
        tmp_path, source_url, target_url, "--allow-empty-json", "--fresh"
    )["exit_code"] == 0
    table_names = ["fa_users", "fa_audit_events"]

    path = _source_path(source_url)
    writer = sqlite3.connect(path)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(
            "INSERT INTO fa_users (id, username, display_name, password_hash, status,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            ("u-wal2", "u-wal2", "WAL 行 2", ADMIN_PASSWORD_HASH, "active", NOW, NOW),
        )
        writer.commit()
        assert Path(f"{path}-wal").stat().st_size > 0

        # 回滚：不受 WAL 闸门阻挡（旧实现 exit 1 —— 逃生通道不可用）
        rollback = _run_tool(tmp_path, source_url, target_url, "--rollback", "--yes")
        assert rollback["exit_code"] == 0, rollback
        assert rollback["report"]["source_wal"]["wal_bytes"] > 0
        assert rollback["report"]["rollback"]["ok"] is True
        assert set(_target_counts(target_url, table_names).values()) == {0}

        # 数据搬运仍然 fail-closed（豁免只针对 rollback，不放宽迁移）
        blocked = _run_tool(tmp_path, source_url, target_url, "--allow-empty-json", "--fresh")
        assert blocked["exit_code"] == 1, blocked
        assert "-wal" in blocked["report"]["error"]
        assert blocked["report"]["verify"] == {}
    finally:
        writer.close()


def test_wal_gate_fails_closed_when_sidecar_state_is_unknown(tmp_path: Path) -> None:
    """W4-6 R3 MINOR-2：侧文件 stat 不到 → 危险，不是「0 字节安全」。"""
    path = tmp_path / "console.db"
    path.write_bytes(b"not-a-real-db")  # 只关心 -wal/-shm 的 stat 语义
    wal = Path(f"{path}-wal")

    # 同名目录：``is_file()`` False（旧实现于是当 0 字节放行）
    wal.mkdir()
    with pytest.raises(TOOL.MigrationError) as excinfo:
        TOOL.wal_files(path)
    assert "-wal" in str(excinfo.value)
    with pytest.raises(TOOL.MigrationError):
        TOOL.assert_wal_checkpointed(path, purpose="unit")
    wal.rmdir()

    # 悬空符号链接：存在但 stat 不到 → 同样 fail-closed
    os.symlink(tmp_path / "missing-target", wal)
    with pytest.raises(TOOL.MigrationError):
        TOOL.wal_files(path)
    wal.unlink()

    # 侧文件确实不存在 → 0 字节（不误报）
    assert TOOL.wal_files(path)["wal_bytes"] == 0
    assert TOOL.wal_files(path)["shm_bytes"] == 0

