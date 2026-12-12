"""FastAPI 应用装配。"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from console.api.errors import install_error_handlers
from console.api.middleware import AuthMiddleware, RequestContextMiddleware
from console.api.openapi_contract import install_openapi_alignment
from console.api.routes import (
    auth,
    config_m2,
    configs,
    confirmations,
    control,
    enroll,
    fleet,
    governance,
    groups,
    health,
    jobs,
    ops,
    resources,
    runner_policy,
    runtime_self,
    secrets,
    skill_mounts,
    skills,
    test_cases,
    users,
)
from console.config import Settings, get_settings
from console.control import ControlHub, ControlPlane
from console.db.base import create_db_engine, create_session_factory
from console.db.dialect import get_profile
from console.security.ratelimit import LoginRateLimiter
from shared.logging_setup import configure_logging
from shared.protocols.providers import token_limits_snapshot
from shared.protocols.urls import redact_url

logger = logging.getLogger("flashagent.console")


def create_app(settings: Settings | None = None) -> FastAPI:
    # FIX-J3-P1：与 Runtime 同一口径 —— uvicorn 只配置自己的 logger，root 没有
    # handler 时应用 INFO 会被静默丢弃（运维只能看到访问日志）。部署环境
    # （镜像 ENV FA_LOG_LEVEL）装配，测试/本地未设置时 no-op。
    configure_logging("console")
    settings = settings or get_settings()
    settings.assert_production_safety()

    engine = create_db_engine(settings.database_url)
    profile = get_profile(engine)
    session_factory = create_session_factory(engine)
    hub = ControlHub(session_factory, settings)
    plane = ControlPlane(session_factory, settings, hub)

    @asynccontextmanager
    async def lifespan(app: FastAPI):  # noqa: ANN001, ANN202
        # fail-closed：热库（SQLite WAL）落在 NFS/SMB/FUSE 等网络盘上直接拒绝启动。
        # 放在启动事件而不是模块导入期：导入 ``console.main`` 不应触发 IO/环境判定，
        # 真正的启动（uvicorn / 容器 entrypoint / TestClient 上下文）才做检测。
        # 容器 entrypoint 还会在 alembic 迁移之前先跑一次 CLI 检测（连迁移都不写网络盘）。
        # v1.1：方言专属预检（SQLite=fsguard，PG=连通性/版本/扩展）由 profile 承担。
        startup = profile.verify_startup(
            engine,
            database_url=settings.database_url,
            fs_guard_enabled=settings.db_fs_guard_enabled,
        )
        # B-1（W3-6 R1 BLOCKER）：启动日志**只**打印脱敏后的 DSN。PG 是唯一发布目标，
        # DSN 必带口令 → 原来的原始 URL 会把口令写进容器日志/日志采集（设计 §8）。
        # 脱敏口径与 PG profile / 审计出口一致：`shared.protocols.urls.redact_url`
        # （保留 scheme/host/port/path 便于排障，抹掉 userinfo 与查询串）。
        logger.info(
            "FlashAgent Console 启动 env=%s db=%s",
            settings.env,
            redact_url(settings.database_url),
        )
        logger.info(
            "storage_profile=%s schema_version=%s write_gate=%s",
            startup["storage_profile"],
            startup["schema_version"],
            startup["write_gate"],
        )
        # t_9bd98757（MAJOR-2）：把**实际生效**的 token 上限与来源打出来 —— 运维能直接
        # 看出 .env / 环境变量到底有没有接上（source=env / env_file / default）。
        limits = token_limits_snapshot()
        logger.info(
            "token_limits input=%s(%s) output=%s(%s)",
            limits["input"]["value"],
            limits["input"]["source"],
            limits["output"]["value"],
            limits["output"]["source"],
        )
        if settings.control_enabled:
            await plane.start()
        try:
            yield
        finally:
            await plane.stop()
            await hub.close_all()
            engine.dispose()

    app = FastAPI(
        title="FlashAgent Console API",
        version="0.1.0",
        description="FlashAgent 管理控制面（FA-PRD-SRS-001 v1.0）",
        lifespan=lifespan,
        docs_url="/docs" if not settings.is_production else None,
        redoc_url="/redoc" if not settings.is_production else None,
        # MINOR-11：生产环境不暴露 OpenAPI 文档（原实现两个分支同值，等于生产也开放）。
        openapi_url="/openapi.json" if not settings.is_production else None,
    )
    app.state.settings = settings
    app.state.engine = engine
    app.state.session_factory = session_factory
    app.state.hub = hub
    app.state.plane = plane
    app.state.login_limiter = LoginRateLimiter(
        window_seconds=settings.login_rate_limit_window,
        max_failures=settings.login_rate_limit_max,
    )

    install_error_handlers(app, debug=not settings.is_production)

    # 顺序：先建立 request_id，再做认证（认证失败也能带 request_id）
    app.add_middleware(AuthMiddleware, settings=settings)
    app.add_middleware(RequestContextMiddleware)
    if settings.origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.origins,
            allow_credentials=True,
            allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
            allow_headers=["Content-Type", "X-CSRF-Token", "Idempotency-Key", "X-Request-ID"],
            expose_headers=["X-Request-ID", "X-Response-Time-ms"],
        )

    api_prefix = "/api/v1"
    app.include_router(health.router)
    app.include_router(auth.router, prefix=api_prefix)
    app.include_router(users.router, prefix=api_prefix)
    app.include_router(fleet.router, prefix=api_prefix)
    app.include_router(enroll.router, prefix=api_prefix)
    app.include_router(control.router, prefix=api_prefix)
    app.include_router(configs.router, prefix=api_prefix)
    app.include_router(config_m2.router, prefix=api_prefix)
    app.include_router(runner_policy.router, prefix=api_prefix)
    app.include_router(jobs.router, prefix=api_prefix)
    app.include_router(test_cases.router, prefix=api_prefix)
    app.include_router(ops.router, prefix=api_prefix)
    app.include_router(resources.router, prefix=api_prefix)
    app.include_router(skills.router, prefix=api_prefix)
    app.include_router(skill_mounts.router, prefix=api_prefix)
    app.include_router(secrets.router, prefix=api_prefix)
    app.include_router(runtime_self.router, prefix=api_prefix)
    app.include_router(confirmations.router, prefix=api_prefix)
    app.include_router(groups.router, prefix=api_prefix)
    app.include_router(governance.router, prefix=api_prefix)
    # MINOR-11 / INFO-04：契约与实机行为对齐（422 → 400 VALIDATION_ERROR、幂等键必填）。
    install_openapi_alignment(app)
    return app


# ASGI 入口（容器 CMD：``uvicorn console.main:app``）。
# v1.1 W4-6：``database_url`` 不再有 SQLite 默认值 —— 未配置 FA_DATABASE_URL 时
# 不在导入期构造 app（单测/离线工具会自己调 ``create_app(settings)``）；
# 生产/容器始终注入 FA_DATABASE_URL，因此入口行为不变。
app = create_app() if get_settings().database_url else None
