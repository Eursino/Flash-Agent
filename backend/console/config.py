"""Console 配置（环境变量 / .env）。敏感值只从环境读取，禁止硬编码（SEC-004）。"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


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
    runner_mode: str = "flash"

    @field_validator("session_secret")
    @classmethod
    def _secret_strength(cls, value: str) -> str:
        if len(value) < 32:
            raise ValueError("FA_SESSION_SECRET 至少 32 个字符")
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
