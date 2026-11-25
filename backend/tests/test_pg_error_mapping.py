"""错误映射接入 / 凭据脱敏 / 迁移 head fail-closed（v1.1 W3-6 R1 修复门禁）。

本文件对着前序审查 `docs/code_review_report_v11_w3_r1.md` 的三项：

- **M-1（MAJOR）**：`map_db_error` / `run_with_retry` 曾是死代码 —— API 层只认
  ``sqlite3.Error``，PG 的 ``53100/53300/57P03/57014`` 全部落 500。这里的门禁在
  **API 层**（profile 层门禁见 ``test_pg_profile.py`` / ``test_dialect_registry.py``），
  并断言生产调用点存在（反死代码）。
- **B-1（BLOCKER）**：启动日志不得出现 DSN 口令（`console/main.py`）。
- **m-3（MINOR）**：alembic 脚本链 head 解析失败必须 **fail-closed**（拒绝启动），
  不能静默跳过 head 比对。

方言矩阵：除标 ``pg`` 的用例（需要 ``FA_TEST_PG_URL``，SQLite 矩阵下 skip）外，
全部在两条矩阵都跑 —— 错误分类按**异常自身**判驱动族，不依赖当前连接的方言。
"""

from __future__ import annotations

import ast
import contextlib
import logging
import sqlite3
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError as SqlalchemyOperationalError

from console.api.errors import install_error_handlers
from console.db.errors import DbErrorKind, classify

ROOT = Path(__file__).resolve().parents[1]


# --------------------------------------------------------------------- helpers


def _wrapped(orig: BaseException) -> SqlalchemyOperationalError:
    """SQLAlchemy 包装后的驱动异常 —— API 层真实拿到的形状（``orig`` 才是驱动异常）。"""
    return SqlalchemyOperationalError("SELECT 1", None, orig)


def _app_raising(exc: BaseException) -> FastAPI:
    """装**生产**异常处理器的最小 app（只验证处理器，不引入业务路由）。"""
    app = FastAPI()
    install_error_handlers(app)

    @app.get("/boom")
    def boom() -> dict[str, str]:  # noqa: ANN202
        raise exc

    return app


def _get(exc: BaseException):
    return TestClient(_app_raising(exc)).get("/boom")


# --------------------------------------------------- M-1: API 层 507 / 503 映射


@pytest.mark.parametrize(
    ("sqlstate", "kind", "status", "code"),
    [
        ("53100", DbErrorKind.DISK_FULL, 507, "STORAGE_FULL"),
        ("53200", DbErrorKind.DISK_FULL, 507, "STORAGE_FULL"),
        ("53300", DbErrorKind.BUSY, 503, "DB_BUSY"),
        ("57014", DbErrorKind.BUSY, 503, "DB_BUSY"),
        ("57P03", DbErrorKind.UNAVAILABLE, 503, "DB_UNAVAILABLE"),
        # 40001 走到 API 层说明 run_with_retry 的有界重试已经耗尽 → 503（不是 500）
        ("40001", DbErrorKind.CONFLICT_RETRY, 503, "DB_BUSY"),
        ("40P01", DbErrorKind.CONFLICT_RETRY, 503, "DB_BUSY"),
    ],
)
def test_pg_driver_errors_map_to_507_503(
    sqlstate: str, kind: DbErrorKind, status: int, code: str
) -> None:
    """真实 psycopg 异常类（驱动未连库也能构造）→ API 层 507/503，而不是 500。"""
    psycopg = pytest.importorskip("psycopg")
    driver = psycopg.errors.lookup(sqlstate)(f"probe {sqlstate}")

    # 驱动原始异常与 SQLAlchemy 包装异常都要分类一致
    assert classify(driver) is kind
    wrapped = _wrapped(driver)
    assert classify(wrapped) is kind

    response = _get(wrapped)
    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code
    if status == 503:
        assert response.headers.get("Retry-After")
        assert response.json()["error"]["details"]["retryable"] is True
    else:
        assert response.json()["error"]["details"]["retryable"] is False


