"""共享测试夹具：临时库（SQLite 过渡期 / 真实 PostgreSQL）+ 迁移 + FastAPI 客户端 + 登录辅助。

方言矩阵（v1.1 设计 §9.1，发布基线以 PG 全量为准）
--------------------------------------------------
- 默认 ``FA_TEST_DB_DIALECT=sqlite``：每个用例一个临时 SQLite 文件（v1.0 回归行为不变）；
- ``FA_TEST_DB_DIALECT=postgres`` + ``FA_TEST_PG_URL``：每个用例一个**独立 schema**
  （``t_<hex>``，结束 ``DROP SCHEMA CASCADE``），库内 ``public`` 一律不碰；
  - 用 URL 查询参数 ``options=-csearch_path=<schema>`` 让 alembic 与应用引擎都落在
    隔离 schema 里（``options`` 是 libpq 连接参数，psycopg 原样传给服务端）；
  - ``alembic`` 的 ``Config`` 走 configparser 插值，URL 里的 ``%`` 必须写成 ``%%``；
  - 测试库需已具备 ``vector`` 扩展（启动预检要求），由测试服务器/CI service 预装。
- 两条矩阵命令见 ``docs/evidence/v11_w3_5/`` 与 ``scripts/test_matrix.sh``：
  - SQLite 回归：``pytest -m "not pg_only"``；
  - PG 全量：``FA_TEST_DB_DIALECT=postgres FA_TEST_PG_URL=... pytest -m "not sqlite_only"``。
"""

from __future__ import annotations

import logging
import os
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

ORIGIN = "http://localhost:5173"
ADMIN_PASSWORD = "AdminPassw0rd!2026"
VIEWER_PASSWORD = "ViewerPassw0rd!2026"

#: 方言矩阵开关（设计 §9.1）。默认 sqlite = 过渡期回归；postgres = 发布基线全量。
DB_DIALECT = (os.environ.get("FA_TEST_DB_DIALECT") or "sqlite").strip().lower()
#: 真实 PG 连接串（CI service / 测试服务器 flashagent 库，需 createdb 之外的 CREATE 权限）。
PG_ADMIN_URL = (os.environ.get("FA_TEST_PG_URL") or "").strip()
#: 隔离 schema 前缀：便于人工识别与失败残留清理（``DROP SCHEMA ... CASCADE``）。
PG_TEST_SCHEMA_PREFIX = "t_"


def _command_available(env_var: str, default: str) -> bool:
    """``pg_dump``/``pg_restore`` 是否可执行（支持 ``FA_PG_*_BIN`` 的命令前缀）。"""
    import shutil

    raw = (os.environ.get(env_var) or "").strip()
    head = raw.split()[0] if raw else default
    return shutil.which(head) is not None


def pg_client_tools_available() -> bool:
    """PG 备份链路所需的客户端工具是否可用（``pg_dump`` + ``pg_restore``）。

    本机没有客户端工具时（开发容器），依赖「升级前自动备份」的用例应当
    **skip 而不是 failed**：跳过理由写明缺哪个工具，生产/CI 装好
    ``postgresql-client`` 后这些用例自动参与矩阵。
    """
    return _command_available("FA_PG_DUMP_BIN", "pg_dump") and _command_available(
        "FA_PG_RESTORE_BIN", "pg_restore"
    )


#: PG 矩阵下、缺客户端工具时用的跳过标记（SQLite 矩阵不生效）。
requires_pg_client_tools = pytest.mark.skipif(
    DB_DIALECT == "postgres" and not pg_client_tools_available(),
    reason="PG 升级/回滚链路需要 pg_dump/pg_restore（FA_PG_DUMP_BIN/FA_PG_RESTORE_BIN）",
)


@pytest.fixture(autouse=True)
def _default_probe_off(monkeypatch: pytest.MonkeyPatch):
    """单测默认关闭 last_good 主动探测（DEF-003）。

    单测里的 Provider 都是不可达的假地址（``mock-llm:8090`` 等），开启探测会让所有
    历史 last_good 用例失败。探测本身由 ``tests/test_def003_last_good_probe.py`` 用
    真实本地 HTTP 端点取证；E2E 同理在 harness 里显式关闭。生产默认开启。
    """
    monkeypatch.setenv("FA_LAST_GOOD_PROBE", "0")
    yield


@pytest.fixture(scope="session", autouse=True)
def _pg_matrix_env():
    """PG 矩阵的进程级环境：明文连接逃生阀 + 静音迁移日志。

    ``FA_ALLOW_INSECURE_PG=1`` 仅对测试服务器（192.168.112.55 非 localhost 且
    ``sslmode=disable``）生效，生产仍然 fail-closed（见 postgres profile 预检）。
    """
    if DB_DIALECT != "postgres":
        yield
        return
    previous = os.environ.get("FA_ALLOW_INSECURE_PG")
    os.environ["FA_ALLOW_INSECURE_PG"] = "1"
    previous_level = logging.getLogger("alembic").level
    logging.getLogger("alembic").setLevel(logging.WARNING)
    try:
        yield
    finally:
        logging.getLogger("alembic").setLevel(previous_level)
        if previous is None:
            os.environ.pop("FA_ALLOW_INSECURE_PG", None)
        else:
            os.environ["FA_ALLOW_INSECURE_PG"] = previous


def alembic_config(database_url: str) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "console" / "migrations"))
    # configparser 插值：URL 里的 %（例如 options=-csearch_path%3D...）必须转义。
    cfg.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
    return cfg


