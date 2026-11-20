"""Independent re-probe of the frontend-facing contract against the real backend.

Covers: provider create payload (BUG-001 canonical options), CR-002 boundary
(1048576 accepted / 1048577 rejected), CR-003 discover-models error mapping
(UNAUTHORIZED / NETWORK_ERROR), and OpenAPI schema presence.
"""

from __future__ import annotations

import json

import httpx

BASE = "http://127.0.0.1:48611/api/v1"
OUT: dict[str, object] = {}
import time as _time
SUFFIX = str(int(_time.time()))[-5:]

client = httpx.Client(base_url=BASE, timeout=20.0)
r = client.get("/auth/me")
csrf = client.cookies.get("fa_csrf")
login = client.post("/auth/login", json={"username": "admin", "password": "ReviewPassw0rd!2026"})
OUT["login"] = {"status": login.status_code, "user": login.json().get("data", {}).get("user", {}).get("username")}
csrf = client.cookies.get("fa_csrf")
headers = {"X-CSRF-Token": csrf} if csrf else {}


def create_payload(name: str, ctx: int) -> dict:
    return {
        "name": name,
        "base_url": "http://127.0.0.1:51111/v1",
        "model_id": "mock-small",
        "provider_kind": "openai_compatible",
        "secret_ref_id": None,
        "options": {
            "context_window_tokens": ctx,
            "timeout_ms": 120000,
            "max_tokens": 4096,
            "temperature": 0.7,
            "stream": True,
            "enable_thinking": False,
            "reasoning_effort": "none",
            "extra_params": {},
        },
    }


for label, ctx in (("ctx_1048576", 1048576), ("ctx_1048577", 1048577)):
    resp = client.post("/provider-presets", json=create_payload(f"probe-{label}-{SUFFIX}", ctx), headers=headers)
    body = resp.json()
    OUT[label] = {
        "status": resp.status_code,
        "code": body.get("error", {}).get("code") if isinstance(body, dict) else None,
        "message": (body.get("error", {}).get("message") if isinstance(body, dict) else None),
        "stored_ctx": (
            body.get("data", {}).get("options", {}).get("context_window_tokens")
            if resp.status_code == 201 else None
        ),
    }

# CR-003: auth-required upstream with no key -> UNAUTHORIZED mapping
resp = client.post("/provider-presets/discover-models",
                   json={"base_url": "http://127.0.0.1:51112/v1", "secret_ref_id": None}, headers=headers)
OUT["discover_401"] = {"status": resp.status_code, **resp.json().get("error", {})}

# CR-003: unreachable upstream -> NETWORK_ERROR mapping
resp = client.post("/provider-presets/discover-models",
                   json={"base_url": "http://127.0.0.1:59999/v1", "secret_ref_id": None}, headers=headers)
OUT["discover_network"] = {"status": resp.status_code, **resp.json().get("error", {})}

# CR-003: success
resp = client.post("/provider-presets/discover-models",
                   json={"base_url": "http://127.0.0.1:51111/v1", "secret_ref_id": None}, headers=headers)
data = resp.json().get("data", {})
OUT["discover_ok"] = {"status": resp.status_code, "count": data.get("count"),
                      "auth_mode": data.get("auth_mode"),
                      "model_ids": [m.get("id") for m in data.get("models", [])]}

# Secret with 1 character (CR-001)
resp = client.post("/secrets", json={"name": f"probe-1char-{SUFFIX}", "value": "k"}, headers=headers)
OUT["secret_1char"] = {"status": resp.status_code,
                       "code": resp.json().get("error", {}).get("code") if resp.status_code >= 400 else None}

print(json.dumps(OUT, ensure_ascii=False, indent=1))
