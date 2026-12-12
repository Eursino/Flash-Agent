"""m-3 证据：alembic head 解析失败时启动预检的行为（baseline fail-open vs fix fail-closed）。

注入方式：把 ``alembic.script.ScriptDirectory.from_config`` 换成必抛异常的实现（模拟迁移
脚本目录缺失/损坏），再走真实 ``POSTGRES_PROFILE.verify_startup``。
"""

from __future__ import annotations

import os
from typing import Any

from _probe_common import TREE, capture_logger, isolated_schema, mask, migrate, schema_url, write_json

LABEL = os.environ.get("PROBE_LABEL", "unknown")
os.environ.setdefault("FA_ALLOW_INSECURE_PG", "1")

import alembic.script  # noqa: E402

from console.db.dialect import postgres as pg_profile  # noqa: E402

CASE = "m3_head_failclosed"


def _break_script_directory() -> Any:
    original = alembic.script.ScriptDirectory.from_config

    def boom(cls, config):  # noqa: ANN001, ANN202 - 模拟脚本目录缺失
        raise RuntimeError("script directory missing (probe injection)")

    alembic.script.ScriptDirectory.from_config = classmethod(boom)
    return original


def main() -> dict[str, Any]:
    direct: dict[str, Any]
    original = _break_script_directory()
    try:
        with capture_logger("flashagent.console.db.dialect") as logs:
            try:
                value = pg_profile._alembic_expected_head()
                direct = {"result": "returned", "value": value, "log_lines": list(logs.messages)}
            except Exception as exc:  # noqa: BLE001 - 期望 fail-closed
                direct = {
                    "result": "raised",
                    "exception": type(exc).__name__,
                    "message": mask(str(exc)),
                    "log_lines": mask("；".join(logs.messages)),
                }
    finally:
        alembic.script.ScriptDirectory.from_config = original

    startup: dict[str, Any] = {}
    with isolated_schema("w3fix_m3") as schema:
        url = schema_url(schema)
        migrate(url, "head")
        engine = pg_profile.POSTGRES_PROFILE.create_engine(url)
        original = _break_script_directory()
        try:
            try:
                report = pg_profile.POSTGRES_PROFILE.verify_startup(
                    engine, database_url=url, fs_guard_enabled=False
                )
                startup = {
                    "startup_allowed": True,
                    "migrations_ready": report.get("migrations_ready"),
                    "alembic_expected_head": report.get("alembic_expected_head"),
                    "failures": report.get("failures"),
                }
            except pg_profile.PostgresStartupError as exc:
                startup = {
                    "startup_allowed": False,
                    "exception": type(exc).__name__,
                    "failures_masked": mask("；".join(exc.failures)),
                }
        finally:
            alembic.script.ScriptDirectory.from_config = original
            engine.dispose()

    return {
        "case": CASE,
        "label": LABEL,
        "tree": str(TREE),
        "_alembic_expected_head": direct,
        "verify_startup": startup,
    }


if __name__ == "__main__":
    payload = main()
    path = write_json(f"{CASE}_{LABEL}.json", payload)
    print(f"[probe] {CASE} {LABEL}: direct={payload['_alembic_expected_head']['result']} "
          f"startup_allowed={payload['verify_startup'].get('startup_allowed')} -> {path}")
