#!/usr/bin/env python3
import json, os, urllib.request, urllib.error, http.cookiejar, time

SECRET_DIR = "/opt/data/projects/flash-agent/secret"
SECRET_KEYS = ("BOT_SECRET", "PASS", "CORP_ID", "BOT_ID")


def load_env(p):
    e = {}
    for line in open(p, encoding="utf-8"):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            e[k.strip()] = v.strip().strip('"').strip("'")
    return e


env = load_env(os.path.join(SECRET_DIR, "test.env"))
BASE = env["FA_TEST_API_BASE"].rstrip("/")
cj = http.cookiejar.CookieJar()
op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))


def redact(t):
    t = str(t)
    for k, v in env.items():
        if any(s in k.upper() for s in SECRET_KEYS) and len(v) > 5:
            t = t.replace(v, "***REDACTED***")
    return t


def req(method, path, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(BASE + path, data=data, method=method)
    r.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        r.add_header(k, v)
    try:
        with op.open(r, timeout=10) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001
        return -1, f"{type(e).__name__}: {e}"


out = {"base": BASE, "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
st, raw = req("POST", "/api/v1/auth/login",
              {"username": env["FA_TEST_USER"], "password": env["FA_TEST_PASS"]})
out["login"] = {"status": st}
if st != 200:
    out["login"]["body"] = redact(raw)[:300]
    print(json.dumps(out, ensure_ascii=False, indent=2)); raise SystemExit(1)
body = json.loads(raw)
csrf = body.get("csrf_token") or (body.get("data") or {}).get("csrf_token")
out["login"]["roles"] = (body.get("user") or {}).get("roles")
out["login"]["csrf_present"] = bool(csrf)
hdrs = {"X-CSRF-Token": csrf} if csrf else {}

# runtimes
st, raw = req("GET", "/api/v1/runtimes?page=1&page_size=20")
out["list_runtimes_status"] = st
rts = []
if st == 200:
    d = json.loads(raw); rts = d.get("items") or d.get("data") or []
out["runtimes"] = [{k: r.get(k) for k in ("id", "name", "status", "version", "protocol_version",
                                          "capabilities", "last_seen_at")} for r in rts]

# readiness
out["readiness"] = []
for r in rts[:3]:
    st, raw = req("GET", f"/api/v1/runtimes/{r['id']}/upgrade-readiness")
    e = {"runtime_id": r.get("id"), "status": st}
    if st == 200:
        d = json.loads(raw); d = d.get("data", d)
        e.update({"capabilities": d.get("capabilities"), "ready": d.get("ready"),
                  "blockers": d.get("blockers")})
    else:
        e["body"] = redact(raw)[:200]
    out["readiness"].append(e)

# channels
st, raw = req("GET", "/api/v1/channels?page=1&page_size=50")
out["list_channels_status"] = st
chs = []
if st == 200:
    d = json.loads(raw); chs = d.get("items") or d.get("data") or []
out["channels"] = [{"id": c.get("id"), "name": c.get("name"), "channel_type": c.get("channel_type"),
                    "settings_keys": sorted((c.get("settings") or {}).keys()),
                    "secret_ref_id": c.get("secret_ref_id"),
                    "secret_configured": c.get("secret_configured")} for c in chs]

# DEF-008 endpoint presence on deployed build
out["endpoint_probes"] = []
for path, method in [("/api/v1/channels/__probe__/status", "GET"),
                     ("/api/v1/channels/__probe__/connect", "POST"),
                     ("/api/v1/channels/__probe__/test", "POST"),
                     ("/api/v1/channels/__probe__/send", "POST")]:
    st, raw = req(method, path, {} if method == "POST" else None, hdrs)
    out["endpoint_probes"].append({"method": method, "path": path, "status": st,
                                   "body": redact(raw)[:160]})

json.dump(out, open("/opt/data/kanban/workspaces/t_6575db74/probe_deployed2.json", "w"),
          ensure_ascii=False, indent=2)
print(json.dumps(out, ensure_ascii=False, indent=2))
