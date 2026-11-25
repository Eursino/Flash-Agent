"""健康检查与就绪探针（C-01 Docker healthcheck 依赖）。"""

from __future__ import annotations

import logging
import os

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from console.db.dialect import get_profile

router = APIRouter(tags=["health"])
logger = logging.getLogger("flashagent.console")

APP_VERSION = "0.1.0"
# 0001 基线 25 张 + 0002 会话表 + 0004 灰度发布记录表 + 0005 artifact 状态 + 0006 channel 归属
# + 0007 高风险二次确认凭据 = 29 张业务表（DEF-012 快审 MINOR-04：此前写 27，
# 迁移链与 /ready 口径都已落后）。
# 0008 Runtime 标签 = 30 张；0009 只给 fa_canary_releases 加列（batch_size /
# batches_json / idempotency_key），表数不变。下界常量仍取 29：只迁到 0007 的
# 存量库在滚动升级期间不该被判 503。
# 判定仍是「下界」（len < EXPECTED_TABLES 才 503），旧库不会误报。
EXPECTED_TABLES = 29


@router.get("/health", summary="存活探针")
def health() -> dict:
    return {"status": "ok", "version": APP_VERSION}


@router.get("/ready", summary="就绪探针（数据库与 Schema 版本）")
def ready(request: Request):
    engine = request.app.state.engine
    profile = get_profile(engine)
    try:
        database = profile.health(engine)
        details = {
            "status": "ok",
            "version": APP_VERSION,
            # DEF-012 快审 INFO-02：镜像里没有 commit 号时，「运行中的容器是哪个 commit
            # 构建的」只能靠推断（77 vs 79 paths 那次就是这么卡的）。部署时注入
            # FA_BUILD_REVISION（构建参数/`--build-arg`），/ready 直接回显便于对账。
            "build_revision": os.environ.get("FA_BUILD_REVISION") or None,
            "database": database,
        }
        settings = getattr(request.app.state, "settings", None)
        storage = profile.capacity(
            engine,
            min_free=int(getattr(settings, "min_free_disk_bytes", 50 * 1024 * 1024))
            if settings is not None else None,
        )
        if storage is not None:
            storage["guard_enabled"] = bool(getattr(settings, "storage_guard_enabled", True))
            details["storage"] = storage
            if not storage["writable"] and storage["guard_enabled"]:
                # C-05：磁盘满时不再接受写入，就绪探针返回 503 让编排器摘流量
                details["status"] = "storage_full"
                return JSONResponse(status_code=503, content=details)
        if int(database["table_count"]) < EXPECTED_TABLES:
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
