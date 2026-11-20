"""Verify the provider PATCH payload the frontend builds (MemorySessionView sync path)."""

from __future__ import annotations

import json

import httpx

BASE = "http://127.0.0.1:48611/api/v1"
client = httpx.Client(base_url=BASE, timeout=20.0)
client.post("/auth/login", json={"username": "admin", "password": "ReviewPassw0rd!2026"})
csrf = client.cookies.get("fa_csrf")
H = {"X-CSRF-Token": csrf} if csrf else {}

listing = client.get("/provider-presets").json()["items"]
target = next(p for p in listing if p["name"] == "live-review-nokey")
stored = target["options"]
print("stored keys:", sorted(stored))

# Exactly what MemorySessionView.buildOptions produces (canonical keys only, vendor conditional)
payload_opts = {
    "context_window_tokens": 65536,
    "timeout_ms": int(stored.get("timeout_ms", 120000)),
    "max_tokens": int(stored.get("max_tokens", 4096)),
    "temperature": float(stored.get("temperature", 0.2)),
    "stream": bool(stored.get("stream", True)),
    "enable_thinking": bool(stored.get("enable_thinking", False)),
    "reasoning_effort": stored.get("reasoning_effort") if stored.get("reasoning_effort") in {"low", "medium", "high"} else "none",
    "extra_params": stored.get("extra_params") or {},
}
if stored.get("vendor") in {"llama_cpp", "vllm", "strata", "openai_compatible", "generic"}:
    payload_opts["vendor"] = stored["vendor"]

r = client.patch(f"/provider-presets/{target['id']}", json={"options": payload_opts}, headers=H)
print("patch canonical ->", r.status_code, json.dumps(r.json().get("data", r.json()))[:300])

# The naive "spread stored options" payload that would send backend-added keys
naive = dict(stored)
naive["context_window_tokens"] = 49152
r2 = client.patch(f"/provider-presets/{target['id']}", json={"options": naive}, headers=H)
print("patch spread-stored ->", r2.status_code, json.dumps(r2.json())[:300])
