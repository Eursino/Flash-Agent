"""A-3（W4-3b R1 **安全 MINOR**）：``%`` 插值转义必须覆盖所有写 Alembic URL 的入口。

缺陷面
------
``alembic.config.Config.set_main_option("sqlalchemy.url", url)`` 写的是 configparser
的值，读回时走 ``BasicInterpolation``：URL 里只要有裸 ``%``（口令的百分号编码 ``%25``、
``options=-csearch_path%3D<schema>`` 之类），``command.upgrade`` 就抛

    ValueError: invalid interpolation syntax in '<整条 URL 含真实口令>' at position N

——既让迁移跑不起来，又把口令写进 stderr / CI 日志。

W4-3b 只修了主入口（``scripts/migrate_and_bootstrap.py``）与 ``tests/conftest.py``，
漏了两个旁路入口（R1 A-3 实测复现）：

* ``scripts/backup_restore_drill.py::alembic_upgrade``（运维演练脚本）
* ``tests/e2e/harness.py::ConsoleHarness.migrate``（E2E harness）

本文件的用例覆盖：公共转义实现的往返语义、两个旁路入口、以及「口令含 ``%``」的
**真角色端到端 exit 0 + 无泄漏**（复刻 R1 探针口径）。
"""

from __future__ import annotations

import importlib.util
import os
import secrets
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

import pytest
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.engine import make_url

from console.db.alembic_url import escape_alembic_url, set_alembic_url
from tests.conftest import PG_ADMIN_URL, pg_url_for_schema

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "migrate_and_bootstrap.py"
#: head 版迁移的 ``fa_*`` 表数（与 ``test_migrate_bootstrap_lock.EXPECTED_FA_TABLES`` 同口径）。
EXPECTED_FA_TABLES = 36


def _load_script(name: str):
    """按路径加载 ``scripts/<name>.py``（模块名带前缀，避免与任何包同名）。"""
    path = ROOT / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"w43c_script_{name}", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _fa_table_count(admin_engine, schema: str) -> int:
    with admin_engine.connect() as conn:
        return int(
            conn.execute(
                text(
                    "SELECT count(*) FROM information_schema.tables "
                    "WHERE table_schema = :schema AND table_name LIKE 'fa_%'"
                ),
                {"schema": schema},
            ).scalar_one()
        )


