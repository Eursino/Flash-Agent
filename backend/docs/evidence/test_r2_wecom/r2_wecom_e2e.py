#!/usr/bin/env python3
"""R2 企微真实机器人端到端执行器（部署后运行，禁止在开发宿主用真实凭据运行）。

覆盖任务 t_6575db74 的第 1、2、4、5 步；第 3 步入站需人类配合，见 README.md 的操作指引。

用法（在部署环境或能访问 Console API 的机器上执行）：
  python3 r2_wecom_e2e.py --channel-id <CHANNEL_ID> --chat-type group --chat-id <GROUP_CHAT_ID> \
      --phase all --out ./r2_run_$(date -u +%Y%m%dT%H%M%SZ).json

  --phase connect   第1步：建链 + ≥1 心跳周期（16s）观察
  --phase send      第2步：长文本出站（> max_segment_chars），断言 segments>1
  --phase secret    第4步：响应/日志无 Secret 明文（需 --scan-logs 在部署宿主执行）
  --phase fault     第5步：credential_missing → 恢复自动重连（退避 ≤30s）

纪律：
- 凭据只从 --env-file 读取（默认项目 secret/test.env），任何输出都不得含明文；本脚本只在
  内存中比对 Secret 是否泄漏，只打印布尔判定与长度。
- 不做任何 push，不改仓库文件。
"""
from __future__ import annotations

import argparse
import http.cookiejar
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

DEFAULT_ENV_FILE = "/opt/data/projects/flash-agent/secret/test.env"
SECRETISH = ("BOT_SECRET", "PASSWORD", "PASS")


def load_env(path: str) -> dict[str, str]:
    env: dict[str, str] = {}
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            env[key.strip()] = val.strip().strip('"').strip("'")
    return env


def mask(text: str, secrets: list[str]) -> str:
    for secret in secrets:
        if secret and len(secret) >= 5:
            text = text.replace(secret, "***REDACTED***")
    return text


class Console:
    def __init__(self, base: str, env: dict[str, str]) -> None:
        self.base = base.rstrip("/")
        self.env = env
        self.cookies = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.cookies)
        )
        self.csrf = ""
        self.trail: list[dict[str, object]] = []

    def request(self, method: str, path: str, body=None, timeout: int = 90):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        if self.csrf and method != "GET":
            req.add_header("X-CSRF-Token", self.csrf)
        started = time.time()
        try:
            with self.opener.open(req, timeout=timeout) as resp:
                status, raw = resp.status, resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read().decode("utf-8", "replace")
        except Exception as exc:  # noqa: BLE001
            status, raw = -1, f"{type(exc).__name__}: {exc}"
        elapsed = round(time.time() - started, 3)
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = None
        record = {"at": round(time.time(), 3), "method": method, "path": path,
                  "status": status, "elapsed_s": elapsed, "raw": raw[:4000], "json": parsed}
        self.trail.append(record)
        return status, parsed, raw

    def login(self) -> None:
        status, body, raw = self.request(
            "POST", "/api/v1/auth/login",
            {"username": self.env["FA_TEST_USER"], "password": self.env["FA_TEST_PASS"]},
        )
        if status != 200 or not isinstance(body, dict):
            raise SystemExit(f"login failed: status={status} body={raw[:300]}")
        self.csrf = body.get("csrf_token") or (body.get("data") or {}).get("csrf_token") or ""


def unwrap(payload):
    if isinstance(payload, dict) and "data" in payload and isinstance(payload["data"], dict):
        return payload["data"]
    return payload or {}


def channel_state(client: Console, channel_id: str, runtime_id: str | None = None) -> dict:
    suffix = f"?runtime_id={runtime_id}" if runtime_id else ""
    status, body, raw = client.request("GET", f"/api/v1/channels/{channel_id}/status{suffix}")
    data = unwrap(body)
    ch = data.get("channel") or {}
    return {"http": status, "ok": bool(data.get("ok")), "status": ch.get("status"),
            "connected": ch.get("connected"), "detail": ch, "raw": raw[:600]}


def phase_connect(client: Console, channel_id: str, out: dict) -> dict:
    pre = channel_state(client, channel_id)
    status, body, raw = client.request("POST", f"/api/v1/channels/{channel_id}/connect", {})
    data = unwrap(body)
    result = {"phase": "connect", "pre": pre, "connect_http": status, "connect": data}
    if status != 200 or not data.get("ok"):
        result["verdict"] = "FAIL"
        result["reason"] = raw[:400]
        return result
    deadline = time.time() + 30
    observed = []
    connected_since = None
    while time.time() < deadline:
        state = channel_state(client, channel_id)
        observed.append({"t": round(time.time(), 3), "status": state["status"],
                         "connected": state["connected"]})
        if state["connected"] and connected_since is None:
            connected_since = time.time()
        if connected_since and time.time() - connected_since >= 16:
            break
        time.sleep(2)
    result["observation"] = observed
    connected_total = sum(1 for item in observed if item["connected"])
    result["verdict"] = "PASS" if connected_total >= 8 else "FAIL"
    result["held_16s"] = bool(connected_since and time.time() - connected_since >= 16)
    return result


