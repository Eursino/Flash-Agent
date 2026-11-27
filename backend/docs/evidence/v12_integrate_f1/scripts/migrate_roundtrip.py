"""迁移升降级往返探针（PG 隔离 schema）：head → downgrade -1 → upgrade head。

钉住本卡的重编号语义：``0017_operation_type_provision`` 的上一站必须是
``0016_node_docker_tls``（N1 的 fa_nodes.docker_tls_json），而不是 0015。

用法（凭据只从环境变量读，绝不落盘）：
    FA_TEST_PG_URL=... python docs/evidence/v12_integrate_f1/scripts/migrate_roundtrip.py
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

from tests.conftest import downgrade, pg_url_for_schema, upgrade  # noqa: E402

SCHEMA = "t_" + uuid.uuid4().hex[:12]


def current_revision(url: str) -> str:
    engine = create_engine(url, poolclass=NullPool)
    try:
        with engine.connect() as conn:
            return conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
    finally:
        engine.dispose()


def operation_type_check(url: str) -> str:
    engine = create_engine(url, poolclass=NullPool)
    try:
        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT pg_get_constraintdef(c.oid) FROM pg_constraint c"
                    " WHERE c.conrelid = to_regclass('fa_operations') AND c.contype = 'c'"
                    " AND pg_get_constraintdef(c.oid) LIKE '%operation_type%'"
                )
            ).scalars().all()
            return " | ".join(rows)
    finally:
        engine.dispose()


def main() -> int:
    url = pg_url_for_schema(SCHEMA)
    from tests.conftest import PG_ADMIN_URL

    admin = create_engine(PG_ADMIN_URL, poolclass=NullPool)
    checks: list[tuple[str, bool, str]] = []
    try:
        with admin.begin() as conn:
            conn.exec_driver_sql(f'CREATE SCHEMA "{SCHEMA}"')

        upgrade(url, "head")
        head_before = current_revision(url)
        check_up = operation_type_check(url)
        checks.append(("upgrade head == 0017", head_before == "0017_operation_type_provision", head_before))
        checks.append(("head 放行 provision", "'provision'" in check_up and "'deprovision'" in check_up, check_up))

        downgrade(url, "-1")
        after_down = current_revision(url)
        check_down = operation_type_check(url)
        checks.append(("downgrade -1 == 0016_node_docker_tls", after_down == "0016_node_docker_tls", after_down))
        checks.append(
            ("0016 拒绝 provision（CHECK 恢复 8 值）",
             "'provision'" not in check_down,
             check_down),
        )
        # 0016 的成效必须还在（N1 的 fa_nodes.docker_tls_json 列不因降级消失）
        engine = create_engine(url, poolclass=NullPool)
        try:
            with engine.connect() as conn:
                column = conn.execute(
                    text(
                        "SELECT column_name FROM information_schema.columns"
                        " WHERE table_schema = :schema AND table_name='fa_nodes'"
                        " AND column_name='docker_tls_json'"
                    ),
                    {"schema": SCHEMA},
                ).scalar()
        finally:
            engine.dispose()
        checks.append(("0016 的 fa_nodes.docker_tls_json 仍在", column == "docker_tls_json", str(column)))

        upgrade(url, "head")
        head_again = current_revision(url)
        check_again = operation_type_check(url)
        checks.append(("re-upgrade head == 0017", head_again == "0017_operation_type_provision", head_again))
        checks.append(("re-upgrade 再次放行 provision", "'provision'" in check_again, check_again))
    finally:
        with admin.begin() as conn:
            conn.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{SCHEMA}" CASCADE')
        admin.dispose()

    failed = 0
    for name, ok, detail in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name}  :: {detail[:160]}")
        failed += 0 if ok else 1
    print(f"checks={len(checks)} failed={failed}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
