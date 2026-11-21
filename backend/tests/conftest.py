"""共享测试夹具：临时 SQLite 库 + 迁移 + FastAPI 客户端 + 登录辅助。"""

from __future__ import annotations

import sys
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


@pytest.fixture(autouse=True)
def _default_probe_off(monkeypatch: pytest.MonkeyPatch):
    """单测默认关闭 last_good 主动探测（DEF-003）。

    单测里的 Provider 都是不可达的假地址（``mock-llm:8090`` 等），开启探测会让所有
    历史 last_good 用例失败。探测本身由 ``tests/test_def003_last_good_probe.py`` 用
    真实本地 HTTP 端点取证；E2E 同理在 harness 里显式关闭。生产默认开启。
    """
    monkeypatch.setenv("FA_LAST_GOOD_PROBE", "0")
    yield


def alembic_config(database_url: str) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "console" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", database_url)
    return cfg


def upgrade(database_url: str, revision: str = "head") -> None:
    command.upgrade(alembic_config(database_url), revision)


def downgrade(database_url: str, revision: str = "base") -> None:
    command.downgrade(alembic_config(database_url), revision)


@pytest.fixture()
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "console.db"


@pytest.fixture()
def db_url(db_path: Path) -> str:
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
