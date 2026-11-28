"""seed 调试：打印每步 status + body（凭据字段掩码）。"""
import json
import pathlib

import httpx

SMOKE = pathlib.Path(__file__).resolve().parent
st = json.loads((SMOKE / "state.json").read_text())
c = httpx.Client(base_url=st["base"], timeout=30)
r = c.post("/api/v1/auth/login", json={"username": st["admin_username"], "password": st["admin_password"]})
print("login:", r.status_code, str(r.json())[:200])
csrf = c.cookies.get("fa_csrf")
h = {"X-CSRF-Token": csrf, "Origin": "http://127.0.0.1:5273"}
r = c.post("/api/v1/nodes", headers=h, json={"name": "p21-smoke-node", "host_label": "p21-host"})
print("nodes:", r.status_code, str(r.json())[:400])