def test_pg_unknown_error_still_500() -> None:
    """不做过度映射：普通错误（42P01 表不存在）仍是 500 INTERNAL_ERROR。"""
    psycopg = pytest.importorskip("psycopg")
    driver = psycopg.errors.lookup("42P01")("probe 42P01")
    assert classify(driver) is DbErrorKind.UNKNOWN
    response = _get(_wrapped(driver))
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "INTERNAL_ERROR"


@pytest.mark.parametrize(
    ("message", "status", "code"),
    [
        ("database is locked", 503, "DB_BUSY"),
        ("database or disk is full", 507, "STORAGE_FULL"),
    ],
)
def test_sqlite_behaviour_is_unchanged(message: str, status: int, code: str) -> None:
    """过渡期 SQLite 语义不回退：裸异常与 SQLAlchemy 包装异常映射一致。"""
    bare = sqlite3.OperationalError(message)
    assert classify(bare) is (DbErrorKind.BUSY if status == 503 else DbErrorKind.DISK_FULL)
    for exc in (bare, _wrapped(bare)):
        response = _get(exc)
        assert response.status_code == status, response.text
        assert response.json()["error"]["code"] == code


def test_unknown_exception_is_not_mapped_to_db_semantics() -> None:
    """非数据库异常不得被 classify 误判（否则任何 500 都会变成 503/507）。"""
    assert classify(RuntimeError("not a db error")) is DbErrorKind.UNKNOWN


@pytest.mark.pg_only
def test_real_pg_statement_timeout_is_503_not_500(pg_schema: str) -> None:
    """真实 PG 触发 ``57014``（statement_timeout）→ API 返回 503（旧实现 500）。"""
    pytest.importorskip("psycopg")
    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool

    from tests.conftest import pg_url_for_schema

    engine = create_engine(pg_url_for_schema(pg_schema), poolclass=NullPool)
    try:
        # 先确认服务端真的会产生 57014（不是构造出来的假异常）
        with engine.connect() as conn:
            conn.exec_driver_sql("SET statement_timeout = 60")
            with pytest.raises(Exception) as captured:  # noqa: B017 - 真实驱动异常
                conn.exec_driver_sql("SELECT pg_sleep(1)")
        assert str(getattr(captured.value, "orig", captured.value).sqlstate) == "57014"
        assert classify(captured.value) is DbErrorKind.BUSY

        def operation() -> None:
            # 必须在同一个线程里 SET + 查询（psycopg 连接不做跨线程并发使用）
            with engine.connect() as conn:
                conn.exec_driver_sql("SET statement_timeout = 60")
                conn.exec_driver_sql("SELECT pg_sleep(1)")

        response = _get_for(operation)
    finally:
        engine.dispose()

    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "DB_BUSY"


def _get_for(operation):  # noqa: ANN001, ANN202 - 探针用
    app = FastAPI()
    install_error_handlers(app)

    @app.get("/boom")
    def boom() -> dict[str, str]:  # noqa: ANN202
        operation()
        return {"ok": "unreachable"}

    return TestClient(app).get("/boom")


# --------------------------------------- M-1: 重试/映射的生产调用点（反死代码）


def _call_sites(name: str) -> list[str]:
    """业务代码里对 ``name`` 的**调用点**（排除测试与迁移脚本）。"""
    sites: list[str] = []
    for path in sorted(ROOT.glob("**/*.py")):
        parts = set(path.relative_to(ROOT).parts)
        if parts & {"tests", "migrations", ".venv", "var"}:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:  # pragma: no cover - 仓库内文件应当可解析
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            called = getattr(func, "id", None) or getattr(func, "attr", None)
            if called == name:
                sites.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    return sites


def test_map_db_error_and_run_with_retry_have_production_call_sites() -> None:
    """M-1 反死代码门禁：分类与有界重试必须真的被生产代码调用。"""
    retry_sites = _call_sites("run_with_retry")
    assert retry_sites, "run_with_retry 没有生产调用点（40001 有界重试仍是死代码）"
    assert any("telemetry_service" in site for site in retry_sites), retry_sites

    map_sites = _call_sites("map_db_error")
    assert map_sites, "map_db_error 没有生产调用点（错误映射仍是死代码）"
    assert any("console/db/errors.py" in site for site in map_sites), map_sites

    # API 层统一消费点
    classify_sites = _call_sites("classify")
    assert any("console/api/errors.py" in site for site in classify_sites), classify_sites


