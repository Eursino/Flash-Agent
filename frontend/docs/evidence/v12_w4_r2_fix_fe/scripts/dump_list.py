import json
import pathlib

import httpx

SMOKE = pathlib.Path(__file__).resolve().parent
st = json.loads((SMOKE / "state.json").read_text())
c = httpx.Client(base_url=st["base"], timeout=30)
r = c.post("/api/v1/auth/login", json={
    "username": st["admin_username"], "password": st["admin_password"]})
r.raise_for_status()
h = {"X-CSRF-Token": c.cookies.get("fa_csrf"), "Origin": "http://127.0.0.1:5273"}
resp = c.get("/api/v1/runtimes?page=1&page_size=50", headers=h)
print("status:", resp.status_code)
print(json.dumps(resp.json(), ensure_ascii=False)[:900])