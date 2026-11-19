"""健康检查与就绪探针（C-01 Docker healthcheck 依赖）。"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from console.db.base import read_pragmas

router = APIRouter(tags=["health"])
logger = logging.getLogger("flashagent.console")

APP_VERSION = "0.1.0"
# 0001 基线 25 张 + 0002 会话表
EXPECTED_TABLES = 26


@router.get("/health", summary="存活探针")
def health() -> dict:
    return {"status": "ok", "version": APP_VERSION}


@router.get("/ready", summary="就绪探针（数据库与 Schema 版本）")
def ready(request: Request):
    engine = request.app.state.engine
    try:
        pragmas = read_pragmas(engine)
        with engine.connect() as conn:
            tables = [
                row[0]
                for row in conn.exec_driver_sql(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name NOT LIKE 'sqlite_%' AND name != 'alembic_version'"
                )
            ]
        details = {
            "status": "ok",
            "version": APP_VERSION,
            "database": {
                "journal_mode": pragmas["journal_mode"],
                "synchronous": pragmas["synchronous"],
                "foreign_keys": pragmas["foreign_keys"],
                "busy_timeout": pragmas["busy_timeout"],
                "user_version": pragmas["user_version"],
                "table_count": len(tables),
            },
        }
        if len(tables) < EXPECTED_TABLES:
            details["status"] = "migrating"
            return JSONResponse(status_code=503, content=details)
        return details
    except Exception as exc:  # pragma: no cover - 仅在数据库不可用时触发
        logger.exception("ready check failed")
        return JSONResponse(
            status_code=503,
            content={"status": "unavailable", "version": APP_VERSION,
                     "error": type(exc).__name__},
        )
