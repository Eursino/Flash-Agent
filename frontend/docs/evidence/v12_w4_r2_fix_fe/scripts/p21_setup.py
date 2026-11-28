"""P2-1（t_9307e9af）真实浏览器冒烟：隔离 Console 实例（后端 P1-1 修复分支）。

后端真源 = backend/.worktrees/t_3b72b81b（v1.2/w4-r2-fix-be，含 P1-1：
revoked 终态不被心跳复活 + 注销主动断控制 WS）。独立 SQLite、独立端口 18199、
Origin 白名单 5273（本卡 vite dev）。不触碰任何共享状态/其他卡的实例。

prep：alembic head + bootstrap（随机 admin 凭据，state.json 本地保存，不入证据）。
seed：预登记 Node + Runtime（绑定 node_id）→ 各自 enrollment → enroll 上线。
"""
import json
import os
import secrets
import sys
from pathlib import Path

import httpx

SMOKE = Path(__file__).resolve().parent
BACKEND = Path("/opt/data/projects/flash-agent/backend/flash-agent-backend/.worktrees/t_3b72b81b")
PORT = 18199
BASE = f"http://127.0.0.1:{PORT}"
STATE = SMOKE / "state.json"
ENV_FILE = SMOKE / "smoke.env"


def env() -> dict:
    e = dict(os.environ)
    for line in ENV_FILE.read_text().splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            e[k] = v
    return e


def pg_env() -> dict:
    """运行时读项目 secret/pg.env（不回显、不落证据）。"""
    e = {}
    for line in Path("/opt/data/projects/flash-agent/secret/pg.env").read_text().splitlines():
        if "=" in line and not line.strip().startswith("#"):
            k, v = line.split("=", 1)
            e[k.strip()] = v.strip().strip('"').strip("'")
    return e


def prep() -> None:
    SMOKE.mkdir(parents=True, exist_ok=True)
    os.chdir(BACKEND)
    sys.path.insert(0, str(BACKEND))
    # PG 隔离 schema（镜像 tests/e2e/harness.py：扩展为库级共享，新库缺 vector；
    # SQLite 已退役，引擎 connect_timeout 阻断 SQLite 路径）
    import psycopg
    from sqlalchemy.engine import make_url

    pg = pg_env()
    schema = f"p21_smoke_{secrets.token_hex(4)}"
    admin_url = (
        f"postgresql+psycopg://{pg['PG_OWNER_USER']}:{pg['PG_OWNER_PASSWORD']}"
        f"@{pg['PG_HOST']}:{pg['PG_PORT']}/{pg['PG_DATABASE']}?sslmode={pg.get('PG_SSLMODE', 'disable')}"
    )
    with psycopg.connect(admin_url.replace("+psycopg", ""), connect_timeout=10, autocommit=True) as conn:
        conn.execute(f'CREATE SCHEMA "{schema}"')
    db_url = make_url(admin_url).update_query_dict(
        {"options": f"-csearch_path={schema}"}
    ).render_as_string(hide_password=False)
    admin_password = secrets.token_urlsafe(18)
    master_key = secrets.token_urlsafe(32)
    session_secret = secrets.token_urlsafe(36)
    ENV_FILE.write_text(
        f"FA_DATABASE_URL={db_url}\n"
        f"FA_MASTER_KEY={master_key}\n"
        f"FA_SESSION_SECRET={session_secret}\n"
        f"FA_ADMIN_USERNAME=admin\n"
        f"FA_ADMIN_PASSWORD={admin_password}\n"
        f"FA_ALLOWED_ORIGINS=http://127.0.0.1:5273,http://localhost:5273\n"
        f"FA_ALLOW_INSECURE_PG=1\n"
    )
    (SMOKE / "smoke_db_name.txt").write_text(schema)
    # alembic + bootstrap 由 console_serve.py 执行（镜像 e2e harness 路径）
    STATE.write_text(json.dumps({
        "base": BASE, "port": PORT, "admin_username": "admin",
        "admin_password": admin_password, "smoke_db": schema,
    }, ensure_ascii=False, indent=1))
    print("prep ok: schema", schema)


def seed() -> None:
    st = json.loads(STATE.read_text())
    c = httpx.Client(base_url=st["base"], timeout=30)
    r = c.post("/api/v1/auth/login", json={
        "username": st["admin_username"], "password": st["admin_password"]})
    r.raise_for_status()
    csrf = c.cookies.get("fa_csrf")
    h = {"X-CSRF-Token": csrf, "Origin": "http://127.0.0.1:5273"}
    suffix = secrets.token_hex(3)

    def step(method: str, url: str, **kw) -> dict:
        resp = c.request(method, url, headers=h, **kw)
        body = resp.json()
        if resp.status_code >= 400 or "data" not in body:
            raise SystemExit(f"STEP FAIL {method} {url} -> {resp.status_code} {str(body)[:300]}")
        return body["data"]

    node = step("POST", "/api/v1/nodes",
                json={"name": f"p21-node-{suffix}", "host_label": "p21-host"})
    rt = step("POST", "/api/v1/runtimes",
              json={"name": f"p21-runtime-{suffix}", "node_id": node["id"]})

    nenr = step("POST", f"/api/v1/nodes/{node['id']}/enrollment", json={})
    nresp = step("POST", "/api/v1/enroll/node", json={
        "enrollment_token": nenr["enrollment_token"],
        "name": f"p21-node-{suffix}", "host_label": "p21-host",
        "version": "p21-fake-node-1.0",
        "capabilities": ["deprovision", "provision", "restart"],
    })

    enr = step("POST", f"/api/v1/runtimes/{rt['id']}/enrollment", json={})
    resp = step("POST", "/api/v1/enroll/runtime", json={
        "enrollment_token": enr["enrollment_token"],
        "runtime_name": rt["name"],
        "capabilities": ["config_apply"],
        "runtime_version": "p21-fake-1.0",
    })
    # fake agent HELLO 自包含，无需 runner-policy（该端点为会话鉴权 CONFIGS_READ）
    st.update({"runtime_id": rt["id"], "node_id": node["id"],
               "runtime_name": rt["name"], "node_name": node["name"],
               "device_credential": resp["device_credential"]["device_credential"],
               "node_credential": nresp["device_credential"]["device_credential"]})
    STATE.write_text(json.dumps(st, ensure_ascii=False, indent=1))
    print("seed ok: runtime", rt["id"], "node", node["id"])


if __name__ == "__main__":
    {"prep": prep, "seed": seed}[sys.argv[1]]()
