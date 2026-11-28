"""P2-1 API 口径核验（平铺信封 {items,total}；软注销=DELETE /runtimes/{id}）。"""
import json
import pathlib
import sys

import httpx

SMOKE = pathlib.Path(__file__).resolve().parent
st = json.loads((SMOKE / "state.json").read_text())
c = httpx.Client(base_url=st["base"], timeout=30)
r = c.post("/api/v1/auth/login", json={
    "username": st["admin_username"], "password": st["admin_password"]})
r.raise_for_status()
h = {"X-CSRF-Token": c.cookies.get("fa_csrf"), "Origin": "http://127.0.0.1:5273"}
rid = st["runtime_id"]
mode = sys.argv[1] if len(sys.argv) > 1 else "check"


def rows(body):
    return [(x["id"][:8], x["name"], x["status"]) for x in body.get("items", [])]


if mode == "check":
    for label, url in [
        ("default", "/api/v1/runtimes?page=1&page_size=50"),
        ("status=revoked", "/api/v1/runtimes?page=1&page_size=50&status=revoked"),
        ("include_revoked", "/api/v1/runtimes?page=1&page_size=50&include_revoked=true"),
    ]:
        b = c.get(url, headers=h).json()
        print(label, "total=", b.get("total"), rows(b))
    d = c.get(f"/api/v1/runtimes/{rid}", headers=h).json().get("data", {})
    print("detail", d.get("id", "")[:8], d.get("status"))
elif mode == "revoke":
    resp = c.delete(f"/api/v1/runtimes/{rid}", headers=h)
    print("revoke:", resp.status_code, str(resp.json())[:200])
elif mode == "cleanup":
    # 清掉早期失败 seed 留下的 pending 孤儿（物理删除，非本卡目标行）
    import uuid
    b = c.get("/api/v1/runtimes?page=1&page_size=100&include_revoked=true", headers=h).json()
    for x in b.get("items", []):
        if x["id"] != rid and x["status"] in ("pending", "offline"):
            if x["status"] == "offline":
                r0 = c.delete(f"/api/v1/runtimes/{x['id']}", headers=h)
                print("cleanup revoke", x["id"][:8], r0.status_code)
            resp = c.post(f"/api/v1/runtimes/{x['id']}:purge",
                          headers={**h, "Idempotency-Key": str(uuid.uuid4())}, json={})
            print("cleanup purge", x["id"][:8], x["name"], resp.status_code,
                  str(resp.json())[:120])