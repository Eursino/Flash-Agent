"""DEF-016 修复验证探针：密钥引用查询端点（真实 Console HTTP 服务，非进程内假调用）。

人类实测缺陷：密钥被 Channel 经 ``secret_ref_id`` 引用，Console 却显示「无绑定，可安全
删除」。修复前 ``secret_referrers()`` 只服务于删除守卫，没有任何查询端点，UI 无从展示。

本探针起**真实 uvicorn Console**（真实 SQLite 迁移 + 真实 RBAC/CSRF 中间件），按 HTTP
走完人类实测路径并逐条断言：

1. 新建密钥 → ``GET /api/v1/secrets/{id}/referrers`` 返回空清单（``references_count=0``）；
2. 库里造 provider / mcp / channel 三种 ``secret_ref_id`` 引用后：
   * 查询返回三条引用（类型/ID/名称如实、稳定排序）、不含明文；
   * 删除同一密钥被守卫拦下 409 ``SECRET_IN_USE``，且 409 里的引用与查询**同源一致**
     —— UI「有引用」与服务端「不可删」不会打架；
3. 权限：viewer（无 ``secrets:read``）403、未登录 401；
4. 不存在密钥 404 ``SECRET_NOT_FOUND``（不拿空清单冒充「无引用」）。

输出纯文本供证据留档；任一断言不满足即 exit 1。
"""

from __future__ import annotations

import asyncio
import os
import socket
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path("/opt/data/projects/flash-agent/backend/flash-agent-backend")
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402
import uvicorn  # noqa: E402
from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402

ORIGIN = "http://localhost:5173"
ADMIN_PASSWORD = "AdminPassw0rd!2026"
VIEWER_PASSWORD = "ViewerPassw0rd!2026"
MASTER_KEY = "def016-probe-master-key-32-characters!"
PLAINTEXT = "sk-def016-super-secret-value"

FAILURES: list[str] = []


def check(name: str, condition: bool, detail: Any = "") -> None:
    mark = "PASS" if condition else "FAIL"
    print(f"[{mark}] {name}" + (f" — {detail}" if detail != "" else ""))
    if not condition:
        FAILURES.append(name)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def upgrade(database_url: str) -> None:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "console" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", database_url)
    command.upgrade(cfg, "head")


def seed_admin_and_viewer(session_factory) -> None:
    """造 admin（bootstrap 角色矩阵）与无 ``secrets:read`` 的观察者。"""
    from sqlalchemy import select

    from console.db.bootstrap import bootstrap
    from console.db.models import Role, User, UserRole
    from console.security.passwords import hash_password
    from shared.protocols.roles import RoleCode

    now = "2026-01-01T00:00:00Z"
    with session_factory() as session:
        bootstrap(session, admin_username="admin", admin_password=ADMIN_PASSWORD)
        session.commit()
        role = session.scalar(select(Role).where(Role.code == RoleCode.VIEWER.value))
        if role is None:
            role = Role(id="role-viewer", code=RoleCode.VIEWER.value, name="观察者",
                        description="", created_at=now)
            session.add(role)
            session.flush()
        session.add(User(id="probe-viewer", username="probe-viewer", display_name="观察者",
                         password_hash=hash_password(VIEWER_PASSWORD), status="active",
                         created_at=now, updated_at=now))
        session.flush()
        session.add(UserRole(user_id="probe-viewer", role_id=role.id,
                             scope_type="global", scope_id=""))
        session.commit()


def add_direct_references(session_factory, secret_id: str) -> None:
    """真实写库造「配置引用」：三张表各一条 ``secret_ref_id`` 指向该密钥。"""
    from console.db.models import Channel, McpServer, ProviderPreset

    now = "2026-01-01T00:00:00Z"
    with session_factory() as session:
        session.add(ProviderPreset(
            id="pp-def016", name="openai-prod", base_url="http://mock-llm:8090/v1",
            model_id="mock-small", provider_kind="openai_compatible", options_json="{}",
            secret_ref_id=secret_id, created_at=now, updated_at=now,
        ))
        session.add(McpServer(
            id="mcp-def016", name="crm-mcp", transport="http", endpoint="http://mock-mcp:8091",
            settings_json="{}", risk_level="read_only", secret_ref_id=secret_id,
            created_at=now, updated_at=now,
        ))
        session.add(Channel(
            id="ch-def016", name="wecom-bot", channel_type="wecom", settings_json="{}",
            secret_ref_id=secret_id, created_at=now, updated_at=now,
        ))
        session.commit()


