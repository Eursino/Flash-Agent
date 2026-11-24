"""Console 配置（环境变量 / .env）。敏感值只从环境读取，禁止硬编码（SEC-004）。"""

from __future__ import annotations

import logging
from functools import lru_cache
from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from console.db.fsguard import parse_guard_switch

logger = logging.getLogger("flashagent.console.config")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="FA_", env_file=".env", extra="ignore")

    env: str = "development"
    log_level: str = "INFO"

    # 存储
    database_url: str = "sqlite:///./var/flash_agent_console.db"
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
    runner_mode: str = "flash"

    # 管理控制通道（需求 §7.5：15s 心跳 / 45s 离线阈值，均可配置）
    control_heartbeat_interval_seconds: float = 15.0
    control_offline_threshold_seconds: float = 45.0
    control_tick_interval_seconds: float = 0.5
    control_command_ttl_seconds: int = 60
    control_message_retention_seconds: int = 3600
    control_max_attempts: int = 2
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
        这里复用 ``fsguard.parse_guard_switch``，与运行期 ``guard_enabled()`` 的语义
        （无法识别 → 开启，fail-closed）保持一致；显式关闭仍是 ``0/false/no/off``。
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
