"""配置校验脱敏（W4-6 R1 m-2）：``FA_DATABASE_URL`` 误配时异常文本不得回显口令 URL。

pydantic 的 ``ValidationError`` 会把 ``input_value`` 打进异常文本，旧实现（``field_validator``
+ ``ValueError``）因此把带口令的 URL 写进启动日志/容器 events。修复后走
``model_validator(mode="after")`` + ``ConfigValidationError(RuntimeError)``：
pydantic 不包装非 ``ValueError``，异常只剩方言级说明（scheme 可回显，便于排障）。
"""

from __future__ import annotations

import pytest

from console.config import ConfigValidationError, Settings

#: 口令样本（断言它绝不出现在异常文本里）。
SECRET = "S3kret-db-pw-9f2c"


def _assert_no_echo(text: str) -> None:
    assert SECRET not in text, text
    assert "input_value" not in text, text
    assert "S3kret" not in text, text


def test_non_postgres_url_error_is_redacted(monkeypatch: pytest.MonkeyPatch) -> None:
    """非法 scheme：只报方言，不回显带口令 URL（环境变量来源同样走这条路径）。"""
    monkeypatch.setenv("FA_DATABASE_URL", f"mysql://fa_user:{SECRET}@db.example:3306/flashagent")
    with pytest.raises(ConfigValidationError) as excinfo:
        Settings(_env_file=None)
    text = str(excinfo.value)
    _assert_no_echo(text)
    assert "不支持的数据库方言" in text
    assert "'mysql'" in text  # scheme 保留：排障必需，且不含凭据


def test_unparsable_url_error_is_redacted(monkeypatch: pytest.MonkeyPatch) -> None:
    """无法解析的 URL：异常文本只有通用说明，不带上原文。"""
    monkeypatch.setenv("FA_DATABASE_URL", f"postgresql://fa_user:{SECRET}@[::bad/db")
    with pytest.raises(ConfigValidationError) as excinfo:
        Settings(_env_file=None)
    _assert_no_echo(str(excinfo.value))
    assert "无法解析为合法 URL" in str(excinfo.value)


def test_kwargs_source_is_redacted_too() -> None:
    """``Settings(database_url=...)`` 直传同样脱敏（离线工具/测试构造路径）。"""
    with pytest.raises(ConfigValidationError) as excinfo:
        Settings(database_url=f"mysql://fa_user:{SECRET}@db.example/db", _env_file=None)
    _assert_no_echo(str(excinfo.value))


def test_sqlite_url_stays_fail_closed_with_redacted_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """SQLite 已退役：运行期配置仍 fail-closed，提示指向离线导入工具且不回显 URL。"""
    monkeypatch.setenv("FA_DATABASE_URL", "sqlite:////data/flash_agent_console.db")
    with pytest.raises(ConfigValidationError) as excinfo:
        Settings(_env_file=None)
    text = str(excinfo.value)
    assert "SQLite 已退役" in text
    assert "--upgrade-source" in text
    assert "flash_agent_console.db" not in text


def test_valid_postgresql_url_and_empty_are_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    """合法 PG URL 通过（含首尾空白裁剪）；未配置仍允许（真正 fail-closed 在建引擎处）。"""
    monkeypatch.setenv("FA_DATABASE_URL", "  postgresql+psycopg://fa:xyzzy@db:5432/flashagent  ")
    settings = Settings(_env_file=None)
    assert settings.database_url == "postgresql+psycopg://fa:xyzzy@db:5432/flashagent"

    monkeypatch.setenv("FA_DATABASE_URL", "")
    assert Settings(_env_file=None).database_url == ""