async def run() -> int:
    import shutil

    from console.config import Settings
    from console.main import create_app

    tmp = tempfile.mkdtemp(prefix="def016-probe-")
    app = None
    try:
        os.environ["FA_MASTER_KEY"] = MASTER_KEY
        db_url = f"sqlite:///{Path(tmp) / 'console.db'}"
        upgrade(db_url)
        settings = Settings(
            env="test",
            database_url=db_url,
            backup_dir=str(Path(tmp) / "backups"),
            session_secret="def016-probe-session-secret-32-chars!",
            cookie_secure=False,
            allowed_origins=ORIGIN,
            bootstrap_admin_username="admin",
            bootstrap_admin_password=ADMIN_PASSWORD,
            db_fs_guard_enabled=False,
            control_enabled=False,
        )
        app = create_app(settings)
        seed_admin_and_viewer(app.state.session_factory)

        port = free_port()
        config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning",
                                lifespan="on", access_log=False)
        server = uvicorn.Server(config)
        task = asyncio.create_task(server.serve(), name="console-probe")
        for _ in range(500):
            if server.started:
                break
            await asyncio.sleep(0.02)
        else:
            print("[FAIL] Console 服务启动超时")
            return 1
        base = f"http://127.0.0.1:{port}"

        try:
            async with httpx.AsyncClient(base_url=base, timeout=15) as admin:
                login = await admin.post("/api/v1/auth/login",
                                         json={"username": "admin", "password": ADMIN_PASSWORD},
                                         headers={"Origin": ORIGIN})
                check("admin 登录 200", login.status_code == 200, login.status_code)
                csrf = login.json()["data"]["csrf_token"]
                headers = {"X-CSRF-Token": csrf, "Origin": ORIGIN}

                created = await admin.post("/api/v1/secrets",
                                           json={"name": "wecom.bot.secret", "value": PLAINTEXT},
                                           headers=headers)
                check("创建密钥 201", created.status_code == 201, created.status_code)
                secret = created.json()["data"]
                secret_id = secret["id"]

                path = f"/api/v1/secrets/{secret_id}/referrers"
                empty = await admin.get(path)
                check("无引用查询 200", empty.status_code == 200, empty.status_code)
                data = empty.json()["data"]
                check("无引用：references 为空", data["references"] == [], data["references"])
                check("无引用：references_count=0", data["references_count"] == 0,
                      data["references_count"])
                check("响应不含明文", PLAINTEXT not in empty.text)

                add_direct_references(app.state.session_factory, secret_id)

                listed = await admin.get(path)
                check("有引用查询 200", listed.status_code == 200, listed.status_code)
                payload = listed.json()["data"]
                refs = payload["references"]
                check("返回 3 条引用", payload["references_count"] == 3, payload["references_count"])
                check("稳定顺序 provider→mcp→channel",
                      [r["resource_type"] for r in refs] == ["provider", "mcp", "channel"],
                      [r["resource_type"] for r in refs])
                check("引用明细如实（id/name）",
                      [(r["resource_id"], r["name"]) for r in refs]
                      == [("pp-def016", "openai-prod"), ("mcp-def016", "crm-mcp"),
                          ("ch-def016", "wecom-bot")], refs)
                check("有引用响应不含明文", PLAINTEXT not in listed.text)

                denied = await admin.delete(f"/api/v1/secrets/{secret_id}", headers=headers)
                check("删除被守卫拦下 409", denied.status_code == 409, denied.status_code)
                error = denied.json()["error"]
                check("错误码 SECRET_IN_USE", error["code"] == "SECRET_IN_USE", error["code"])
                check("409 与查询同源（引用逐条一致）",
                      {(r["resource_type"], r["resource_id"], r["name"])
                       for r in error["details"]["references"]}
                      == {(r["resource_type"], r["resource_id"], r["name"]) for r in refs},
                      error["details"]["references"])
                check("409 计数一致",
                      error["details"]["references_count"] == payload["references_count"],
                      error["details"]["references_count"])

                missing = await admin.get("/api/v1/secrets/does-not-exist/referrers")
                check("不存在密钥 404", missing.status_code == 404, missing.status_code)
                check("错误码 SECRET_NOT_FOUND",
                      missing.json()["error"]["code"] == "SECRET_NOT_FOUND",
                      missing.json()["error"]["code"])

            async with httpx.AsyncClient(base_url=base, timeout=15) as viewer:
                viewer_login = await viewer.post(
                    "/api/v1/auth/login",
                    json={"username": "probe-viewer", "password": VIEWER_PASSWORD},
                    headers={"Origin": ORIGIN},
                )
                check("viewer 登录 200", viewer_login.status_code == 200, viewer_login.status_code)
                forbidden = await viewer.get(f"/api/v1/secrets/{secret_id}/referrers")
                check("viewer 无 secrets:read → 403", forbidden.status_code == 403,
                      forbidden.status_code)
                check("错误码 FORBIDDEN",
                      forbidden.json()["error"]["code"] == "FORBIDDEN",
                      forbidden.json()["error"]["code"])

            async with httpx.AsyncClient(base_url=base, timeout=15) as anonymous:
                unauth = await anonymous.get(f"/api/v1/secrets/{secret_id}/referrers")
                check("未登录 401", unauth.status_code == 401, unauth.status_code)
        finally:
            server.should_exit = True
            try:
                await asyncio.wait_for(task, timeout=15)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                server.force_exit = True
                task.cancel()
    finally:
        # 先释放连接池再删临时库目录（SQLite WAL 文件可能仍在写入）
        if app is not None:
            app.state.engine.dispose()
        shutil.rmtree(tmp, ignore_errors=True)

    print("\n== 结论 ==")
    if FAILURES:
        print(f"FAIL：{len(FAILURES)} 项不满足 → {FAILURES}")
        return 1
    print("PASS：referrers 查询与删除守卫同源，权限/404/空清单行为如实")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run()))
