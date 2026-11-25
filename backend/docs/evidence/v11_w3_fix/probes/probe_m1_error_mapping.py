"""M-1 证据：真实驱动异常经 API 异常处理器后的 HTTP 状态（baseline vs fix）。

覆盖：
- 构造的真实 psycopg 异常类（53100/53200/53300/57P03/57014/40001），按 SQLAlchemy 包装后
  投递（与生产链路一致的形状：``exc.orig`` 才是驱动异常）；
- **服务端真实产生**的 57014（statement_timeout）；
- **服务端真实产生**的 40001（REPEATABLE READ 快照过期）。
"""

from __future__ import annotations

import os
from typing import Any, Callable

from _probe_common import TREE, isolated_schema, migrate, schema_url, write_json

LABEL = os.environ.get("PROBE_LABEL", "unknown")
os.environ.setdefault("FA_ALLOW_INSECURE_PG", "1")

import psycopg  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.exc import OperationalError as SqlalchemyOperationalError  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

from console.api.errors import install_error_handlers  # noqa: E402

CASE = "m1_error_mapping"


def _wrapped(orig: BaseException) -> SqlalchemyOperationalError:
    return SqlalchemyOperationalError("SELECT 1", None, orig)


def _call(operation: Callable[[], Any]) -> dict[str, Any]:
    app = FastAPI()
    install_error_handlers(app)

    @app.get("/boom")
    def boom() -> dict[str, str]:  # noqa: ANN202
        operation()
        return {"ok": "unreachable"}

    response = TestClient(app, raise_server_exceptions=False).get("/boom")
    return {
        "status": response.status_code,
        "code": response.json().get("error", {}).get("code"),
        "retry_after": response.headers.get("Retry-After"),
        "retryable": response.json().get("error", {}).get("details", {}).get("retryable"),
        "body_masked": response.text.replace("\n", " ")[:200],
    }


def _real_57014(engine) -> None:
    with engine.connect() as conn:
        conn.exec_driver_sql("SET statement_timeout = 60")
        conn.exec_driver_sql("SELECT pg_sleep(1)")


def _real_40001(engine) -> None:
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE IF NOT EXISTS public_conflict_probe (id int PRIMARY KEY)")
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO public_conflict_probe (id) VALUES (1) ON CONFLICT DO NOTHING"
        )
    left = engine.connect().execution_options(isolation_level="REPEATABLE READ")
    right = engine.connect().execution_options(isolation_level="REPEATABLE READ")
    left_tx = left.begin()
    right_tx = right.begin()
    try:
        left.exec_driver_sql("SELECT id FROM public_conflict_probe WHERE id = 1").all()
        right.exec_driver_sql("SELECT id FROM public_conflict_probe WHERE id = 1").all()
        left.exec_driver_sql("UPDATE public_conflict_probe SET id = id WHERE id = 1")
        left_tx.commit()
        right.exec_driver_sql("UPDATE public_conflict_probe SET id = id WHERE id = 1")
    finally:
        right_tx.rollback()
        left.close()
        right.close()


def main() -> dict[str, Any]:
    results: list[dict[str, Any]] = []

    constructed = [
        ("53100", "DiskFull", 507, "STORAGE_FULL"),
        ("53200", "OutOfMemory", 507, "STORAGE_FULL"),
        ("53300", "TooManyConnections", 503, "DB_BUSY"),
        ("57P03", "CannotConnectNow", 503, "DB_UNAVAILABLE"),
        ("57014", "QueryCanceled", 503, "DB_BUSY"),
        ("40001", "SerializationFailure", 503, "DB_BUSY"),
    ]
    for sqlstate, driver_name, expected_status, expected_code in constructed:
        driver = psycopg.errors.lookup(sqlstate)(f"probe {sqlstate}")

        def raiser(exc: BaseException = _wrapped(driver)) -> None:
            raise exc

        outcome = _call(raiser)
        results.append(
            {
                "case": f"constructed_{sqlstate}",
                "driver_class": type(driver).__name__,
                "sqlstate": sqlstate,
                "expected_status": expected_status,
                "expected_code": expected_code,
                **outcome,
            }
        )

    with isolated_schema("w3fix_m1") as schema:
        url = schema_url(schema)
        migrate(url, "head")
        engine = create_engine(url, poolclass=NullPool)
        try:
            real_timeout = _call(lambda: _real_57014(engine))
            results.append(
                {
                    "case": "real_pg_57014",
                    "driver_class": "server-generated",
                    "sqlstate": "57014",
                    "expected_status": 503,
                    "expected_code": "DB_BUSY",
                    **real_timeout,
                }
            )
            real_conflict = _call(lambda: _real_40001(engine))
            results.append(
                {
                    "case": "real_pg_40001",
                    "driver_class": "server-generated",
                    "sqlstate": "40001",
                    "expected_status": 503,
                    "expected_code": "DB_BUSY",
                    **real_conflict,
                }
            )
        finally:
            engine.dispose()

    return {
        "case": CASE,
        "label": LABEL,
        "tree": str(TREE),
        "cases": results,
        "all_500": all(item["status"] == 500 for item in results),
        "matched_expected": sum(
            1
            for item in results
            if item["status"] == item["expected_status"] and item["code"] == item["expected_code"]
        ),
        "total": len(results),
    }


if __name__ == "__main__":
    payload = main()
    path = write_json(f"{CASE}_{LABEL}.json", payload)
    print(f"[probe] {CASE} {LABEL}: matched={payload['matched_expected']}/{payload['total']} "
          f"all_500={payload['all_500']} -> {path}")