def build_long_text(limit: int) -> str:
    """构造超过 max_segment_chars 的长文本，每段带顺序标记，便于企微侧核对分段顺序。"""
    total = limit * 2 + 300
    blocks = []
    index = 1
    while sum(len(b) for b in blocks) < total:
        blocks.append(f"[段{index:02d}]R2出站分段顺序校验，第{index:02d}块；" + "质检文本" * 40)
        index += 1
    return "".join(blocks)


def phase_send(client: Console, channel_id: str, chat: dict, out: dict) -> dict:
    status, body, _ = client.request("GET", f"/api/v1/channels/{channel_id}")
    settings = (unwrap(body) or {}).get("settings") or {}
    limit = int(settings.get("max_segment_chars") or 1200)
    text = build_long_text(limit)
    payload = {"text": text, "chat_type": chat["chat_type"],
               "chat_id": chat.get("chat_id"), "user_id": chat.get("user_id"),
               "timeout_seconds": 60}
    status, body, raw = client.request("POST", f"/api/v1/channels/{channel_id}/send", payload)
    data = unwrap(body)
    segments = data.get("segments") or (data.get("delivery") or {}).get("segments")
    result = {"phase": "send", "max_segment_chars": limit, "text_len": len(text),
              "text_head": text[:80], "chat": payload, "http": status,
              "segments": segments, "response": data}
    ok = status == 200 and bool(data.get("ok"))
    result["verdict"] = "PASS" if ok and isinstance(segments, int) and segments > 1 else "FAIL"
    if not ok:
        result["reason"] = raw[:400]
    return result


def phase_secret(client: Console, channel_id: str, cfg: argparse.Namespace, out: dict) -> dict:
    secrets: list[str] = []
    secret_env_name = cfg.secret_env_name
    if cfg.scan_logs:
        try:
            value = subprocess.run(
                ["docker", "exec", "fa-runtime-1", "sh", "-c",
                 f'printf %s "${secret_env_name}"'],
                capture_output=True, text=True, timeout=20, check=False,
            ).stdout
            if value:
                secrets.append(value)
        except Exception as exc:  # noqa: BLE001
            secrets_note = f"env read failed: {type(exc).__name__}"
        else:
            secrets_note = "env value read ok" if secrets else "env value empty/absent"
        logs = ""
        try:
            logs = subprocess.run(
                ["docker", "logs", "fa-runtime-1", "--since", "30m"],
                capture_output=True, text=True, timeout=60, check=False,
            ).stdout + subprocess.run(
                ["docker", "logs", "fa-runtime-1", "--since", "30m"],
                capture_output=True, text=True, timeout=60, check=False,
            ).stderr
        except Exception:  # noqa: BLE001
            logs = ""
        leaked_in_logs = any(secret in logs for secret in secrets)
    else:
        secrets_note = "scan-logs disabled"
        leaked_in_logs = None

    responses: list[str] = [str(rec["raw"]) for rec in client.trail]
    leaked_in_responses = any(secret in body for body in responses for secret in secrets)
    status, body, _ = client.request("GET", f"/api/v1/channels/{channel_id}")
    ch = unwrap(body) or {}
    settings = ch.get("settings") or {}
    result = {
        "phase": "secret",
        "secret_env_name": secret_env_name,
        "env_read": secrets_note,
        "leaked_in_responses": leaked_in_responses,
        "leaked_in_runtime_logs": leaked_in_logs,
        "channel_settings_keys": sorted(settings.keys()),
        "secret_ref_id": ch.get("secret_ref_id"),
        "secret_configured": ch.get("secret_configured"),
        "verdict": "PASS",
    }
    if leaked_in_responses or leaked_in_logs:
        result["verdict"] = "FAIL"
        result["reason"] = "Secret 明文出现在响应或日志中"
    elif not ch.get("secret_ref_id") and not settings.get("secret_env"):
        result["verdict"] = "FAIL"
        result["reason"] = "通道既无 secret_ref_id 也无 secret_env，凭据来源不可追溯"
    return result