def test_ingest_batch_uses_unified_upsert_entrypoint(app, monkeypatch) -> None:  # noqa: ANN001
    """m-1：``ingest_batch`` 走 ``upsert_statement`` 唯一入口（不再就地拼 upsert）。"""
    import uuid

    from console.db.models import MetricSample, Runtime
    from console.services import telemetry_service

    runtime_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        db.add(
            Runtime(
                id=runtime_id,
                name=f"rt-{runtime_id[:8]}",
                status="online",
                created_at="2026-11-25T00:00:00Z",
                updated_at="2026-11-25T00:00:00Z",
            )
        )
        db.commit()

    calls: list[object] = []
    real_upsert_statement = telemetry_service.upsert_statement

    def spy(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        calls.append(kwargs.get("index_elements"))
        return real_upsert_statement(*args, **kwargs)

    monkeypatch.setattr(telemetry_service, "upsert_statement", spy)

    sample = {
        "bucket_start": "2026-11-25T01:00:07Z",
        "sample_count": 2,
        "success_count": 2,
        "error_count": 0,
        "ttft_p95_ms": 120,
    }
    with app.state.session_factory() as db:
        first = telemetry_service.ingest_batch(db, runtime_id=runtime_id, samples=[sample])
        second = telemetry_service.ingest_batch(
            db, runtime_id=runtime_id, samples=[{**sample, "sample_count": 3}]
        )
        db.commit()
        rows = db.query(MetricSample).filter(MetricSample.runtime_id == runtime_id).all()

    assert first["accepted"] == 1 and second["accepted"] == 1
    # 每次样本都必须经过唯一入口（一次一批 = 一次调用）
    assert len(calls) == 2, calls
    # 语义不回退：同桶累加而不是新增一行
    assert len(rows) == 1
    assert rows[0].sample_count == 5


# ------------------------------------------------- B-1: 启动日志不得带口令


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


@contextlib.contextmanager
def _captured_console_logs():  # noqa: ANN202
    """挂在 ``flashagent.console`` 上的收集器（不依赖 caplog / root propagate）。

    全量套件里其它用例可能已经把该 logger ``disabled`` 掉、关掉 ``propagate`` 或全局
    ``logging.disable(...)``（实测 ``caplog.text`` 会是空串）→ 捕获期间临时修正，
    退出时全部还原。
    """
    logger = logging.getLogger("flashagent.console")
    handler = _Capture()
    previous = (logger.disabled, logger.level, logging.root.manager.disable)
    logger.addHandler(handler)
    try:
        logger.disabled = False
        logger.setLevel(logging.DEBUG)
        logging.disable(logging.NOTSET)
        yield handler
    finally:
        logger.removeHandler(handler)
        logger.disabled = previous[0]
        logger.setLevel(previous[1])
        logging.disable(previous[2])


def test_startup_log_uses_redacted_dsn(settings) -> None:  # noqa: ANN001
    """B-1：启动日志的 ``db=`` 必须是脱敏 DSN（无 userinfo/查询串/口令）。"""
    from sqlalchemy.engine import make_url

    from console.main import create_app
    from shared.protocols.urls import redact_url

    with _captured_console_logs() as handler:
        app = create_app(settings)
        with TestClient(app):
            pass

    startup_lines = [line for line in handler.messages if "FlashAgent Console 启动" in line]
    assert startup_lines, handler.messages
    line = startup_lines[-1]
    assert redact_url(settings.database_url) in line

    password = make_url(settings.database_url).password
    if password:
        # PG 矩阵：DSN 内嵌真实口令 → 启动日志必须 0 命中
        assert password not in line
    dsn_part = line.split("db=", 1)[1]
    assert "@" not in dsn_part, dsn_part  # userinfo 整体抹掉
    assert "sslmode" not in dsn_part, dsn_part  # 查询串整体折成 …


# ------------------------------------------- m-3: alembic head 解析 fail-closed


def test_alembic_expected_head_raises_when_script_chain_unparsable(monkeypatch) -> None:  # noqa: ANN001
    """m-3：脚本链不可解析 → 抛 AlembicHeadUnavailableError（不是返回 None）。"""
    import alembic.script

    from console.db.dialect import postgres as pg_profile

    def boom(cls, config):  # noqa: ANN001, ANN202 - 模拟迁移脚本目录损坏
        raise RuntimeError("script directory missing")

    monkeypatch.setattr(alembic.script.ScriptDirectory, "from_config", classmethod(boom))
    with pytest.raises(pg_profile.AlembicHeadUnavailableError):
        pg_profile._alembic_expected_head()


@pytest.mark.pg_only
def test_startup_refuses_when_alembic_head_unknown(migrated_db: str, monkeypatch) -> None:  # noqa: ANN001
    """m-3：预检拿不到 head 判据 → 拒绝启动（不是跳过 head 比对）。"""
    from console.db.dialect import postgres as pg_profile

    engine = pg_profile.POSTGRES_PROFILE.create_engine(migrated_db)
    try:
        def broken() -> str:
            # 与生产消息同口径（test_alembic_expected_head_raises_... 断言真实文案）
            raise pg_profile.AlembicHeadUnavailableError(
                "无法解析 alembic 迁移脚本 head（fail-closed）：探针注入"
            )

        monkeypatch.setattr(pg_profile, "_alembic_expected_head", broken)
        with pytest.raises(pg_profile.PostgresStartupError) as captured:
            pg_profile.POSTGRES_PROFILE.verify_startup(
                engine, database_url=migrated_db, fs_guard_enabled=False
            )
    finally:
        engine.dispose()

    failures = "\n".join(captured.value.failures)
    assert "alembic" in failures
    assert "fail-closed" in failures


# ----------------------------------------------- m-2: 非空目标库判定（非 fa_ 对象）


def test_reject_occupied_target_covers_non_fa_objects() -> None:
    """m-2：非空判定不止 ``fa_`` 表 —— 序列/枚举类型/非 fa_ 表都算占用。"""
    from console.db.backup import BackupError, _reject_occupied_target

    # 空库放行
    _reject_occupied_target("probe", {"表": [], "序列": [], "枚举类型": []})

    for occupied in (
        {"表": ["fa_users"], "序列": [], "枚举类型": []},
        {"表": ["stranger_table"], "序列": [], "枚举类型": []},
        {"表": [], "序列": ["stranger_seq"], "枚举类型": []},
        {"表": [], "序列": [], "枚举类型": ["stranger_enum"]},
    ):
        with pytest.raises(BackupError) as captured:
            _reject_occupied_target("probe", occupied)
        message = str(captured.value)
        assert "非空" in message
        assert "拒绝覆盖" in message


@pytest.mark.pg_only
def test_occupied_objects_sees_non_fa_table_sequence_and_enum(pg_schema: str) -> None:
    """m-2 的真实 SQL：``_occupied_objects`` 能看见非 ``fa_`` 的表/序列/枚举类型。"""
    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool

    from console.db.backup import BackupError, _occupied_objects, _reject_occupied_target
    from tests.conftest import pg_url_for_schema

    engine = create_engine(pg_url_for_schema(pg_schema), poolclass=NullPool)
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql("CREATE TABLE stranger_table (id integer)")
            conn.exec_driver_sql("CREATE SEQUENCE stranger_seq")
            conn.exec_driver_sql("CREATE TYPE stranger_enum AS ENUM ('a', 'b')")

        with engine.connect() as conn:
            occupied = _occupied_objects(conn, schema=pg_schema)

        assert occupied["表"] == ["stranger_table"]
        assert occupied["序列"] == ["stranger_seq"]
        assert occupied["枚举类型"] == ["stranger_enum"]
        with pytest.raises(BackupError, match="非空"):
            _reject_occupied_target("probe", occupied)
    finally:
        engine.dispose()
