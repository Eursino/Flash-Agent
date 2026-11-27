"""PG 全量矩阵专属用例（v1.1 W3-5 / 设计 §9.1/§9.3）。

只在 ``FA_TEST_DB_DIALECT=postgres`` + ``FA_TEST_PG_URL``（真实 PG16）下运行，
SQLite 回归矩阵用 ``-m "not pg_only"`` 排除。每个用例一个隔离 schema（``pg_schema``），
结束 ``DROP SCHEMA ... CASCADE`` —— 绝不碰 ``public``。

覆盖（§9.3 清单里尚未被 ``test_pg_profile`` 覆盖的部分）：
1. ``/ready`` 在 PG 下的字段形状（``alembic_version`` 为事实源，无 ``user_version``）；
2. 真实 JSONB 列：JSON 文本写入 → ``jsonb_typeof`` 正确、非法形状被 CHECK 拒绝；
3. 12 并发同一唯一键 upsert：单行、计数精确、0 异常（无 busy/503）；
4. 迁移往返：空 schema ``upgrade head`` → ``downgrade base`` → 再 ``upgrade head``；
5. 耦合门禁：``audit_sqlite_coupling.py`` 的 ``business_adapter`` 必须为 0。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import uuid
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from console.db.base import create_db_engine, create_session_factory
from console.db.bootstrap import bootstrap
from console.db.models import Role
from tests.conftest import ROOT, downgrade, upgrade

pytestmark = [pytest.mark.pg, pytest.mark.pg_only]

ADMIN_PASSWORD = "AdminPassw0rd!2026"


def test_ready_reports_postgres_fields(client) -> None:
    """``/ready`` 在 PG 下以 ``alembic_version`` 为版本事实源（设计 §5.3）。"""
    ready = client.get("/ready")
    assert ready.status_code == 200, ready.text
    database = ready.json()["database"]
    flat = json.dumps(database, ensure_ascii=False)
    assert "alembic_version" in flat
    assert "0017_operation_type_provision" in flat
    # PG 没有 PRAGMA user_version / WAL 概念（字段形状兼容，值表达「不适用」）
    assert database.get("user_version") is None


def test_jsonb_columns_roundtrip_and_shape_check(migrated_db: str) -> None:
    """JSON 文本 → jsonb 写入/读出等价，且 ``jsonb_typeof`` CHECK 拒绝非法形状。"""
    engine = create_db_engine(migrated_db)
    factory = create_session_factory(engine)
    try:
        with factory() as db:
            bootstrap(db, admin_username="admin", admin_password=ADMIN_PASSWORD)
            db.commit()

        with factory() as db:
            role = Role(
                id=str(uuid.uuid4()),
                code="pg_json_probe",
                name="JSON 探针",
                permissions_json='["users:read", "audit:read"]',
                created_at="2026-01-01T00:00:00Z",
            )
            db.add(role)
            db.commit()
            role_id = role.id

        # 渲染成真正的 jsonb（不是 text），且能按 JSON 路径查询
        with engine.connect() as conn:
            kind = conn.exec_driver_sql(
                "SELECT jsonb_typeof(permissions_json) FROM fa_roles WHERE id = %s", (role_id,)
            ).scalar()
            as_text = conn.exec_driver_sql(
                "SELECT permissions_json ->> 0 FROM fa_roles WHERE id = %s", (role_id,)
            ).scalar()
            assert kind == "array"
            assert as_text == "users:read"

        # 业务层读回仍是 JSON **字符串**（v1.0 契约不变）
        with factory() as db:
            stored = db.get(Role, role_id)
            assert json.loads(stored.permissions_json) == ["users:read", "audit:read"]
            # 非法形状（对象写进 array 列）被 CHECK 拒绝
            with pytest.raises(IntegrityError):
                db.execute(
                    text(
                        "UPDATE fa_roles SET permissions_json = CAST(:v AS jsonb) WHERE id = :i"
                    ),
                    {"v": '{"not": "an array"}', "i": role_id},
                )
                db.flush()
            db.rollback()
    finally:
        engine.dispose()


def test_upsert_concurrency_single_row(migrated_db: str, pg_schema: str) -> None:
    """12 并发对同一唯一键 upsert：单行、计数 = 12、无异常（PG 多写者 MVCC）。"""
    engine = create_db_engine(migrated_db)
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql(
                "CREATE TABLE fa_pg_upsert_probe ("
                " key text PRIMARY KEY, hits integer NOT NULL DEFAULT 0)"
            )

        errors: list[BaseException] = []
        barrier = threading.Barrier(12)

        def worker() -> None:
            try:
                barrier.wait(timeout=10)
                with engine.begin() as conn:
                    conn.exec_driver_sql(
                        "INSERT INTO fa_pg_upsert_probe (key, hits) VALUES ('k', 1) "
                        "ON CONFLICT (key) DO UPDATE SET hits = "
                        "fa_pg_upsert_probe.hits + EXCLUDED.hits"
                    )
            except BaseException as exc:  # noqa: BLE001 - 并发错误全部收集，统一断言
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(12)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)

        assert errors == [], f"并发 upsert 出现异常：{errors[:2]}"
        with engine.connect() as conn:
            rows = conn.exec_driver_sql(
                "SELECT key, hits FROM fa_pg_upsert_probe"
            ).fetchall()
        assert rows == [("k", 12)]
    finally:
        engine.dispose()


def test_migration_roundtrip_in_isolated_schema(db_url: str, pg_schema: str) -> None:
    """迁移往返：空 schema → head → base → head（PG 事务性 DDL）。"""
    engine = create_db_engine(db_url)
    try:
        upgrade(db_url, "head")
        with engine.connect() as conn:
            head = conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar()
            tables = conn.exec_driver_sql(
                "SELECT count(*) FROM pg_tables WHERE schemaname = %s", (pg_schema,)
            ).scalar()
        assert head == "0017_operation_type_provision"
        assert tables >= 30

        downgrade(db_url, "base")
        with engine.connect() as conn:
            remaining = conn.exec_driver_sql(
                "SELECT count(*) FROM pg_tables WHERE schemaname = %s AND tablename ~ '^fa_'",
                (pg_schema,),
            ).scalar()
        assert remaining == 0

        upgrade(db_url, "head")
        with engine.connect() as conn:
            again = conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar()
        assert again == "0017_operation_type_provision"
    finally:
        engine.dispose()


def test_coupling_gate_business_adapter_zero() -> None:
    """静态门禁：业务层（console/api|services|control、runtime）方言适配命中 = 0。"""
    script = ROOT / "scripts" / "audit" / "audit_sqlite_coupling.py"
    if not script.exists():  # pragma: no cover - 打包时可裁剪 scripts/
        pytest.skip("审计脚本不在当前工作区")
    proc = subprocess.run(
        [sys.executable, str(script), "--max-business-adapter", "0"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        check=False,
    )
    combined = (proc.stdout or "") + (proc.stderr or "")
    assert proc.returncode == 0, combined[-2000:]
    assert "business_adapter" in combined or "business" in combined.lower()