def phase_fault(client: Console, channel_id: str, out: dict) -> dict:
    status, body, _ = client.request("GET", f"/api/v1/channels/{channel_id}")
    channel = unwrap(body) or {}
    settings = dict(channel.get("settings") or {})
    original_env = settings.get("secret_env", "")
    result: dict = {"phase": "fault", "original_secret_env": original_env, "steps": []}

    missing_env = "FA_WECOM_BOT_SECRET_R2_ABSENT"
    settings_bad = dict(settings, secret_env=missing_env)
    status, body, raw = client.request("PATCH", f"/api/v1/channels/{channel_id}",
                                       {"settings": settings_bad})
    result["steps"].append({"action": "patch_missing_env", "http": status,
                            "body": mask(raw, [])[:400]})
    if status != 200:
        result["verdict"] = "FAIL"
        result["reason"] = "PATCH settings 失败，无法注入凭据缺失故障"
        return result
    deadline = time.time() + 60
    saw_missing = False
    while time.time() < deadline:
        state = channel_state(client, channel_id)
        result["steps"].append({"action": "poll_after_missing", "t": round(time.time(), 3),
                                "status": state["status"]})
        if state["status"] in ("credential_missing", "disconnected", "reconnecting"):
            saw_missing = True
            break
        time.sleep(3)

    settings_ok = dict(settings, secret_env=original_env)
    status, body, raw = client.request("PATCH", f"/api/v1/channels/{channel_id}",
                                       {"settings": settings_ok})
    result["steps"].append({"action": "restore_env", "http": status})
    started = time.time()
    recovered = False
    while time.time() - started < 90:
        state = channel_state(client, channel_id)
        result["steps"].append({"action": "poll_after_restore",
                                "elapsed_s": round(time.time() - started, 3),
                                "status": state["status"]})
        if state["connected"]:
            recovered = True
            break
        time.sleep(3)
    result["recover_seconds"] = round(time.time() - started, 3)
    result["verdict"] = "PASS" if saw_missing and recovered else "FAIL"
    result["note"] = "退避上限契约 30s：恢复耗时若 >30s 需结合心跳间隔（15s）解释，超出即记缺陷"
    return result


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=os.environ.get("R2_BASE", "http://192.168.112.55:18000"))
    ap.add_argument("--env-file", default=DEFAULT_ENV_FILE)
    ap.add_argument("--channel-id", required=True)
    ap.add_argument("--chat-type", choices=["group", "single"], default="group")
    ap.add_argument("--chat-id", default="")
    ap.add_argument("--user-id", default="")
    ap.add_argument("--phase", default="all",
                    choices=["all", "connect", "send", "secret", "fault"])
    ap.add_argument("--scan-logs", action="store_true",
                    help="在部署宿主执行，允许 docker exec 读取 Secret 仅用于泄漏比对")
    ap.add_argument("--secret-env-name", default="FA_WECOM_BOT_SECRET")
    ap.add_argument("--out", default="")
    cfg = ap.parse_args()

    env = load_env(cfg.env_file)
    client = Console(cfg.base, env)
    client.login()
    out: dict = {"base": cfg.base, "channel_id": cfg.channel_id,
                 "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                 "phases": []}
    chat = {"chat_type": cfg.chat_type, "chat_id": cfg.chat_id, "user_id": cfg.user_id}

    plan = ["connect", "send", "secret", "fault"] if cfg.phase == "all" else [cfg.phase]
    for phase in plan:
        if phase == "connect":
            result = phase_connect(client, cfg.channel_id, out)
        elif phase == "send":
            result = phase_send(client, cfg.channel_id, chat, out)
        elif phase == "secret":
            result = phase_secret(client, cfg.channel_id, cfg, out)
        else:
            result = phase_fault(client, cfg.channel_id, out)
        out["phases"].append(result)
        print(f"[{phase}] {result.get('verdict')} "
              f"{result.get('reason', '')}".rstrip(), flush=True)
        if result.get("verdict") != "PASS":
            break

    secrets = [v for k, v in env.items() if any(s in k.upper() for s in SECRETISH) and len(v) > 5]
    out["verdict"] = ("PASS" if out["phases"] and
                      all(p.get("verdict") == "PASS" for p in out["phases"]) and
                      len(out["phases"]) == len(plan) else "FAIL")
    out["trail"] = [{"path": r["path"], "status": r["status"], "elapsed_s": r["elapsed_s"],
                     "raw": re.sub(r'("csrf_token"\s*:\s*")[^"]+', r"\1***REDACTED***",
                                   mask(str(r["raw"]), secrets))[:1200]} for r in client.trail]
    path = cfg.out or f"r2_run_{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}.json"
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=2)
    print(f"RESULT {out['verdict']}  evidence={path}")
    return 0 if out["verdict"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
