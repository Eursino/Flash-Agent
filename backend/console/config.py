"""Console 配置（环境变量 / .env）。敏感值只从环境读取，禁止硬编码（SEC-004）。"""

from __future__ import annotations

import logging
from functools import lru_cache
from pathlib import Path

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from console.db.guard_switch import parse_guard_switch

logger = logging.getLogger("flashagent.console.config")


class ConfigValidationError(RuntimeError):
    """配置校验失败（**自带脱敏文案**，不经过 pydantic ``ValidationError``）。

    pydantic 的 ``ValidationError`` 会把 ``input_value`` 原样打进异常文本；``FA_DATABASE_URL``
    一旦误配（非法 scheme / 无法解析）就会把带口令的 URL 写进启动日志与容器 events。
    ``model_validator(mode="before")`` 里抛这个**非 ValueError** 的异常，pydantic 不再包装，
    异常文本只有我们写的 scheme 级说明。
    """



class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="FA_", env_file=".env", extra="ignore")

    env: str = "development"
    log_level: str = "INFO"

    # 存储（v1.1 W4-6：SQLite 退役，唯一受支持后端是 PostgreSQL + psycopg）
    # 无默认值：未显式配置 FA_DATABASE_URL 时 fail-closed（启动期报错），
    # 绝不回落到本地 SQLite 文件（v1.0 的默认部署形态已下线）。
    database_url: str = ""
    backup_dir: str = "./var/backups"

    # 会话与 Cookie
    session_secret: str = "dev-only-insecure-secret-change-me"
    session_ttl_seconds: int = 8 * 3600
    cookie_secure: bool = False
    cookie_domain: str = ""
    session_cookie_name: str = "fa_session"
    csrf_cookie_name: str = "fa_csrf"
    csrf_header_name: str = "X-CSRF-Token"
    # C-02：会话活跃时间节流写（秒）；0 表示每个请求都写（不推荐）
    session_touch_interval_seconds: float = 60.0

    # 安全
    allowed_origins: str = "http://localhost:5173,http://localhost:8000"
    login_rate_limit_window: int = 300
    login_rate_limit_max: int = 5
    max_request_body_bytes: int = 1_048_576

    # 引导
    bootstrap_admin_username: str | None = None
    bootstrap_admin_password: str | None = None

    # Runtime / 模型（开发期只允许 Mock）
    provider_base_url: str = "http://mock-llm:8090/v1"
    provider_model: str = "mock-small"
    provider_api_key: str = ""
    # CR-003：模型发现代理的默认上游超时（毫秒，可被请求级 timeout_ms 覆盖）
    provider_discovery_timeout_ms: int = 5000
    # t_9bd98757（MAJOR-2）：token 上限的 env —— `providers` 读取的实际来源是
    # ``shared.protocols.env_source``（进程环境变量 → .env → 默认值，每次现取），
    # 这里保留原始文本只是为了让 ``Settings()`` / 部署文档 / 启动日志能看见同一个值。
    # 故意用 ``str`` 而不是 ``int``：env 写错（``384K`` / ``abc``）时应当**告警并回落默认
    # 上限**（providers 的 fail-safe），而不是让 pydantic 校验把 Console 起不来。
    config_max_input_tokens: str | None = None
    config_max_output_tokens: str | None = None
    # 注册向导的**部署命令**（R6-P3-2）：命令由 Console 构造（shared/protocols/enrollment.py），
    # 前端只负责展示与复制，不再自己拼（否则前后端命令口径必然漂移）。
    # ``deployment_console_url`` 是**目标主机**要连的 Console 地址：容器化部署默认走 compose
    # 内网名；跨主机部署必须改成目标主机可达的 URL（如 http://192.168.112.55:18000）。
    deployment_console_url: str = "http://console:8000"
    # P3-4（v1.1 旅程缺陷）：默认镜像 tag **必须**是本次构建的版本 tag —— 历史默认的
    # ``:latest`` 在按版本 tag 发布的宿主上不存在，照抄部署命令即 ``pull access denied``。
    # 留空 = 由 ``_resolve_deployment_images`` 按 ``console/build_info.py`` 派生
    # （``FA_BUILD_VERSION`` → ``BUILD_VERSION`` → ``APP_VERSION``，永不 latest）。
    deployment_runtime_image: str = ""
    deployment_node_image: str = ""
    deployment_network: str = "flash-agent_default"
    #: Node 侧 ``FA_NODE_RUNTIME_CONTAINER`` 的默认值（必须等于 Runtime 容器 --name）。
    deployment_runtime_container: str = "flash-agent-runtime"
    #: F1 §4.6（v1.2 W2-5）：Node 可承载的 Runtime 数上限的 **Console 侧预检值**。
    #: Node 未在 HELLO 里上报容量，故按部署配置判定；Node 侧最终闸门仍是
    #: ``FA_NODE_MAX_RUNTIMES``（默认 3），两处默认值保持一致。
    node_default_capacity: int = 3
    # engine 维度（flash / native），**不是**执行 mode（``runner.mode`` ∈
    # direct/fast_tool/complex，见 shared/protocols/config_schema.py 与 RT-001 启动校验）。
    # 旧名 ``runner_mode`` 把「引擎」误读成「执行模式」，且当前无任何代码消费者。
    runner_engine: str = "flash"

    # 管理控制通道（需求 §7.5：15s 心跳 / 45s 离线阈值，均可配置）
    control_heartbeat_interval_seconds: float = 15.0
    control_offline_threshold_seconds: float = 45.0
    control_tick_interval_seconds: float = 0.5
    control_command_ttl_seconds: int = 60
    control_message_retention_seconds: int = 3600
    control_max_attempts: int = 2
    # MAJOR-1（AUD-005 审查 R1）：设备**明确拒绝应用**（CONFIG_FAILED）后的重试策略。
    # 旧行为是每个 tick 无退避重推同一版本（3 tick = 3 次，无上限；审计表 append-only
    # 会被逐 tick 灌满）。现在按 (runtime, desired_version) 记失败次数：
    # 第 n 次失败后等待 ``base * factor**(n-1)``（上限 ``retry_max_seconds``）再推，
    # 达到 ``max_apply_attempts`` 次即停止重推并落明确失败态 + 审计告警；
    # 期望版本变化（新修复版 / 回滚）时计数归零，自愈路径不受影响。
    control_config_max_apply_attempts: int = 3
    control_config_retry_base_seconds: float = 2.0
    control_config_retry_backoff_factor: float = 2.0
    control_config_retry_max_seconds: float = 60.0
    control_enabled: bool = True
    # 遥测聚合粒度（需求 §8.4：按分钟/5 分钟聚合）
    metrics_bucket_seconds: int = 60
    metrics_retention_days: int = 30
    # C-05：磁盘空间不足时 fail-closed（写请求直接 507，而不是假装成功）
    min_free_disk_bytes: int = 50 * 1024 * 1024
    storage_guard_enabled: bool = True
    # 存储类型守卫：热库落在网络文件系统（NFS/SMB/FUSE…）时拒绝启动（fail-closed）。
    # 见 console/db/fsguard.py；仅在确认安全的特殊环境下才可关闭。
    db_fs_guard_enabled: bool = True

    # SEC-007：高风险操作二次确认。凭据默认 5 分钟过期。
    # ``confirmation_require_second_approver=True`` 时开启四眼原则：
    # 确认人不能是发起人（单管理员的小部署保持 False，用一次性 token 做二次确认）。
    confirmation_ttl_seconds: int = 300
    confirmation_require_second_approver: bool = False

    # CFG-008：灰度批次的应用观察窗口（秒）。批次已下发但成员迟迟不回报 applied
    # 超过该时长 → advance 判定该批失败（stop_reason=MEMBER_APPLY_TIMEOUT:<id>），
    # 灰度不会永驻 expanding。
    canary_apply_timeout_seconds: int = 1800

    @field_validator("canary_apply_timeout_seconds")
    @classmethod
    def _positive_canary_timeout(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("灰度应用观察窗口必须为正数")
        return value

    @field_validator("control_heartbeat_interval_seconds", "control_offline_threshold_seconds")
    @classmethod
    def _positive_interval(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("控制通道时间参数必须为正数")
        return value

    @field_validator(
        "control_config_retry_base_seconds",
        "control_config_retry_max_seconds",
    )
    @classmethod
    def _positive_backoff(cls, value: float) -> float:
        # 退避窗口必须为正：0 会退化成「无退避」（正是本次要修的缺陷）。
        if value <= 0:
            raise ValueError("配置重试退避时间必须为正数")
        return value

    @field_validator("control_config_retry_backoff_factor")
    @classmethod
    def _backoff_factor(cls, value: float) -> float:
        # <1 的倍率会让重试间隔递减（等于变相高频重推），只接受 >= 1。
        if value < 1:
            raise ValueError("配置重试退避倍率必须 >= 1")
        return value

    @field_validator("control_config_max_apply_attempts")
    @classmethod
    def _require_upper_bound(cls, value: int) -> int:
        # 上限至少 1：0 会让「一次都不下发」把自愈路径也堵死。
        if value < 1:
            raise ValueError("配置应用重试上限至少为 1")
        return value

    @model_validator(mode="after")
    def _resolve_deployment_images(self) -> Settings:
        """P3-4：部署命令镜像引用 = ``<repo>:<构建版本 tag>``（永不 ``latest``）。

        ``FA_DEPLOYMENT_RUNTIME_IMAGE`` / ``FA_DEPLOYMENT_NODE_IMAGE`` 显式配置优先；
        留空则按 ``console/build_info.py`` 派生（与发布镜像 tag 同源）。落成 ``latest``
        或非法引用时**启动期 fail-closed** —— 否则注册向导会产出一条必然 pull 失败的
        部署命令（v1.1 现场：宿主只有 ``flash-agent-runtime:36d48994``，没有 ``latest``）。
        """
        from console.build_info import default_deployment_image

        def _reject_latest(field: str, value: str) -> None:
            # 只拦「P3-4 这一类」：``latest`` 或无 tag（``validate_image`` 会连带端口的
            # registry 引用 ``registry.internal:5000/...`` 一起拒，那个是它自身的已知口径，
            # 不在本卡范围；部署镜像必须按固定版本 tag 才允许出命令）。
            last = value.rsplit("/", 1)[-1]
            if value.endswith(":latest") or (":" not in last and "@sha256:" not in value):
                raise ConfigValidationError(
                    f"{field.upper()} 必须使用固定版本 tag（禁止 latest / 无 tag）："
                    "目标主机按版本 tag 发布镜像，latest 不存在时 pull 会直接失败（P3-4）"
                )

        for field, repository in (
            ("deployment_runtime_image", "flash-agent-runtime"),
            ("deployment_node_image", "flash-agent-node"),
        ):
            value = (getattr(self, field) or "").strip()
            if not value:
                value = default_deployment_image(repository)
            _reject_latest(field, value)
            if value != getattr(self, field):
                setattr(self, field, value)
        return self

    @model_validator(mode="after")
    def _require_postgresql_url(self) -> Settings:
        """v1.1 W4-6：只接受 PostgreSQL URL（SQLite 已退役，fail-closed）。

        报错**不回显完整 URL**（可能含口令）。这里走 ``model_validator(mode="after")``
        而不是 ``field_validator``：pydantic 的 ``ValidationError`` 会把 ``input_value``
        （原文 URL）打进异常文本，与 docstring 的「内容不回显」相矛盾（W4-6 R1 m-2）。
        ``ConfigValidationError`` 是 ``RuntimeError`` 而非 ``ValueError``，pydantic 不包装，
        异常文本只有下面写的方言级说明；``mode="after"`` 也保证环境变量来源的值同样被校验。

        存量 SQLite 库的导入是离线工具 ``scripts/migrate_sqlite_to_pg.py --upgrade-source``，
        与运行期配置无关。
        """
        from sqlalchemy.engine import make_url

        raw = (self.database_url or "").strip()
        if not raw:
            # 允许「未配置」在这里存在（单测/离线工具会先构造 Settings 再显式传 URL）；
            # 真正的 fail-closed 发生在建引擎处（create_db_engine → 方言 registry 抛错），
            # 生产入口必然先建引擎，因此不会带着空 URL 跑起来。
            return self
        try:
            scheme = make_url(raw).get_backend_name()
        except Exception as exc:  # noqa: BLE001 - 解析失败一律 fail-closed
            raise ConfigValidationError(
                "FA_DATABASE_URL 无法解析为合法 URL（内容不回显）"
            ) from exc
        if scheme != "postgresql":
            raise ConfigValidationError(
                f"不支持的数据库方言 {scheme!r}：v1.1 起唯一受支持后端是 PostgreSQL"
                "（SQLite 已退役；历史库导入见 scripts/migrate_sqlite_to_pg.py --upgrade-source）"
            )
        if raw != self.database_url:
            self.database_url = raw
        return self

    @field_validator("session_secret")
    @classmethod
    def _secret_strength(cls, value: str) -> str:
        if len(value) < 32:
            raise ValueError("FA_SESSION_SECRET 至少 32 个字符")
        return value

    @field_validator("db_fs_guard_enabled", mode="before")
    @classmethod
    def _fs_guard_switch(cls, value: object) -> object:
        """空值/非法值 → WARNING + 按「开启」处理（复审 MINOR-04）。

        起因：compose 里写 ``FA_DB_FS_GUARD_ENABLED=``（占位未填）会让 pydantic 在
        模块导入期抛 ``ValidationError``，进程直接起不来，且报错是 pydantic 内部文案。
        这里复用 ``guard_switch.parse_guard_switch``，与运行期 ``guard_enabled()`` 的语义
        （无法识别 → 开启，fail-closed）保持一致；显式关闭仍是 ``0/false/no/off``。
        v1.1 W3-7：解析逻辑在 ``console.db.guard_switch``（方言中立的小模块），运行时
        配置不再 import SQLite 专属的 ``console.db.fsguard``。
        """
        if isinstance(value, bool):
            return value
        if value is None:
            return True
        if isinstance(value, str):
            parsed = parse_guard_switch(value)
            if parsed is not None:
                return parsed
            logger.warning(
                "FA_DB_FS_GUARD_ENABLED=%r 无法识别，按「开启」处理（存储守卫 fail-closed）",
                value,
            )
            return True
        return value

    @property
    def origins(self) -> list[str]:
        return [item.strip() for item in self.allowed_origins.split(",") if item.strip()]

    @property
    def is_production(self) -> bool:
        return self.env.lower() in {"production", "prod"}

    def assert_production_safety(self) -> None:
        """生产环境拒绝明显不安全的默认值。"""
        if not self.is_production:
            return
        problems: list[str] = []
        if "dev-only" in self.session_secret or "insecure" in self.session_secret:
            problems.append("FA_SESSION_SECRET 仍为开发默认值")
        if not self.cookie_secure:
            problems.append("生产环境必须设置 FA_COOKIE_SECURE=true")
        if problems:
            raise RuntimeError("生产环境配置不安全: " + "; ".join(problems))


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def reset_settings_cache() -> None:
    get_settings.cache_clear()


def ensure_dir(path: str | Path) -> Path:
    resolved = Path(path)
    resolved.mkdir(parents=True, exist_ok=True)
    return resolved
