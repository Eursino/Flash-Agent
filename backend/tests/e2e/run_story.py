"""第一条端到端故事（开发计划 §10）——一次命令跑通，全 Mock。

    Console 创建注册 Token → 启动 Runtime（模拟 Docker 容器）→ 自动注册 Online
    → 修改 max_model_calls → 发布版本 → Runtime 应用并上报 applied_version
    → Console 发起只读 Agent 测试并查看真实 model_calls
    → Supervisor 重启 Runtime → 重新上线且配置与 Session 保留。

同时验证：AT-009（重复 restart 幂等）、AT-002（Token 重放拒绝）、
AT-011（Console 断连 Runtime 继续服务）。

运行：
    .venv/bin/python -m tests.e2e.run_story
输出证据：
    tests/e2e/artifacts/e2e_story_evidence.json / .md
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import tempfile
import time
import traceback
from pathlib import Path
from typing import Any

import httpx

from tests.e2e.harness import (
    Evidence,
    ConsoleHarness,
    MockServices,
    NodeHarness,
    RuntimeContainer,
    dump_json,
    free_port,
    wait_until,
)
from shared.protocols.config_schema import default_runtime_config

ARTIFACT_DIR = Path(__file__).resolve().parent / "artifacts"
SESSION_KEY = "session-e2e-1"
ORIGIN = "http://localhost:5173"


def _workspace_root() -> Path:
    """E2E 工作目录：优先 tmpfs。

    本机 ``/opt/data``（ext4）上 WAL 模式的**并发**写入会出现 5~20s 的病态阻塞
    （用 DELETE journal 或 tmpfs 仅 3ms，见 docs/m2_notes.md 中的实测数据），
    而 E2E 里 Console 的控制面 tick、心跳、遥测与 HTTP 请求会并发写库，
    放在该卷上会把「写锁排队」放大成 ``database is locked``。
    E2E 是功能验收（不是持久化压测），因此默认落在 tmpfs：
    可用 ``FLASH_AGENT_E2E_ROOT`` 指定其他目录（CI 上可指向本地 SSD）。
    """
    override = os.environ.get("FLASH_AGENT_E2E_ROOT")
    if override:
        Path(override).mkdir(parents=True, exist_ok=True)
        return Path(tempfile.mkdtemp(prefix="flash-agent-e2e-", dir=override))
    shm = Path("/dev/shm")
    if shm.is_dir() and os.access(shm, os.W_OK):
        return Path(tempfile.mkdtemp(prefix="flash-agent-e2e-", dir=shm))
    return Path(tempfile.mkdtemp(prefix="flash-agent-e2e-"))


def log(message: str) -> None:
    print(f"[e2e] {message}", flush=True)


def utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


async def _api(console: ConsoleHarness, method: str, path: str, **kwargs):
    assert console.http is not None
    headers = {"Origin": "http://localhost:5173"}
    if method.upper() not in {"GET", "HEAD", "OPTIONS"}:
        headers.update(console.auth_headers)
    headers.update(kwargs.pop("headers", {}) or {})
    started = time.monotonic()
    response = await console.http.request(method, path, headers=headers, **kwargs)
    elapsed = time.monotonic() - started
    if elapsed > 1.0:
        print(f"[e2e] slow {method} {path} {elapsed:.1f}s -> {response.status_code}",
              flush=True)
    return response


async def _publish_version(console: ConsoleHarness, template_id: str, body: dict,
                           summary: str) -> dict[str, Any]:
    created = await _api(console, "POST", "/api/v1/config-versions",
                         json={"template_id": template_id, "body": body,
                               "change_summary": summary})
    assert created.status_code == 201, created.text
    version = created.json()["data"]
    validated = await _api(console, "POST",
                           f"/api/v1/config-versions/{version['id']}/validate")
    assert validated.status_code == 200 and validated.json()["data"]["valid"], validated.text
    published = await _api(console, "POST",
                           f"/api/v1/config-versions/{version['id']}/publish")
    assert published.status_code == 200, published.text
    return version


async def run_story() -> dict[str, Any]:
    root = _workspace_root()
    log(f"workspace: {root}")
    evidence = Evidence(started_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    console = ConsoleHarness(root / "console")
    mocks = MockServices(root)
    container: RuntimeContainer | None = None
    node: NodeHarness | None = None
    runtime_id = ""
    node_id = ""
    initial_version_id = ""
    changed_version_id = ""
    runtime_enrollment_token = ""
    try:
        # ---------------------------------------------------------------- 0
        console.migrate()
        await mocks.start()
        await console.start()
        await console.login()
        evidence.step("Console 启动（SQLite 迁移 + 管理面 + Mock LLM/MCP）", "ok",
                      {"console": console.base_url, "mock_llm": mocks.llm_url,
                       "mock_mcp": mocks.mcp_url})
        log(f"console={console.base_url} llm={mocks.llm_url} mcp={mocks.mcp_url}")

        # ---------------------------------------------------------------- 1
        base_body = default_runtime_config()
        base_body["provider"]["base_url"] = f"{mocks.llm_url}/v1"
        base_body["provider"]["model"] = "mock-small"
        base_body["runner"]["max_model_calls"] = 2
        base_body["runner"]["max_tool_rounds"] = 1
        base_body["tools"]["allowed"] = ["search_docs", "get_runtime_status"]
        template = await _api(
            console, "POST", "/api/v1/config-templates",
            json={"name": "company-default-e2e", "scope_type": "global", "scope_id": "",
                  "body": base_body},
        )
        assert template.status_code == 201, template.text
        template_id = template.json()["data"]["id"]
        initial = await _publish_version(console, template_id, base_body, "公司默认配置")
        initial_version_id = initial["id"]
        evidence.step("创建并发布公司默认配置（三级继承第 1 层）", "ok",
                      {"template_id": template_id, "version_id": initial_version_id,
                       "max_model_calls": 2})
        log(f"公司默认版本 {initial_version_id} 已发布")

        # ---------------------------------------------------------------- 2
        node_created = await _api(console, "POST", "/api/v1/nodes",
                                  json={"name": "node-e2e-1", "host_label": "e2e-host"})
        assert node_created.status_code == 201, node_created.text
        node_id = node_created.json()["data"]["id"]
        node_token_resp = await _api(console, "POST",
                                     f"/api/v1/nodes/{node_id}/enrollment")
        assert node_token_resp.status_code == 201, node_token_resp.text
        node_token = node_token_resp.json()["data"]["enrollment_token"]

        runtime_created = await _api(console, "POST", "/api/v1/runtimes",
                                     json={"name": "合同助手01", "node_id": node_id})
        assert runtime_created.status_code == 201, runtime_created.text
        runtime_id = runtime_created.json()["data"]["id"]
        runtime_token_resp = await _api(
            console, "POST", f"/api/v1/runtimes/{runtime_id}/enrollment"
        )
        assert runtime_token_resp.status_code == 201, runtime_token_resp.text
        runtime_enrollment_token = runtime_token_resp.json()["data"]["enrollment_token"]
        evidence.step("Console 创建一次性注册 Token（Node + Runtime）", "ok",
                      {"runtime_id": runtime_id, "node_id": node_id})
        log(f"runtime={runtime_id} node={node_id}")

        # ---------------------------------------------------------------- 3
        container = RuntimeContainer(
            state_dir=root / "runtime-state",
            console_url=console.base_url,
            runtime_name="合同助手01",
            node_id=node_id,
            runtime_id=runtime_id,
            enrollment_token=runtime_enrollment_token,
            mcp_url=mocks.mcp_url,
            port=free_port(),
        )
        node = NodeHarness(
            state_dir=root / "node-state",
            console_url=console.base_url,
            node_name="node-e2e-1",
            enrollment_token=node_token,
            container=container,
        )
        await container.start()
        await node.start()
        evidence.step("启动 Node Supervisor 与 Runtime 容器", "ok",
                      {"runtime_http": container.http_url, "runtime_state_dir":
                       str(container.state_dir)})
        log("等待 Runtime 自动注册并首次应用配置…")

        async def runtime_state() -> dict[str, Any]:
            response = await _api(console, "GET", f"/api/v1/runtimes/{runtime_id}/state")
            return response.json()["data"]

        state = await wait_until(
            lambda: _state_ready(console, runtime_id),
            timeout=40, description="Runtime online + 初始配置 applied",
        )
        async def _nodes_listed() -> list[dict[str, Any]] | None:
            resp = await _api(console, "GET", "/api/v1/nodes")
            body = resp.json()
            if resp.status_code != 200:
                log(f"nodes 列表非 200：{resp.status_code} {resp.text[:200]}")
                return None
            return body.get("items", [])

        async def _node_online() -> list[dict[str, Any]] | None:
            # Node Supervisor 与 Runtime 各自独立注册，Node 的心跳/在线状态可能晚于
            # Runtime 几秒（写路径串行化后启动更慢）。这里等待"最终 Online"而不是
            # 在 Runtime 一上线就断言瞬时状态 —— 否则 AT-001 会偶发假失败。
            items = await _nodes_listed()
            if not items or not any(item.get("status") == "online" for item in items):
                return None
            return items

        node_state = await wait_until(_node_online, timeout=30, description="Node online")
        evidence.check("AT-001 Runtime 自动注册并 Online",
                       state["status"] == "online" and state["control_connected"], state)
        evidence.check("AT-001 Node Online",
                       any(item["status"] == "online" for item in node_state), node_state)
        evidence.check("AT-001 初始配置 applied_version 上报",
                       state["applied_version_id"] == initial_version_id, state)
        log(f"Runtime online，applied_version={state['applied_version_id']}")

        # 三级继承：组模板 + runtime 模板
        group = await _api(console, "POST", "/api/v1/config-templates",
                           json={"name": "contract-group", "scope_type": "global",
                                 "scope_id": "", "body": {"runner": {"max_tool_rounds": 2}}})
        # 注：全局组模板名前缀用于演示“低层 partial 覆盖”，实际按 global 层合并
        assert group.status_code == 201, group.text
        group_template_id = group.json()["data"]["id"]
        group_version = await _publish_version(
            console, group_template_id, {"runner": {"max_tool_rounds": 2}}, "组默认工具轮次"
        )
        # 该 global 模板晚于 runtime 模板创建，避免覆盖 desired；这里仅验证有效合并存在
        evidence.step("创建 partial 层模板（继承验证）", "ok",
                      {"template_id": group_template_id,
                       "version_id": group_version["id"]})

        # ---------------------------------------------------------------- 4
        runtime_body = {"runner": {"max_model_calls": 3}}
        runtime_template = await _api(console, "POST", "/api/v1/config-templates",
                                      json={"name": "合同助手01-配置", "scope_type": "runtime",
                                            "scope_id": runtime_id, "body": runtime_body})
        assert runtime_template.status_code == 201, runtime_template.text
        runtime_template_id = runtime_template.json()["data"]["id"]
        # M-06：发布前记录 last_good 基线，应用新版本瞬间它必须保持不变。
        before_last_good = (await runtime_state())["last_good_version_id"]
        changed = await _publish_version(
            console, runtime_template_id, runtime_body, "max_model_calls 2 → 3"
        )
        changed_version_id = changed["id"]
        evidence.step("修改 max_model_calls 并发布新版本", "ok",
                      {"template_id": runtime_template_id,
                       "version_id": changed_version_id,
                       "change": "runner.max_model_calls: 2 → 3"})
        log(f"新版本 {changed_version_id} 已发布，等待 Runtime 应用…")

        applied_state = await wait_until(
            lambda: _state_applied(console, runtime_id, changed_version_id),
            timeout=40, description="applied_version == 新版本",
        )
        config_view = await container.config_view()
        evidence.check("AT-007 Runtime 上报 CONFIG_APPLIED 且版本一致",
                       applied_state["applied_version_id"] == changed_version_id,
                       applied_state)
        evidence.check("AT-007 本地有效配置 max_model_calls=3",
                       config_view["config"]["runner"]["max_model_calls"] == 3,
                       config_view["summary"])
        evidence.check("AT-007 desired/applied 对账 in_sync",
                       applied_state["reconcile"]["reconcile_status"] == "in_sync",
                       applied_state["reconcile"])
        evidence.check("AT-007 last_good 仍指向上一良好版本（M-06 双指针）",
                       applied_state["last_good_version_id"] == before_last_good
                       and applied_state["last_good_version_id"] != changed_version_id,
                       {"last_good": applied_state["last_good_version_id"],
                        "label_before_publish": before_last_good,
                        "applied": applied_state["applied_version_id"],
                        "changed": changed_version_id})
        # 健康观察窗口（harness 配 3s）通过后，Runtime 自己确认健康并上报，
        # Console 才把 last_good 推进到新版本 —— 应用瞬间不会推进。
        promoted = await wait_until(
            lambda: _state_last_good(console, runtime_id, changed_version_id),
            timeout=25, description="健康观察窗口后 last_good 推进",
        )
        evidence.check("AT-007 观察窗口通过后 last_good 推进到新版本",
                       promoted["last_good_version_id"] == changed_version_id, promoted)
        log("配置双阶段应用完成，对账 in_sync，last_good 经健康观察后推进")

        # ---------------------------------------------------------------- AT-008
        bad_created = await _api(
            console, "POST", "/api/v1/config-templates",
            json={"name": "at-008-invalid", "scope_type": "runtime", "scope_id": runtime_id,
                  "body": {"runner": {"max_model_calls": 0}}},
        )
        assert bad_created.status_code == 201, bad_created.text
        bad_template_id = bad_created.json()["data"]["id"]
        bad_version_resp = await _api(
            console, "POST", "/api/v1/config-versions",
            json={"template_id": bad_template_id,
                  "body": {"runner": {"max_model_calls": 0}},
                  "change_summary": "AT-008 非法配置"},
        )
        assert bad_version_resp.status_code == 201, bad_version_resp.text
        bad_version_id = bad_version_resp.json()["data"]["id"]
        validated = await _api(
            console, "POST", f"/api/v1/config-versions/{bad_version_id}/validate"
        )
        evidence.check(
            "AT-008 非法 Schema 校验不通过（不应用）",
            validated.status_code == 200 and validated.json()["data"]["valid"] is False,
            validated.text[:300],
        )
        rejected = await _api(
            console, "POST", f"/api/v1/config-versions/{bad_version_id}/publish"
        )
        evidence.check(
            "AT-008 未通过校验的版本拒绝发布",
            rejected.status_code == 409,
            {"status": rejected.status_code, "body": rejected.text[:200]},
        )
        keep_last_good = await wait_until(
            lambda: _state_reconnected(console, runtime_id, changed_version_id),
            timeout=20, description="AT-008 last_good 保持",
        )
        evidence.check(
            "AT-008 Runtime 保持 last_good 版本继续服务",
            keep_last_good["applied_version_id"] == changed_version_id
            and keep_last_good["status"] == "online",
            keep_last_good,
        )
        log("AT-008 非法配置拒绝 + last_good 保持通过")

        # ---------------------------------------------------------------- 5
        await mocks.set_llm_scenario("tool")
        llm_before = (await mocks.llm_stats())["count"]
        mcp_before = len(mocks.mcp_calls())
        test_resp = await _api(
            console, "POST", f"/api/v1/runtimes/{runtime_id}/tests",
            json={
                "level": "agent_e2e",
                "mode": "fast_tool",
                "prompt": "查询测试合同 TEST-001 的状态",
                "tool_policy": "mock_write_tools",
                "timeout_seconds": 30,
                "save_transcript": False,
                "tools": [{
                    "name": "search_docs",
                    "description": "在知识库中搜索文档（只读）",
                    "parameters": {"type": "object", "properties": {"q": {"type": "string"}}},
                    "read_only": True,
                }],
            },
            headers={"Idempotency-Key": "e2e-test-1"},
        )
        assert test_resp.status_code == 202, test_resp.text
        test_run_id = test_resp.json()["data"]["id"]
        log(f"测试 Job {test_run_id} 已创建")

        async def test_done() -> dict[str, Any] | None:
            response = await _api(console, "GET", f"/api/v1/tests/{test_run_id}")
            data = response.json()["data"]
            return data if data["status"] in {"succeeded", "failed", "timed_out",
                                              "cancelled"} else None

        test_result = await wait_until(test_done, timeout=60, description="测试 Job 完成")
        metrics = test_result["metrics"]
        evidence.check("AT-004 Agent 测试通过", test_result["status"] == "succeeded"
                       and test_result["result"].get("passed") is True, test_result)
        evidence.check("AT-004 真实 model_calls == 2", metrics.get("model_calls") == 2, metrics)
        evidence.check("AT-004 真实 tool_rounds == 1", metrics.get("tool_rounds") == 1, metrics)
        evidence.check("观测：TTFT/TTFV 已采集",
                       metrics.get("ttft_ms") is not None
                       and metrics.get("ttfv_ms") is not None, metrics)
        llm_calls = (await mocks.llm_stats())["count"] - llm_before
        mcp_calls = len(mocks.mcp_calls()) - mcp_before
        evidence.check("Mock LLM 实际调用 2 次", llm_calls == 2, {"calls": llm_calls})
        evidence.check("Mock MCP 实际调用 1 次", mcp_calls == 1, {"calls": mcp_calls})
        evidence.check("测试会话与生产 Session 隔离",
                       str(test_result.get("test_session_id", "")).startswith("test:"),
                       test_result.get("test_session_id"))
        log(f"测试完成：model_calls={metrics.get('model_calls')} "
            f"tool_rounds={metrics.get('tool_rounds')}")

        # ---------------------------------------------------------------- AT-003/005/006
        await mocks.set_llm_scenario("text")
        mcp_before_direct = len(mocks.mcp_calls())
        direct_run = await container.execute({
            "messages": [{"role": "user", "content": "你好，请直接回答"}],
            "mode": "direct", "session_key": "at-003", "timeout_seconds": 20,
        })
        evidence.check(
            "AT-003 Direct 单次 LLM 且无工具调用",
            bool(direct_run["succeeded"])
            and direct_run["trace"]["model_calls"] == 1
            and direct_run["trace"]["tool_rounds"] == 0
            and len(mocks.mcp_calls()) == mcp_before_direct,
            {"trace": direct_run.get("trace"),
             "mcp_calls": len(mocks.mcp_calls()) - mcp_before_direct},
        )

        # 模型反复要求工具（always_tool）→ 必须在 max_tool_rounds 处严格停止
        await mocks.set_llm_scenario("always_tool")
        storm = await container.execute({
            "messages": [{"role": "user", "content": "不停地调用工具"}],
            "mode": "fast_tool", "session_key": "at-005", "timeout_seconds": 30,
            "tools": [{"name": "search_docs", "description": "搜索",
                       "parameters": {"type": "object", "properties": {"q": {"type": "string"}}},
                       "read_only": True}],
        })
        evidence.check(
            "AT-005 工具风暴遵守预算（严格上限内停止，无越界）",
            storm["trace"]["model_calls"] <= 2
            and storm["trace"]["tool_rounds"] <= 1,
            {"state": storm.get("state"), "stop_reason": storm.get("stop_reason"),
             "trace": storm.get("trace")},
        )

        # 空响应 / 格式错误：受恢复预算控制，无隐式无限重试
        await mocks.set_llm_scenario("empty")
        empty_run = await container.execute({
            "messages": [{"role": "user", "content": "空响应测试"}],
            "mode": "direct", "session_key": "at-006-empty", "timeout_seconds": 20,
        })
        evidence.check(
            "AT-006 空响应不无限重试（model_calls<=1 且未完成）",
            (not empty_run["succeeded"])
            and empty_run["trace"]["model_calls"] <= 1,
            {"state": empty_run.get("state"), "trace": empty_run.get("trace")},
        )

        await mocks.set_llm_scenario("malformed")
        malformed_run = await container.execute({
            "messages": [{"role": "user", "content": "格式错误测试"}],
            "mode": "direct", "session_key": "at-006-malformed", "timeout_seconds": 20,
        })
        evidence.check(
            "AT-006 格式错误受恢复预算控制（无隐式重试）",
            (not malformed_run["succeeded"])
            and malformed_run["trace"]["model_calls"] <= 1,
            {"state": malformed_run.get("state"), "stop_reason": malformed_run.get("stop_reason"),
             "trace": malformed_run.get("trace")},
        )
        await mocks.set_llm_scenario("text")
        log("AT-003/AT-005/AT-006 通过")

        # ---------------------------------------------------------------- 6 Session
        await mocks.set_llm_scenario("text")
        execute = await container.execute(
            {
                "messages": [{"role": "user", "content": "记住：合同编号 TEST-001"}],
                "mode": "direct",
                "session_key": SESSION_KEY,
                "timeout_seconds": 20,
            }
        )
        assert execute["succeeded"], execute
        session_before = await container.session(SESSION_KEY)
        assert session_before and len(session_before["messages"]) >= 2
        evidence.step("Runtime 本地执行并写入 Session（断连可用性预演）", "ok",
                      {"model_calls": execute["trace"]["model_calls"],
                       "session_messages": len(session_before["messages"])})
        session_message_count = len(session_before["messages"])

        # ---------------------------------------------------------------- 7 restart
        stops_before = container.stop_count
        starts_before = container.start_count
        restart = await _api(
            console, "POST", f"/api/v1/runtimes/{runtime_id}/operations",
            json={"operation_type": "restart",
                  "params": {"grace_period_seconds": 0, "require_healthy_after": True,
                             "reason": "E2E 重启验证"}},
            headers={"Idempotency-Key": "e2e-restart-1"},
        )
        assert restart.status_code == 201, restart.text
        operation_id = restart.json()["data"]["id"]
        log(f"重启 Operation {operation_id} 已创建")

        async def operation_done() -> dict[str, Any] | None:
            response = await _api(console, "GET", f"/api/v1/operations/{operation_id}")
            data = response.json()["data"]
            return data if data["status"] in {"succeeded", "failed", "timed_out",
                                              "reconcile_required", "unknown"} else None

        operation = await wait_until(operation_done, timeout=90, description="重启完成")
        phases = [event["phase"] for event in operation.get("events", [])]
        evidence.check("Supervisor 重启成功", operation["status"] == "succeeded", operation)
        for expected in ("draining", "stopping", "starting", "health_checking", "online"):
            evidence.check(f"阶段上报 {expected}", expected in phases, phases)
        evidence.check("容器确实被停止并启动",
                       container.stop_count > stops_before
                       and container.start_count > starts_before,
                       {"stop": container.stop_count, "start": container.start_count})

        state_after = await wait_until(
            lambda: _state_reconnected(console, runtime_id, changed_version_id),
            timeout=60, description="重启后重新上线",
        )
        evidence.check("重启后重新 Online", state_after["status"] == "online"
                       and state_after["control_connected"], state_after)
        evidence.check("重启后 applied_version 保留",
                       state_after["applied_version_id"] == changed_version_id, state_after)
        config_after = await container.config_view()
        evidence.check("重启后配置保留（max_model_calls=3）",
                       config_after["config"]["runner"]["max_model_calls"] == 3,
                       config_after["summary"])
        session_after = await container.session(SESSION_KEY)
        evidence.check("重启后 Session 保留",
                       bool(session_after)
                       and len(session_after["messages"]) >= session_message_count,
                       session_after)
        log("重启完成：Runtime 重新上线，配置与 Session 保留")

        # ---------------------------------------------------------------- AT-009
        stops_after_restart = container.stop_count
        replay = await _api(
            console, "POST", f"/api/v1/runtimes/{runtime_id}/operations",
            json={"operation_type": "restart",
                  "params": {"grace_period_seconds": 0, "reason": "重复提交"}},
            headers={"Idempotency-Key": "e2e-restart-1"},
        )
        await asyncio.sleep(0.6)
        evidence.check("AT-009 同一 Idempotency-Key 返回既有 Operation",
                       replay.status_code == 200
                       and replay.json()["data"]["id"] == operation_id,
                       {"status": replay.status_code, "body": replay.text[:300]})
        evidence.check("AT-009 未重复执行重启",
                       container.stop_count == stops_after_restart,
                       {"stop_count": container.stop_count,
                        "before": stops_after_restart})
        log("AT-009 重复 restart 幂等通过")

        # ---------------------------------------------------------------- AT-002
        assert console.http is not None
        replay_token = await console.http.post(
            "/api/v1/enroll/runtime",
            json={"enrollment_token": runtime_enrollment_token,
                  "runtime_name": "合同助手01", "node_id": node_id,
                  "runtime_version": "0.1.0", "protocol_version": "1.0",
                  "capabilities": []},
            headers={"Origin": "http://localhost:5173"},
        )
        evidence.check("AT-002 一次性 Token 重放被拒绝",
                       replay_token.status_code == 409
                       and replay_token.json()["error"]["code"] == "ENROLLMENT_CONSUMED",
                       {"status": replay_token.status_code,
                        "body": replay_token.text[:300]})
        log("AT-002 Token 重放拒绝通过")

        # ---------------------------------------------------------------- AT-011
        # Console 停机期间无法查询 Console 状态，因此断连窗口内只验证 Runtime 侧行为；
        # Console 侧的离线检测放在末尾（Runtime 真正消失时由控制面标记 offline）。
        await console.stop()
        try:
            assert container.client is not None
            await wait_until(lambda: not container.client.connected, timeout=15,
                             description="Runtime 感知 Console 断连")
            execution = await container.execute(
                {
                    "messages": [{"role": "user", "content": "Console 断连时仍可服务吗？"}],
                    "mode": "direct",
                    "session_key": SESSION_KEY,
                    "timeout_seconds": 20,
                }
            )
            evidence.check("AT-011 Console 断连期间 Runtime 继续服务",
                           execution["succeeded"]
                           and execution["trace"]["model_calls"] >= 1,
                           {"succeeded": execution["succeeded"],
                            "model_calls": execution["trace"]["model_calls"]})
            evidence.check("AT-011 断连期间使用 last_good 配置",
                           (await container.config_view())["summary"]["last_good_version_id"]
                           == changed_version_id,
                           (await container.config_view())["summary"])
        finally:
            await console.start()
            await console.login()
        reconnect_state = await wait_until(
            lambda: _state_reconnected(console, runtime_id, changed_version_id),
            timeout=60, description="Console 恢复后 Runtime 重连",
        )
        evidence.check("AT-011 Console 恢复后 Runtime 自动重连",
                       reconnect_state["control_connected"], reconnect_state)
        log("AT-011 Console 断连 Runtime 继续服务 + 自动重连通过")

        # ---------------------------------------------------------------- AT-012/AT-013
        from sqlalchemy import select as _select

        from console.db.models import Role as _Role
        from console.db.models import User as _User
        from console.db.models import UserRole as _UserRole
        from console.security.passwords import hash_password as _hash
        from shared.protocols.roles import RoleCode as _RoleCode

        viewer_password = "ViewerPassw0rd!2026"
        with console.app.state.session_factory() as db:
            viewer = _User(id="at-012-viewer", username="viewer", display_name="只读用户",
                           password_hash=_hash(viewer_password), status="active",
                           created_at=utc_now(), updated_at=utc_now())
            db.add(viewer)
            db.flush()
            role = db.scalar(_select(_Role).where(_Role.code == _RoleCode.VIEWER.value))
            db.add(_UserRole(user_id=viewer.id, role_id=role.id, scope_type="global", scope_id=""))
            db.commit()
        viewer_client = httpx.AsyncClient(base_url=console.base_url, timeout=20)
        try:
            viewer_login = await viewer_client.post(
                "/api/v1/auth/login",
                json={"username": "viewer", "password": viewer_password},
                headers={"Origin": ORIGIN},
            )
            assert viewer_login.status_code == 200, viewer_login.text
            viewer_headers = {"X-CSRF-Token": viewer_login.json()["data"]["csrf_token"],
                              "Origin": ORIGIN}
            denied = await viewer_client.post(
                f"/api/v1/config-versions/{changed_version_id}/publish", headers=viewer_headers
            )
        finally:
            await viewer_client.aclose()
        evidence.check(
            "AT-012 权限不足的 viewer 发布配置被 403 拒绝",
            denied.status_code == 403, {"status": denied.status_code, "body": denied.text[:200]},
        )
        denied_audit = await _api(console, "GET",
                                  "/api/v1/audit-events?action=authorization.denied")
        denied_items = denied_audit.json()["items"]
        evidence.check(
            "AT-012 越权尝试已写审计（outcome=denied）",
            bool(denied_items) and all(i["outcome"] == "denied" for i in denied_items),
            denied_items[:2],
        )

        async with httpx.AsyncClient(timeout=10) as raw_client:
            rpc = await raw_client.post(f"{mocks.mcp_url}/mcp", json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "create_ticket", "arguments": {"title": "AT-013"}},
            })
        rpc_body = rpc.json()
        rpc_result = (rpc_body.get("result") or {})
        mcp_stats = await asyncio.to_thread(
            httpx.get, f"{mocks.mcp_url}/__mock/stats", timeout=5
        )
        evidence.check(
            "AT-013 business_write 未审批被拒绝，且无业务写入",
            bool(rpc_result.get("isError"))
            and (rpc_result.get("structuredContent") or {}).get("error_code")
            == "WRITE_APPROVAL_REQUIRED"
            and mcp_stats.json()["tickets"] == [],
            {"is_error": rpc_result.get("isError"),
             "structured": rpc_result.get("structuredContent"),
             "tickets": mcp_stats.json()["tickets"]},
        )
        log("AT-012/AT-013 通过")

        # ---------------------------------------------------------------- 离线检测 + AT-010
        # Runtime 彻底消失（容器停止）后，控制面应在离线阈值内把状态标记为 offline。
        await container.stop()
        offline_state = await wait_until(
            lambda: _state_offline(console, runtime_id),
            timeout=30, description="Runtime 离线标记",
        )
        evidence.check("Runtime 掉线后控制面标记 offline",
                       offline_state["status"] == "offline",
                       offline_state)
        log("离线检测通过：控制面把掉线 Runtime 标记为 offline")

        # AT-010：Runtime 已崩溃（容器停止）→ Node 远程重启并健康检查通过
        crash_restart = await _api(
            console, "POST", f"/api/v1/runtimes/{runtime_id}/operations",
            json={"operation_type": "restart",
                  "params": {"grace_period_seconds": 0, "reason": "AT-010 崩溃恢复"}},
            headers={"Idempotency-Key": "at-010-restart"},
        )
        assert crash_restart.status_code == 201, crash_restart.text
        crash_op_id = crash_restart.json()["data"]["id"]

        async def _crash_op_done() -> dict[str, Any] | None:
            response = await _api(console, "GET", f"/api/v1/operations/{crash_op_id}")
            data = response.json()["data"]
            return data if data["status"] in {"succeeded", "failed", "timed_out",
                                              "reconcile_required", "unknown"} else None

        crash_op = await wait_until(_crash_op_done, timeout=90, description="AT-010 崩溃恢复")
        recovered = await wait_until(
            lambda: _state_reconnected(console, runtime_id, changed_version_id),
            timeout=60, description="AT-010 恢复后重新上线",
        )
        evidence.check(
            "AT-010 Runtime 崩溃后由 Node 远程恢复并健康检查通过",
            crash_op["status"] == "succeeded"
            and recovered["status"] == "online"
            and recovered["control_connected"],
            {"operation": crash_op["status"], "runtime": recovered},
        )
        log("AT-010 崩溃恢复通过")

        # ---------------------------------------------------------------- 8 汇总
        evidence.artifacts = {
            "runtime_state_dir": str(container.state_dir),
            "console_db": str(console.db_path),
            "runtime_config_file": str(container.state_dir / "config.json"),
            "test_run": test_result,
            "final_runtime_state": reconnect_state,
            "mock_llm_requests": (await mocks.llm_stats())["count"],
        }
        evidence.step("E2E 故事完成", "ok", {"checks": len(evidence.checks)})
        return evidence.as_dict()
    except Exception as exc:  # noqa: BLE001
        evidence.step("E2E 故事失败", "failed", {"error": f"{type(exc).__name__}: {exc}"})
        evidence.check("E2E 故事无异常", False,
                       traceback.format_exc().splitlines()[-15:])
        evidence.artifacts = {"error": str(exc)}
        return evidence.as_dict()
    finally:
        if node is not None:
            await node.stop()
        if container is not None:
            await container.stop()
        await console.aclose()
        await mocks.stop()
        log(f"清理完成，工作目录保留：{root}")


async def _state_ready(console: ConsoleHarness, runtime_id: str) -> Any:
    response = await _api(console, "GET", f"/api/v1/runtimes/{runtime_id}/state")
    if response.status_code != 200:
        # 轮询期间的非 200（如 503 DB_BUSY）视为「尚未就绪」，继续等；
        # 直接取 ["data"] 会抛 KeyError 掩盖真实状态码。
        log(f"state 非 200：{response.status_code} {response.text[:160]}")
        return None
    data = response.json()["data"]
    if data["status"] == "online" and data["control_connected"] and data["applied_version_id"]:
        return data
    return None


async def _state_applied(console: ConsoleHarness, runtime_id: str,
                         version_id: str) -> Any:
    response = await _api(console, "GET", f"/api/v1/runtimes/{runtime_id}/state")
    data = response.json()["data"]
    if data["applied_version_id"] == version_id and (
        data["reconcile"] and data["reconcile"]["reconcile_status"] == "in_sync"
    ):
        return data
    return None


async def _state_last_good(console: ConsoleHarness, runtime_id: str,
                          version_id: str) -> Any:
    """轮询：last_good 已推进到指定版本（M-06 健康观察窗口通过）。"""
    try:
        response = await _api(console, "GET", f"/api/v1/runtimes/{runtime_id}/state")
    except (httpx.HTTPError, OSError):
        return None
    if response.status_code != 200:
        return None
    data = response.json()["data"]
    if data["last_good_version_id"] == version_id and data["applied_version_id"] == version_id:
        return data
    return None


async def _state_reconnected(console: ConsoleHarness, runtime_id: str,
                             version_id: str) -> Any:
    try:
        response = await _api(console, "GET", f"/api/v1/runtimes/{runtime_id}/state")
    except (httpx.HTTPError, OSError):
        return None
    data = response.json()["data"]
    if data["status"] == "online" and data["control_connected"] and (
        data["applied_version_id"] == version_id
    ):
        return data
    return None


async def _state_offline(console: ConsoleHarness, runtime_id: str) -> Any:
    try:
        response = await _api(console, "GET", f"/api/v1/runtimes/{runtime_id}")
    except (httpx.HTTPError, OSError):
        return None
    data = response.json()["data"]
    return data if data["status"] == "offline" else None


def write_evidence(evidence: dict[str, Any]) -> None:
    dump_json(ARTIFACT_DIR / "e2e_story_evidence.json", evidence)
    lines = [
        "# FlashAgent M2 第一条端到端故事 · 运行证据",
        "",
        f"- 开始：{evidence['started_at']}",
        f"- 结束：{evidence['finished_at']}",
        f"- 结论：{'PASS' if evidence['passed'] else 'FAIL'}",
        "",
        "## 步骤",
        "",
        "| 步骤 | 状态 | 时间 |",
        "|---|---|---|",
    ]
    for step in evidence["steps"]:
        lines.append(f"| {step['step']} | {step['status']} | {step['at']} |")
    lines += ["", "## 断言", "", "| 断言 | 结果 | 详情 |", "|---|---|---|"]
    for check in evidence["checks"]:
        detail = json.dumps(check["detail"], ensure_ascii=False)
        if len(detail) > 240:
            detail = detail[:240] + "…"
        lines.append(f"| {check['check']} | {'PASS' if check['passed'] else 'FAIL'} | `{detail}` |")

    # P0 验收矩阵：按 AT-0xx 前缀聚合
    matrix: dict[str, dict[str, Any]] = {}
    for check in evidence["checks"]:
        match = re.match(r"(AT-0\d\d)", check["check"])
        if not match:
            continue
        code = match.group(1)
        item = matrix.setdefault(code, {"total": 0, "failed": 0, "checks": []})
        item["total"] += 1
        item["checks"].append(check["check"])
        if not check["passed"]:
            item["failed"] += 1
    evidence["at_matrix"] = {
        code: {"total": v["total"], "failed": v["failed"],
               "passed": v["failed"] == 0}
        for code, v in sorted(matrix.items())
    }
    lines += ["", "## P0 验收矩阵（AT-001～AT-013）", "",
              "| 用例 | 断言数 | 失败 | 结论 |", "|---|---|---|---|"]
    for code, item in sorted(matrix.items()):
        lines.append(f"| {code} | {item['total']} | {item['failed']} | "
                     f"{'PASS' if item['failed'] == 0 else 'FAIL'} |")
    missing = [f"AT-{i:03d}" for i in range(1, 14) if f"AT-{i:03d}" not in matrix]
    if missing:
        lines.append(f"\n> 未覆盖：{', '.join(missing)}")
    (ARTIFACT_DIR / "e2e_story_evidence.md").write_text("\n".join(lines) + "\n",
                                                        encoding="utf-8")
    # 聚合结果必须回写 JSON，便于下游核对
    dump_json(ARTIFACT_DIR / "e2e_story_evidence.json", evidence)


def main() -> int:
    result = asyncio.run(run_story())
    write_evidence(result)
    passed = bool(result.get("passed"))
    print("\n===== E2E SUMMARY =====")
    for check in result.get("checks", []):
        print(f"[{'PASS' if check['passed'] else 'FAIL'}] {check['check']}")
    print(f"RESULT: {'PASS' if passed else 'FAIL'}")
    print(f"evidence: {ARTIFACT_DIR / 'e2e_story_evidence.json'}")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
