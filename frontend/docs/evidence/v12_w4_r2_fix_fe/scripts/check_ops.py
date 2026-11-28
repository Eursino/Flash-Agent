"""核验 deprovision operation 终态（GET /api/v1/operations?runtime_id=...）。"""
import json
import pathlib

import httpx

SMOKE = pathlib.Path(__file__).resolve().parent
st = json.loads((SMOKE / "state.json").read_text())
c = httpx.Client(base_url=st["base"], timeout=30)
c.post("/api/v1/auth/login", json={
    "username": st["admin_username"], "password": st["admin_password"]}).raise_for_status()
h = {"X-CSRF-Token": c.cookies.get("fa_csrf"), "Origin": "http://127.0.0.1:5273"}
rid = st["runtime_id"]
r = c.get(f"/api/v1/operations?runtime_id={rid}&page=1&page_size=20", headers=h)
print("ops:", r.status_code)
b = r.json()
items = b.get("items", b.get("data", {}).get("items", []) if isinstance(b.get("data"), dict) else [])
for x in items:
    print(x.get("id", "")[:8], x.get("operation_type"), x.get("status"),
          str(x.get("error_code")), str(x.get("result"))[:150])
d = c.get(f"/api/v1/runtimes/{rid}", headers=h).json().get("data", {})
print("runtime:", d.get("status"), "container:", d.get("container_state"),
      "deprovisioned_at:", d.get("deprovisioned_at"))