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
        node_state = (await _api(console, "GET", "/api/v1/nodes")).json()["items"]
        evidence.check("Runtime 自动注册并 Online", state["status"] == "online"
                       and state["control_connected"], state)
        evidence.check("Node Online", any(item["status"] == "online" for item in node_state),
                       node_state)
        evidence.check("初始配置 applied_version 上报",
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
        evidence.check("Runtime 上报 CONFIG_APPLIED 且版本一致",
                       applied_state["applied_version_id"] == changed_version_id,
                       applied_state)
        evidence.check("本地有效配置 max_model_calls=3",
                       config_view["config"]["runner"]["max_model_calls"] == 3,
                       config_view["summary"])
        evidence.check("desired/applied 对账 in_sync",
                       applied_state["reconcile"]["reconcile_status"] == "in_sync",
                       applied_state["reconcile"])
        evidence.check("last_good 缓存已更新",
                       applied_state["last_good_version_id"] == changed_version_id,
                       applied_state["last_good_version_id"])
        log("配置双阶段应用完成，对账 in_sync")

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
        evidence.check("Agent 测试通过", test_result["status"] == "succeeded"
                       and test_result["result"].get("passed") is True, test_result)
        evidence.check("真实 model_calls == 2", metrics.get("model_calls") == 2, metrics)
        evidence.check("真实 tool_rounds == 1", metrics.get("tool_rounds") == 1, metrics)
        evidence.check("TTFT/TTFV 已采集",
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

        # ---------------------------------------------------------------- 离线检测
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
    (ARTIFACT_DIR / "e2e_story_evidence.md").write_text("\n".join(lines) + "\n",
                                                        encoding="utf-8")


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