def upgrade(database_url: str, revision: str = "head") -> None:
    command.upgrade(alembic_config(database_url), revision)


def downgrade(database_url: str, revision: str = "base") -> None:
    command.downgrade(alembic_config(database_url), revision)


def pg_url_for_schema(schema: str, base_url: str | None = None) -> str:
    """把 ``FA_TEST_PG_URL`` 改写成「连接即 search_path=<schema>」的 URL。"""
    from sqlalchemy.engine import make_url

    url = make_url(base_url or PG_ADMIN_URL)
    return url.update_query_dict({"options": f"-csearch_path={schema}"}).render_as_string(
        hide_password=False
    )


@pytest.fixture(scope="session")
def _pg_admin_engine():
    """建/删 schema 用的管理连接（NullPool，session 结束释放）。"""
    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool

    if not PG_ADMIN_URL:
        pytest.fail("FA_TEST_DB_DIALECT=postgres 需要 FA_TEST_PG_URL（见 secret/pg.env）")
    engine = create_engine(PG_ADMIN_URL, poolclass=NullPool, future=True)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture()
def pg_schema(_pg_admin_engine) -> Iterator[str]:
    """每个用例一个隔离 schema；结束时 ``DROP SCHEMA ... CASCADE``（不碰 public）。"""
    if DB_DIALECT != "postgres":
        pytest.skip("当前矩阵为 SQLite（FA_TEST_DB_DIALECT != postgres）")
    name = PG_TEST_SCHEMA_PREFIX + uuid.uuid4().hex[:12]
    with _pg_admin_engine.begin() as conn:
        conn.exec_driver_sql(f'CREATE SCHEMA "{name}"')
    try:
        yield name
    finally:
        with _pg_admin_engine.begin() as conn:
            conn.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{name}" CASCADE')


@pytest.fixture()
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "console.db"


@pytest.fixture()
def db_url(request: pytest.FixtureRequest, db_path: Path) -> str:
    """数据库 URL：SQLite 文件（过渡期回归）或 PG 隔离 schema（发布基线）。"""
    if DB_DIALECT == "postgres":
        schema = request.getfixturevalue("pg_schema")
        return pg_url_for_schema(schema)
    return f"sqlite:///{db_path}"


@pytest.fixture()
def migrated_db(db_url: str) -> str:
    upgrade(db_url, "head")
    return db_url


@pytest.fixture()
def storage_dirs(tmp_path: Path) -> dict[str, Path]:
    backups = tmp_path / "backups"
    backups.mkdir()
    return {"backups": backups, "workspace": tmp_path / "workspace"}


@pytest.fixture()
def settings(migrated_db: str, storage_dirs: dict[str, Path]):
    from console.config import Settings

    return Settings(
        env="test",
        database_url=migrated_db,
        backup_dir=str(storage_dirs["backups"]),
        session_secret="test-secret-key-with-at-least-32-chars",
        session_ttl_seconds=3600,
        cookie_secure=False,
        allowed_origins=ORIGIN,
        login_rate_limit_window=60,
        login_rate_limit_max=5,
        bootstrap_admin_username="admin",
        bootstrap_admin_password=ADMIN_PASSWORD,
        # 存储类型守卫关闭：本工作区 /opt/data/projects 与 /opt/data/profiles 本身挂在
        # nfs4 上（单测临时库也落在 NFS），开启会让每个用例的 Console 启动失败。
        # 守卫逻辑与「NFS 拒绝启动」行为由 tests/test_fs_guard.py 用 mock statfs 覆盖；
        # 生产/测试服务器的本地盘部署不关这个开关。
        db_fs_guard_enabled=False,
    )


@pytest.fixture()
def app(settings):
    from console.main import create_app

    return create_app(settings)


@pytest.fixture()
def seeded(app):
    """初始化角色 + admin + viewer 用户。"""
    from console.db.bootstrap import bootstrap, ensure_admin
    from console.db.models import Role, User, UserRole
    from console.security.passwords import hash_password
    from shared.protocols.roles import RoleCode

    factory = app.state.session_factory
    with factory() as session:
        bootstrap(session, admin_username="admin", admin_password=ADMIN_PASSWORD)
        session.commit()

        from sqlalchemy import select

        viewer_role = session.scalar(select(Role).where(Role.code == RoleCode.VIEWER.value))
        user = User(
            id="viewer-1",
            username="viewer",
            display_name="观察者",
            password_hash=hash_password(VIEWER_PASSWORD),
            status="active",
            created_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z",
        )
        session.add(user)
        session.flush()
        session.add(
            UserRole(user_id=user.id, role_id=viewer_role.id, scope_type="global", scope_id="")
        )
        session.commit()
    return app


@pytest.fixture()
def client(seeded) -> TestClient:
    with TestClient(seeded, base_url="http://testserver") as test_client:
        yield test_client


def login(client: TestClient, username: str, password: str) -> str:
    """登录并返回 CSRF token（cookie 已写入 client）。"""
    response = client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password},
        headers={"Origin": ORIGIN},
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]["csrf_token"]


def auth_headers(csrf_token: str) -> dict[str, str]:
    return {"X-CSRF-Token": csrf_token, "Origin": ORIGIN}


@pytest.fixture()
def admin_headers(client: TestClient) -> dict[str, str]:
    return auth_headers(login(client, "admin", ADMIN_PASSWORD))


@pytest.fixture()
def viewer_headers(client: TestClient) -> dict[str, str]:
    return auth_headers(login(client, "viewer", VIEWER_PASSWORD))
