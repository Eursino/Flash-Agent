"""DEF-PV001-01 效果探针：测试中心 L2/L4 对**真实带密钥端点**通过 + 无密钥端点不回归。

不绕过产品：Console / Runtime / 配置发布 / 测试中心全部走真实服务与真实接口
（``tests/e2e/harness.py``：真实 uvicorn + SQLite + WSS 控制面 + 真实 HTTP 端点）。

场景：
1. 造数：密钥（值取自 ``secret/real-llm.env``，**不回显**）→ 带密钥 Provider 预设 →
   配置模板（``provider.api_key_ref`` + 真实端点/模型）→ 校验/发布 → Runtime 注册上线应用；
2. Runtime 环境**不设** ``FA_PROVIDER_API_KEY``（只有 api_key_ref 一条路）：
   L2 Provider / L4 Agent E2E 对真实端点必须 200 通过，且结果里
   ``provider_auth.source = api_key_ref``；
3. 生产路径 ``/v1/execute`` 同配置也必须成功（证明「生产接了、测试没接」已合并为同一口径）；
4. 无密钥端点回归：切到 Mock LLM（无 api_key_ref）后 L2 仍通过，``source = none``；
5. 负向：坏密钥 → 端点 401 必须如实失败（不能被当成通过）。

证据写入 ``docs/evidence/def_pv001_fix/probe.json``（只含状态/计数/引用名，无明文）。

运行：
    .venv/bin/python -m scripts.probes.probe_def_pv001_provider_secret
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.e2e.harness import (  # noqa: E402
    ConsoleHarness,
    Evidence,
    MockServices,
    RuntimeContainer,
    dump_json,
    free_port,
    wait_until,
)
from shared.protocols.config_schema import default_runtime_config  # noqa: E402

ENV_FILE = Path("/opt/data/projects/flash-agent/secret/real-llm.env")
ARTIFACT_DIR = ROOT / "docs" / "evidence" / "def_pv001_fix"
ORIGIN = "http://localhost:5173"
SECRET_NAME = "def-pv001-real-llm-key"
PRESET_NAME = "def-pv001-real-llm"


def log(message: str) -> None:
    print(f"[def-pv001] {message}", flush=True)


def utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def load_real_endpoint() -> tuple[str, str]:
    """从 0600 文件读真实端点与密钥（只在内存里用，绝不打印/落盘）。"""
    values: dict[str, str] = {}
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    base_url = values.get("FA_REAL_LLM_BASE_URL", "").rstrip("/")
    api_key = values.get("FA_REAL_LLM_KEY", "")
    assert base_url and api_key, "secret/real-llm.env 缺少 FA_REAL_LLM_BASE_URL / FA_REAL_LLM_KEY"
    return base_url, api_key


def workspace_root() -> Path:
    import tempfile

    override = os.environ.get("FLASH_AGENT_E2E_ROOT")
    if override:
        Path(override).mkdir(parents=True, exist_ok=True)
        return Path(tempfile.mkdtemp(prefix="def-pv001-", dir=override))
    shm = Path("/dev/shm")
    if shm.is_dir() and os.access(shm, os.W_OK):
        return Path(tempfile.mkdtemp(prefix="def-pv001-", dir=shm))
    return Path(tempfile.mkdtemp(prefix="def-pv001-"))


async def api(console: ConsoleHarness, method: str, path: str, **kwargs) -> httpx.Response:
    assert console.http is not None
    headers = {"Origin": ORIGIN}
    if method.upper() not in {"GET", "HEAD", "OPTIONS"}:
        headers.update(console.auth_headers)
    headers.update(kwargs.pop("headers", {}) or {})
    return await console.http.request(method, path, headers=headers, **kwargs)


async def publish_version(console: ConsoleHarness, template_id: str, body: dict,
                          summary: str) -> dict[str, Any]:
    created = await api(console, "POST", "/api/v1/config-versions",
                        json={"template_id": template_id, "body": body,
                              "change_summary": summary})
    assert created.status_code == 201, created.text
    version = created.json()["data"]
    validated = await api(console, "POST", f"/api/v1/config-versions/{version['id']}/validate")
    assert validated.status_code == 200 and validated.json()["data"]["valid"], validated.text
    published = await api(console, "POST", f"/api/v1/config-versions/{version['id']}/publish")
    assert published.status_code == 200, published.text
    body = published.json().get("data") or {}
    published_version = (body.get("version") or {}) if isinstance(body, dict) else {}
    return {**version, **published_version}


async def dispatch_test(console: ConsoleHarness, runtime_id: str, payload: dict,
                        key: str, timeout: float = 120) -> dict[str, Any]:
    response = await api(console, "POST", f"/api/v1/runtimes/{runtime_id}/tests",
                         json=payload, headers={"Idempotency-Key": key})
    assert response.status_code == 202, response.text
    run_id = response.json()["data"]["id"]

    async def done() -> dict[str, Any] | None:
        got = await api(console, "GET", f"/api/v1/tests/{run_id}")
        data = got.json()["data"]
        return data if data["status"] in {"succeeded", "failed", "timed_out", "cancelled"} else None

    return await wait_until(done, timeout=timeout, description=f"测试 {key} 完成")


async def discovered_model(base_url: str, api_key: str) -> str:
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.get(
            f"{base_url}/models", headers={"Authorization": f"Bearer {api_key}"}
        )
    assert response.status_code == 200, f"真实端点 /models 非 200: {response.status_code}"
    items = response.json().get("data") or []
    assert items, "真实端点未返回任何模型"
    return str(items[0]["id"])


async def main() -> int:
    root = workspace_root()
    log(f"workspace: {root}")
    base_url, api_key = load_real_endpoint()
    model_id = await discovered_model(base_url, api_key)
    log(f"真实端点 {base_url} 模型 {model_id}（密钥长度 {len(api_key)}，值不回显）")

    # Console 的密钥加密主密钥（SEC-004）；Runtime **不设** FA_PROVIDER_API_KEY
    os.environ["FA_MASTER_KEY"] = "def-pv001-probe-master-key-32chars!!"
    os.environ.pop("FA_PROVIDER_API_KEY", None)
    os.environ.setdefault("FA_LAST_GOOD_PROBE", "0")

    evidence = Evidence(started_at=utc_now())
    console = ConsoleHarness(root / "console")
    mocks = MockServices(root)
    container: RuntimeContainer | None = None
    runtime_id = ""
    try:
        console.migrate()
        await mocks.start()
        await console.start()
        await console.login()
        log(f"console={console.base_url} mock_llm={mocks.llm_url} mock_mcp={mocks.mcp_url}")
        evidence.step("Console + Mock LLM/MCP 启动", "ok",
                      {"console": console.base_url, "mock_llm": mocks.llm_url})

        # --- 1) 密钥 + 带密钥 Provider 预设（造数） ---
        secret = await api(console, "POST", "/api/v1/secrets",
                           json={"name": SECRET_NAME, "value": api_key})
        assert secret.status_code == 201, secret.text
        secret_id = secret.json()["data"]["id"]
        evidence.check("造数：密钥已创建（明文不回读）",
                       "value" not in secret.json()["data"] or not secret.json()["data"]["value"],
                       {k: v for k, v in secret.json()["data"].items() if k != "value"})

        preset = await api(console, "POST", "/api/v1/provider-presets",
                           json={"name": PRESET_NAME, "base_url": base_url,
                                 "model_id": model_id, "secret_ref_id": secret_id})
        assert preset.status_code == 201, preset.text
        evidence.check("造数：带密钥 Provider 预设（secret_ref + 自定义模型 ID）", True,
                       {"preset": PRESET_NAME, "model": model_id,
                        "secret_configured": preset.json()["data"].get("secret_configured")})

        discover = await api(console, "POST", "/api/v1/provider-presets/discover-models",
                             json={"base_url": base_url, "secret_ref_id": secret_id,
                                   "timeout_ms": 8000})
        evidence.check("预设连接发现（Console→上游 /models，走密钥解密链路）",
                       discover.status_code == 200
                       and discover.json()["data"].get("upstream_status") == 200,
                       {k: v for k, v in (discover.json().get("data") or {}).items()
                        if k in {"auth_mode", "upstream_status", "count", "preset_id"}})

        # --- 2) 生效配置：provider.api_key_ref（引用名，不含明文） ---
        body = default_runtime_config()
        body["provider"]["base_url"] = base_url
        body["provider"]["model"] = model_id
        body["provider"]["api_key_ref"] = SECRET_NAME
        body["runner"]["timeout_seconds"] = 120
        template = await api(console, "POST", "/api/v1/config-templates",
                             json={"name": "def-pv001-global", "scope_type": "global",
                                   "scope_id": "", "body": body})
        assert template.status_code == 201, template.text
        template_id = template.json()["data"]["id"]
        keyed_version = await publish_version(console, template_id, body,
                                              "DEF-PV001-01 真实带密钥端点")
        evidence.check("配置发布：provider.api_key_ref 生效（无明文）",
                       keyed_version["status"] == "published", {"version_id": keyed_version["id"]})

        # --- 3) Node + Runtime 注册 + 容器启动（env 不含 FA_PROVIDER_API_KEY） ---
        node = await api(console, "POST", "/api/v1/nodes",
                         json={"name": "def-pv001-node", "host_label": "probe"})
        assert node.status_code == 201, node.text
        node_id = node.json()["data"]["id"]
        runtime = await api(console, "POST", "/api/v1/runtimes",
                            json={"name": "def-pv001-runtime", "node_id": node_id})
        assert runtime.status_code == 201, runtime.text
        runtime_id = runtime.json()["data"]["id"]
        token = await api(console, "POST", f"/api/v1/runtimes/{runtime_id}/enrollment")
        assert token.status_code == 201, token.text
        enrollment_token = token.json()["data"]["enrollment_token"]

        container = RuntimeContainer(
            state_dir=root / "runtime-state",
            console_url=console.base_url,
            runtime_name="def-pv001-runtime",
            node_id=node_id,
            runtime_id=runtime_id,
            enrollment_token=enrollment_token,
            mcp_url=mocks.mcp_url,
            port=free_port(),
        )
        await container.start()
        assert "FA_PROVIDER_API_KEY" not in os.environ, "探针要求 Runtime 侧无环境密钥兜底"
        log("Runtime 已启动（无 FA_PROVIDER_API_KEY），等待上线并应用配置…")

        async def online() -> dict[str, Any] | None:
            got = await api(console, "GET", f"/api/v1/runtimes/{runtime_id}/state")
            data = got.json()["data"]
            return data if data["status"] == "online" and data["applied_version_id"] else None

        state = await wait_until(online, timeout=60, description="Runtime online + applied")
        evidence.check("Runtime 上线并应用带 api_key_ref 的配置",
                       state["applied_version_id"] == keyed_version["id"], state)

        # --- 4) 测试中心 L2 / L4：真实带密钥端点 ---
        l2 = await dispatch_test(console, runtime_id,
                                 {"level": "provider", "timeout_seconds": 60}, "def-pv001-l2")
        l2_auth = (l2.get("result") or {}).get("provider_auth") or {}
        evidence.check("TC-L2 Provider 对真实带密钥端点 200 通过", l2["status"] == "succeeded"
                       and (l2.get("result") or {}).get("passed") is True,
                       {"status": l2["status"], "result": l2.get("result")})
        evidence.check("TC-L2 密钥来源 = api_key_ref（密钥管理取值，非 env）",
                       l2_auth.get("source") == "api_key_ref"
                       and l2_auth.get("api_key_ref") == SECRET_NAME, l2_auth)

        l4 = await dispatch_test(console, runtime_id,
                                 {"level": "agent_e2e", "prompt": "用一句话介绍你自己",
                                  "tool_policy": "read_only", "timeout_seconds": 120,
                                  "tools": [{"name": "search_docs", "read_only": True,
                                             "description": "在知识库中搜索文档",
                                             "parameters": {"type": "object",
                                                            "properties": {"query": {"type": "string"}}}}]},
                                 "def-pv001-l4", timeout=180)
        l4_auth = (l4.get("result") or {}).get("provider_auth") or {}
        evidence.check("TC-L4 Agent E2E 对真实带密钥端点通过", l4["status"] == "succeeded"
                       and (l4.get("result") or {}).get("passed") is True,
                       {"status": l4["status"], "result": l4.get("result"),
                        "metrics": l4.get("metrics")})
        evidence.check("TC-L4 密钥来源 = api_key_ref", l4_auth.get("source") == "api_key_ref",
                       l4_auth)

        # --- 5) 生产路径 /v1/execute 同配置（同一解析口径） ---
        executed = await container.execute({
            "messages": [{"role": "user", "content": "请回复 pong"}],
            "timeout_seconds": 120,
            "session_key": "def-pv001-production",
        })
        evidence.check("生产路径 /v1/execute 用 api_key_ref 成功（同一口径）",
                       executed.get("succeeded") is True
                       and (executed.get("trace") or {}).get("model_calls", 0) >= 1,
                       {"state": executed.get("state"), "stop_reason": executed.get("stop_reason"),
                        "model_calls": (executed.get("trace") or {}).get("model_calls"),
                        "final_content": (executed.get("final_content") or "")[:120]})

        # --- 6) 无密钥端点回归（Mock LLM，无引用） ---
        plain_body = default_runtime_config()
        plain_body["provider"]["base_url"] = f"{mocks.llm_url}/v1"
        plain_body["provider"]["model"] = "mock-small"
        plain_version = await publish_version(console, template_id, plain_body,
                                              "无密钥端点回归（Mock LLM）")

        async def applied_plain() -> dict[str, Any] | None:
            got = await api(console, "GET", f"/api/v1/runtimes/{runtime_id}/state")
            data = got.json()["data"]
            return data if data["applied_version_id"] == plain_version["id"] else None

        await wait_until(applied_plain, timeout=60, description="无密钥配置已应用")
        l2_plain = await dispatch_test(console, runtime_id,
                                       {"level": "provider", "timeout_seconds": 60}, "def-pv001-l2-plain")
        plain_auth = (l2_plain.get("result") or {}).get("provider_auth") or {}
        evidence.check("无密钥端点 L2 不回归（通过且 source=none）",
                       l2_plain["status"] == "succeeded"
                       and (l2_plain.get("result") or {}).get("passed") is True
                       and plain_auth.get("source") == "none",
                       {"status": l2_plain["status"], "provider_auth": plain_auth})

        # --- 7) 负向：坏密钥如实失败（不能因为「配了引用」就算通过） ---
        # 用**另一个引用名**指向坏密钥（避免轮换的三段式确认闸与 Runtime 侧 300s 缓存）
        bad_secret = await api(console, "POST", "/api/v1/secrets",
                               json={"name": "def-pv001-bad-key",
                                     "value": "def-pv001-deliberately-bad-key"})
        assert bad_secret.status_code == 201, bad_secret.text
        bad_body = default_runtime_config()
        bad_body["provider"]["base_url"] = base_url
        bad_body["provider"]["model"] = model_id
        bad_body["provider"]["api_key_ref"] = "def-pv001-bad-key"
        bad_version = await publish_version(console, template_id, bad_body,
                                           "DEF-PV001-01 负向：坏密钥")

        async def applied_bad() -> dict[str, Any] | None:
            got = await api(console, "GET", f"/api/v1/runtimes/{runtime_id}/state")
            data = got.json()["data"]
            return data if data["applied_version_id"] == bad_version["id"] else None

        await wait_until(applied_bad, timeout=60, description="坏密钥配置已应用")
        l2_bad = await dispatch_test(console, runtime_id,
                                     {"level": "provider", "timeout_seconds": 60},
                                     "def-pv001-l2-badkey")
        bad_auth = (l2_bad.get("result") or {}).get("provider_auth") or {}
        evidence.check("负向：坏密钥 → 401 如实失败（不被当成通过）",
                       l2_bad["status"] == "failed"
                       and (l2_bad.get("result") or {}).get("passed") is False
                       and bad_auth.get("source") == "api_key_ref",
                       {"status": l2_bad["status"], "provider_auth": bad_auth,
                        "errors": (l2_bad.get("result") or {}).get("errors")})

        evidence.step("完成", "ok", {"finished_at": utc_now()})
    except Exception as exc:  # noqa: BLE001 - 探针要留证据再抛
        import traceback

        traceback.print_exc()
        evidence.step("异常", "failed", {"error": f"{type(exc).__name__}: {exc}"})
        raise
    finally:
        try:
            if container is not None:
                await container.stop()
            await console.aclose()
            await mocks.stop()
        finally:
            payload = evidence.as_dict()
            ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
            dump_json(ARTIFACT_DIR / "probe.json", payload)
            log(f"证据：{ARTIFACT_DIR / 'probe.json'}")
            log(f"结论：{'PASS' if evidence.passed else 'FAIL'} "
                f"({sum(1 for c in payload['checks'] if c['passed'])}/{len(payload['checks'])} 项)")
    return 0 if evidence.passed else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
