"""语义探针：在**迁移产物库**（flashagent_mig_check）上验证 PG 分支仍保留 v1.0 不变量。

全部写入在一个事务内完成并 rollback，库内不留数据。负向探针用嵌套事务（SAVEPOINT）
隔离，失败后外层事务仍可继续。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import psycopg

from pg_common import MIG_DB, conn_kwargs, load_env, write_json

env = load_env()
checks: dict[str, dict] = {}


def note(name: str, passed: bool, detail: str) -> None:
    checks[name] = {"passed": passed, "detail": detail}
    print(f"[{'OK' if passed else 'FAIL'}] {name}: {detail}")


def expect_error(conn, cur, statement: str, params, exc_type, name: str) -> None:
    try:
        with conn.transaction():
            cur.execute(statement, params)
    except exc_type as exc:  # type: ignore[misc]
        note(name, True, f"{type(exc).__name__} sqlstate={exc.sqlstate}")
    except Exception as exc:  # noqa: BLE001
        note(name, False, f"意外异常 {type(exc).__name__}: {str(exc).splitlines()[0][:160]}")
    else:
        note(name, False, "语句被接受（约束未生效）")


USER_SQL = (
    "INSERT INTO fa_users (id, username, display_name, password_hash, created_at, updated_at)"
    " VALUES (%s,%s,'','x','2026-11-25T00:00:00Z','2026-11-25T00:00:00Z')"
)
CANARY_SQL = (
    "INSERT INTO fa_canary_releases (id, group_id, config_version_id, created_by,"
    " created_at, updated_at, idempotency_key) VALUES (%s,'g1','cv1','u1',"
    " '2026-11-25T00:00:00Z','2026-11-25T00:00:00Z',%s)"
)

with psycopg.connect(**conn_kwargs(env, MIG_DB)) as conn:
    conn.autocommit = False
    with conn.cursor() as cur:
        # ---- 1. lower() 大小写不敏感唯一 --------------------------------
        cur.execute(USER_SQL, ("u1", "CaseProbe"))
        expect_error(conn, cur, USER_SQL, ("u2", "caseprobe"), psycopg.errors.UniqueViolation,
                     "username_lower_unique_enforced")

        # ---- 2. JSONB 数组列拒绝对象 -----------------------------------
        cur.execute(
            "INSERT INTO fa_runtimes (id, name, created_at, updated_at)"
            " VALUES ('r1','rt-1','2026-11-25T00:00:00Z','2026-11-25T00:00:00Z')"
        )
        expect_error(
            conn,
            cur,
            "UPDATE fa_runtimes SET capabilities_json = '{\"a\":1}'::jsonb WHERE id='r1'",
            None,
            psycopg.errors.CheckViolation,
            "jsonb_array_column_rejects_object",
        )

        # ---- 3. IDENTITY 连续递增 --------------------------------------
        cur.execute(
            "INSERT INTO fa_metric_samples (runtime_id, bucket_start, created_at)"
            " VALUES ('r1','2026-11-25T00:00:00Z','2026-11-25T00:00:00Z') RETURNING id"
        )
        id1 = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO fa_metric_samples (runtime_id, bucket_start, created_at)"
            " VALUES ('r1','2026-11-25T01:00:00Z','2026-11-25T00:00:00Z') RETURNING id"
        )
        id2 = cur.fetchone()[0]
        note("metric_identity_increments", id2 == id1 + 1, f"id1={id1} id2={id2}")

        # ---- 4. BYTEA 二进制往返 ---------------------------------------
        cur.execute(
            "INSERT INTO fa_secrets (id, name, encrypted_value, nonce, key_version, created_at, updated_at)"
            " VALUES ('s1','probe', %s, %s, 1, '2026-11-25T00:00:00Z','2026-11-25T00:00:00Z')",
            (b"\x00\x01\xff", b"\x02\x03"),
        )
        cur.execute(
            "SELECT octet_length(encrypted_value), octet_length(nonce) FROM fa_secrets WHERE id='s1'"
        )
        lengths = cur.fetchone()
        note("secret_bytea_roundtrip", lengths == (3, 2), f"octet_length={lengths}")

        # ---- 5. 部分唯一索引（空键不约束） ------------------------------
        cur.execute(
            "INSERT INTO fa_runtime_groups (id, name, created_at)"
            " VALUES ('g1','grp','2026-11-25T00:00:00Z')"
        )
        cur.execute(
            "INSERT INTO fa_config_templates (id, name, scope_type, body_json, created_at, updated_at)"
            " VALUES ('tpl1','tpl','global','{}'::jsonb,'2026-11-25T00:00:00Z','2026-11-25T00:00:00Z')"
        )
        cur.execute(
            "INSERT INTO fa_config_versions (id, template_id, version_no, body_json, body_sha256, created_at)"
            " VALUES ('cv1','tpl1',1,'{}'::jsonb,'x','2026-11-25T00:00:00Z')"
        )
        cur.execute(CANARY_SQL, ("c1", ""))
        cur.execute(CANARY_SQL, ("c2", ""))
        note("partial_unique_empty_key_allowed", True, "两条空幂等键记录均可写入")
        cur.execute(CANARY_SQL, ("c3", "idem-1"))
        expect_error(conn, cur, CANARY_SQL, ("c4", "idem-1"), psycopg.errors.UniqueViolation,
                     "partial_unique_nonempty_key_enforced")

        # ---- 6. 审计追加式触发器 ---------------------------------------
        cur.execute(
            "INSERT INTO fa_audit_events (id, actor_type, action, target_type, target_id, outcome, created_at)"
            " VALUES ('a1','system','probe','x','y','success','2026-11-25T00:00:00Z')"
        )
        expect_error(conn, cur, "UPDATE fa_audit_events SET action='tampered' WHERE id='a1'", None,
                     psycopg.errors.RaiseException, "audit_update_blocked")
        expect_error(conn, cur, "DELETE FROM fa_audit_events WHERE id='a1'", None,
                     psycopg.errors.RaiseException, "audit_delete_blocked")
        cur.execute("UPDATE fa_audit_events SET actor_id = NULL WHERE id='a1'")
        note("audit_actor_null_still_allowed", True, "actor_id 置空未被触发器阻止")

        # ---- 7. 列类型抽查 ---------------------------------------------
        cur.execute(
            "SELECT data_type, udt_name FROM information_schema.columns "
            "WHERE table_name='fa_runtimes' AND column_name='health_components_json'"
        )
        hc = cur.fetchone()
        note("health_components_json_is_jsonb", hc == ("jsonb", "jsonb"), f"{hc}")

        cur.execute(
            "SELECT column_name, is_nullable FROM information_schema.columns "
            "WHERE table_name='fa_config_versions' AND column_name LIKE 'privileged_ack%' "
            "ORDER BY 1"
        )
        ack = cur.fetchall()
        note(
            "ack_columns_present",
            ack == [
                ("privileged_ack_at", "YES"),
                ("privileged_ack_by", "YES"),
                ("privileged_ack_sha256", "YES"),
            ],
            f"{ack}",
        )

    conn.rollback()

failed = [name for name, item in checks.items() if not item["passed"]]
write_json(
    "semantic_probe.json",
    {"database": MIG_DB, "checks": checks, "failed": failed, "total": len(checks)},
)
print(f"SUMMARY checks={len(checks)} failed={len(failed)}")
sys.exit(1 if failed else 0)