def _script_env(**overrides: str) -> dict[str, str]:
    """子进程环境（复刻 entrypoint：清 PYTHONPATH / 预检覆盖项）。"""
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    for key in ("FA_PG_MIN_SERVER_VERSION", "FA_PG_REQUIRED_EXTENSIONS"):
        env.pop(key, None)
    env["FA_ALLOW_INSECURE_PG"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.update(overrides)
    return env


# ---------------------------------------------------------------------------
# 1) 公共转义实现：往返语义
# ---------------------------------------------------------------------------


def test_escape_roundtrip_restores_original_url() -> None:
    """``%%`` 只作用于 configparser 占位值；读回必须逐字节等于原始 URL。"""
    url = (
        "postgresql+psycopg://usr:Ab%2512%25cd@db.example:5432/flashagent"
        "?options=-csearch_path%3Dt_abc&sslmode=disable"
    )
    cfg = Config(str(ROOT / "alembic.ini"))
    set_alembic_url(cfg, url)
    assert escape_alembic_url(url).count("%%") == url.count("%")
    # configparser 读回时把 %% 还原成 %，因此 ini 占位值与调用方传入的 URL 一致
    assert cfg.get_main_option("sqlalchemy.url") == url


def test_unescaped_url_is_what_leaks_the_password() -> None:
    """缺陷面 canary：**未转义**时 configparser 抛 ValueError，且异常文本含真实口令。

    这条不是在测我们自己的代码，而是钉住「为什么要转义」这个前提：如果哪天
    configparser/alembic 不再抛错，本文件的转义仍然无害，但这条会先失败提醒复核。
    """
    secret = "W43c%12%cd-Plain"
    url = f"postgresql+psycopg://usr:{quote(secret, safe='')}@db.example:5432/flashagent"
    cfg = Config(str(ROOT / "alembic.ini"))
    # 直接写裸值（复刻 W4-3b 之前的写法）：configparser 在 **set** 阶段就校验插值语法，
    # 因此异常（含整条 URL）在这里抛出 —— 正是 W4-3b 之前落到 stderr / CI 日志的路径。
    with pytest.raises(ValueError) as excinfo:
        cfg.set_main_option("sqlalchemy.url", url.replace("%%", "%"))
    assert "invalid interpolation syntax" in str(excinfo.value)
    assert quote(secret, safe="") in str(excinfo.value), "异常文本未含 URL → 缺陷面口径需复核"


def test_escape_is_idempotent_for_percent_free_urls() -> None:
    url = "postgresql+psycopg://usr:pw@127.0.0.1:5432/flashagent?sslmode=disable"
    assert escape_alembic_url(url) == url


# ---------------------------------------------------------------------------
# 2) 旁路入口（R1 A-3 的两个漏网点）
# ---------------------------------------------------------------------------


def test_backup_restore_drill_alembic_upgrade_escapes_percent(
    pg_schema: str, _pg_admin_engine, capsys: pytest.CaptureFixture[str]
) -> None:
    """``scripts/backup_restore_drill.py::alembic_upgrade`` 接受含 ``%`` 的 DSN。"""
    drill = _load_script("backup_restore_drill")
    db_url = pg_url_for_schema(pg_schema)
    assert "%" in db_url, "本用例依赖 options=-csearch_path%3D<schema> 的百分号编码"

    drill.alembic_upgrade(db_url)  # 基线写法在这里抛 ValueError（R1 A-3 实测）

    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert "invalid interpolation syntax" not in combined
    assert make_url(PG_ADMIN_URL).password not in combined
    assert _fa_table_count(_pg_admin_engine, pg_schema) == EXPECTED_FA_TABLES


def test_e2e_harness_migrate_escapes_percent(
    pg_schema: str, _pg_admin_engine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``tests/e2e/harness.py::ConsoleHarness.migrate`` 接受含 ``%`` 的 DSN。"""
    from tests.e2e.harness import ConsoleHarness

    harness = ConsoleHarness(tmp_path)
    harness.schema = pg_schema
    assert "%" in harness.database_url

    harness.migrate()  # 基线写法在这里抛 ValueError（R1 A-3 实测）

    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert "invalid interpolation syntax" not in combined
    assert make_url(PG_ADMIN_URL).password not in combined
    assert _fa_table_count(_pg_admin_engine, pg_schema) == EXPECTED_FA_TABLES


# ---------------------------------------------------------------------------
# 3) 端到端：「口令含 %」的真角色 → exit 0 + 无泄漏
# ---------------------------------------------------------------------------


def test_percent_password_role_end_to_end(pg_schema: str, _pg_admin_engine) -> None:
    """真角色 + 真 ``%`` 口令：迁移入口 exit 0、36 张表、输出无口令/无插值错误。

    复刻 R1 §A.5「端到端真角色」：新建 ``LOGIN`` 角色，口令含裸 ``%``（URL 里被百分号
    编码成 ``%25``）。W4-3b 之前的写法在此场景**同时**失败与泄漏。
    """
    role = "w43c_pct_" + secrets.token_hex(4)
    password = "W43c%12%cd-" + secrets.token_urlsafe(9)
    assert "%" in password and "'" not in password and "\\" not in password

    # 建角色用 psycopg 原始连接：``CREATE ROLE ... PASSWORD '...%...'`` 是工具语句，
    # 不支持绑定参数；而 SQLAlchemy 的 ``exec_driver_sql`` 会传空参数集，psycopg 随即
    # 把口令里的 ``%`` 当占位符（``only '%s', '%b', '%t' are allowed``）。原始连接不传
    # 参数即不做占位符解析，口令里的 ``%`` 原样进服务端（本用例正是要考这个字符）。
    raw = _pg_admin_engine.raw_connection()
    try:
        with raw.cursor() as cur:
            cur.execute(f'CREATE ROLE "{role}" LOGIN PASSWORD \'{password}\'')
        raw.commit()
    finally:
        raw.close()

    with _pg_admin_engine.begin() as conn:
        conn.exec_driver_sql(f'GRANT USAGE, CREATE ON SCHEMA "{pg_schema}" TO "{role}"')

    dsn = (
        make_url(pg_url_for_schema(pg_schema))
        .set(username=role, password=password)
        .render_as_string(hide_password=False)
    )
    encoded_pw = quote(password, safe="")
    assert "%25" in dsn, "口令里的 % 应被百分号编码进 URL"

    try:
        proc = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--database-url",
                dsn,
                "--admin-username",
                "admin",
                "--admin-password",
                "W43c-" + secrets.token_urlsafe(12),
            ],
            cwd=ROOT,
            env=_script_env(),
            capture_output=True,
            text=True,
            timeout=300,
        )
        combined = f"{proc.stdout}\n{proc.stderr}"
        assert proc.returncode == 0, combined[-4000:]
        assert "迁移完成：" in proc.stdout
        assert "invalid interpolation syntax" not in combined
        # 口令（原始 / 百分号编码形式）与整条 URL 都不得出现在输出里
        assert password not in combined
        assert encoded_pw not in combined
        assert dsn not in combined
        assert "执行 alembic upgrade" in proc.stdout
        assert _fa_table_count(_pg_admin_engine, pg_schema) == EXPECTED_FA_TABLES
    finally:
        # 清理：先 drop 掉 role 拥有的表（schema 由夹具删除，但 role 必须先解除所有权）
        with _pg_admin_engine.begin() as conn:
            conn.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{pg_schema}" CASCADE')
            conn.exec_driver_sql(f'DROP ROLE IF EXISTS "{role}"')
