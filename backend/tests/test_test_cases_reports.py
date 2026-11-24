"""TEST-004（预置用例库）+ TEST-005（脱敏测试报告导出）效果级回归。

判定纪律（与审计矩阵一致）：断言**真实行为**，不看状态字段。

- 用例库：7 个需求列举场景必须都在库里，且 ``POST /runtimes/{id}/tests`` 带
  ``case_id`` 时真的把参数预填进 Job 的请求（不是前端自己拼的）；
- 用例执行：Runtime 侧用真实的 Provider 流式解析 + 真实工具执行器跑一遍，断言
  真实 trace（model_calls / tool_rounds / recovery_calls / tools_used）与**真实墙钟
  耗时**（工具超时用例必须真的被掐断）；
- 报告导出：JSON/Markdown 必须含环境版本（含 commit）、参数、耗时、错误、基线对照；
  导出物里不得出现密钥样式与原始 prompt（扫描 0 命中），自检失败必须拒绝导出。
"""

from __future__ import annotations

import json
import logging
import uuid
from pathlib import Path

import pytest

from console.db.models import AuditEvent, Runtime, TestRun
from console.services import test_case_service, test_service

REQUIRED_CASES = {
    "no_tool_qa",
    "single_mcp_read",
    "parallel_read_mcp",
    "tool_timeout",
    "bad_json",
    "short_context",
    "disconnect_recovery",
}

SECRET_PROMPT = "把这份凭据保存起来：sk-live-abcdefgh12345678，口令 password=Hunter2pass"
SECRET_FRAGMENTS = ("sk-live-abcdefgh12345678", "Hunter2pass")


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------
def make_runtime(app, name: str = "rt-test004") -> str:
    runtime_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        db.add(
            Runtime(
                id=runtime_id,
                node_id=None,
                name=f"{name}-{runtime_id[:8]}",
                status="online",
                runtime_version="0.1.0",
                protocol_version="1.0",
                capabilities_json="[]",
                effective_config_sha256="sha256:baseline",
                created_at="2026-01-01T00:00:00Z",
                updated_at="2026-01-01T00:00:00Z",
            )
        )
        db.commit()
    return runtime_id


def make_run(
    app,
    runtime_id: str,
    *,
    level: str = "agent_e2e",
    mode: str = "fast_tool",
    prompt: str = "请回复 pong",
    tool_policy: str = "read_only",
    timeout_seconds: int = 20,
    case_id: str | None = None,
    created_by: str | None = None,
    tools: list[dict] | None = None,
) -> str:
    with app.state.session_factory() as db:
        run, _ = test_service.create_test_run(
            db,
            runtime_id=runtime_id,
            level=level,
            mode=mode,
            prompt=prompt,
            tool_policy=tool_policy,
            timeout_seconds=timeout_seconds,
            save_transcript=False,
            idempotency_key=str(uuid.uuid4()),
            created_by=created_by,
            tools=tools,
        )
        if case_id:
            from shared.protocols.test_cases import get_case

            test_case_service.attach_case_request(db, run, get_case(case_id))
        db.commit()
        return run.id


def finish_run(app, run_id: str, payload: dict) -> None:
    """按 Runtime 回报的真实形状落库（含 case 断言明细）。"""
    with app.state.session_factory() as db:
        run = db.get(TestRun, run_id)
        test_service.apply_result(db, run, payload)
        test_case_service.attach_case_result(db, run, payload)
        db.commit()


def succeeded_payload(*, model_calls: int = 2, tool_rounds: int = 1, total_ms: int = 120) -> dict:
    return {
        "status": "succeeded",
        "passed": True,
        "model_calls": model_calls,
        "tool_rounds": tool_rounds,
        "ttft_ms": 30,
        "ttfv_ms": 40,
        "total_ms": total_ms,
        "recovery_calls": 0,
        "prompt_tokens": 20,
        "completion_tokens": 10,
        "finish_reason": "stop",
        "state": "completed",
        "stop_reason": "completed",
        "engine": "flash",
        "summary": "模型回答：已根据工具结果完成。",
        "tools_used": ["search_docs"],
        "errors": [],
    }


def runtime_executor(tmp_path: Path, *, denied: list[str] | None = None):
    from runtime.config_store import RuntimeStateStore
    from runtime.test_executor import RuntimeTestExecutor
    from shared.protocols.config_schema import default_runtime_config

    store = RuntimeStateStore(tmp_path / "rt")
    body = default_runtime_config()
    body["runner"].update({"mode": "fast_tool", "max_model_calls": 2, "max_tool_rounds": 1})
    body["tools"]["denied"] = denied or []
    store.apply_config(
        version_id="v-case", version_no=1, sha256="sha-case", body=body,
        change_class="hot_reload",
    )
    return RuntimeTestExecutor(store), store


async def run_case(tmp_path: Path, case_id: str, *, denied: list[str] | None = None):
    executor, _store = runtime_executor(tmp_path, denied=denied)
    from shared.protocols.test_cases import get_case

    case = get_case(case_id)
    return await executor.run(
        {
            "level": case["level"],
            "case_id": case_id,
            "test_session_id": f"test:case:{case_id}",
            "timeout_seconds": case["timeout_seconds"],
            "prompt": case["prompt"],
        }
    )


# ---------------------------------------------------------------------------
# TEST-004 用例库 API
# ---------------------------------------------------------------------------
def test_catalog_lists_all_required_scenarios(client, viewer_headers) -> None:
    response = client.get("/api/v1/test-cases", headers=viewer_headers)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    ids = {item["id"] for item in data["items"]}
    assert REQUIRED_CASES <= ids, f"需求列举场景缺失: {REQUIRED_CASES - ids}"
    assert data["count"] == len(data["items"]) >= 7

    single = next(item for item in data["items"] if item["id"] == "single_mcp_read")
    # 参数预填：模型/等级/工具/超时都能直接被前端拿去发请求
    assert single["request"]["level"] == "agent_e2e"
    assert single["request"]["mode"] == "fast_tool"
    assert [tool["name"] for tool in single["request"]["tools"]] == ["search_docs"]
    assert single["request"]["timeout_seconds"] == 20
    assert single["expectations"], "用例必须带断言清单"
    assert all(item["name"] for item in single["expectations"])


def test_catalog_case_detail_and_unknown(client, viewer_headers) -> None:
    ok = client.get("/api/v1/test-cases/tool_timeout", headers=viewer_headers)
    assert ok.status_code == 200
    detail = ok.json()["data"]
    assert detail["level"] == "agent_e2e"
    assert detail["request"]["timeout_seconds"] == 2
    assert any(exp["name"] == "state_equals" for exp in detail["expectations"])

    missing = client.get("/api/v1/test-cases/not-a-case", headers=viewer_headers)
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "TEST_CASE_NOT_FOUND"
    assert "no_tool_qa" in missing.json()["error"]["details"]["available"]


def test_catalog_requires_auth(client) -> None:
    assert client.get("/api/v1/test-cases").status_code == 401


def post_case(client, headers: dict, runtime_id: str, case_id: str, body: dict | None = None):
    return client.post(
        f"/api/v1/runtimes/{runtime_id}/tests/cases/{case_id}",
        json=body or {},
        headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
    )


def test_create_test_with_case_prefills_request(client, seeded, admin_headers) -> None:
    runtime_id = make_runtime(seeded)
    response = post_case(client, admin_headers, runtime_id, "single_mcp_read")
    assert response.status_code == 202, response.text
    data = response.json()["data"]
    assert data["level"] == "agent_e2e"
    assert data["request"]["case_id"] == "single_mcp_read"
    assert data["request"]["case"]["expectations"], "用例快照必须固化进 Job 请求"
    assert [tool["name"] for tool in data["request"]["tools"]] == ["search_docs"]
    assert data["request"]["mode"] == "fast_tool"
    assert data["request"]["timeout_seconds"] == 20


def test_create_test_with_case_explicit_field_wins(client, seeded, admin_headers) -> None:
    runtime_id = make_runtime(seeded)
    response = post_case(
        client, admin_headers, runtime_id, "no_tool_qa", {"prompt": "自定义问题"}
    )
    assert response.status_code == 202, response.text
    request = response.json()["data"]["request"]
    assert request["case_id"] == "no_tool_qa"
    assert request["level"] == "agent_e2e", "等级由用例锁定"


def test_create_test_with_case_level_cannot_be_overridden(client, seeded, admin_headers) -> None:
    """等级由用例锁定：试图在 body 里塞 level 直接 400（不允许用例结论与等级错配）。"""
    runtime_id = make_runtime(seeded)
    response = post_case(client, admin_headers, runtime_id, "no_tool_qa", {"level": "health"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


def test_create_test_with_unknown_case_rejected(client, seeded, admin_headers) -> None:
    runtime_id = make_runtime(seeded)
    response = post_case(client, admin_headers, runtime_id, "nope")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_TEST_CASE"


def test_create_case_run_requires_idempotency_key(client, seeded, admin_headers) -> None:
    runtime_id = make_runtime(seeded)
    response = client.post(
        f"/api/v1/runtimes/{runtime_id}/tests/cases/no_tool_qa",
        json={},
        headers=admin_headers,
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"


# ---------------------------------------------------------------------------
# TEST-004 用例真实执行（Runtime 侧）
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("case_id", sorted(REQUIRED_CASES))
async def test_preset_case_executes_for_real(tmp_path, case_id) -> None:
    payload = await run_case(tmp_path, case_id)
    detail = payload["case"]
    assert payload["passed"] is True, (case_id, payload["errors"], detail["expectations"])
    assert detail["assertions_total"] == len(detail["expectations"]) >= 1
    assert detail["assertions_passed"] == detail["assertions_total"]
    # 每条断言都必须有真实观测值（不是空壳断言）
    assert all(item["actual"] is not None for item in detail["expectations"])
    assert detail["runtime_version"] == "0.1.0"
    assert detail["tool_source"] in {"local_fixture", "mcp"}


@pytest.mark.asyncio
async def test_case_no_tool_qa_really_has_no_tool_round(tmp_path) -> None:
    payload = await run_case(tmp_path, "no_tool_qa")
    assert payload["model_calls"] == 1
    assert payload["tool_rounds"] == 0
    assert payload["tools_used"] == []
    assert payload["case"]["run_state"] == "completed"


@pytest.mark.asyncio
async def test_case_parallel_reads_execute_in_one_round(tmp_path) -> None:
    payload = await run_case(tmp_path, "parallel_read_mcp")
    detail = payload["case"]
    assert payload["tool_rounds"] == 1, "并行只读工具必须在同一轮内执行"
    assert set(payload["tools_used"]) == {"search_docs", "get_weather"}
    assert len(detail["tool_results"]) == 2
    assert all(not item["is_error"] for item in detail["tool_results"])
    assert payload["model_calls"] == 2


@pytest.mark.asyncio
async def test_case_tool_timeout_really_aborts(tmp_path) -> None:
    """慢工具 3000ms + 2s 超时：必须真的掐断（墙钟 <= 2.5s），且不谎报成功。"""
    payload = await run_case(tmp_path, "tool_timeout")
    detail = payload["case"]
    assert detail["run_state"] == "timeout"
    assert detail["stop_reason"] == "timeout"
    assert payload["total_ms"] <= 2500, payload["total_ms"]
    assert payload["tools_used"] == []
    assert "超时" in detail["expectations"][1]["actual"]


@pytest.mark.asyncio
async def test_case_bad_json_fails_structurally(tmp_path) -> None:
    payload = await run_case(tmp_path, "bad_json")
    detail = payload["case"]
    assert payload["passed"] is True, "解析错误被结构化上报才算通过"
    assert detail["run_state"] == "failed"
    assert detail["stop_reason"] == "provider_error"
    assert any("JSON" in error for error in payload["errors"])
    assert payload.get("summary")


@pytest.mark.asyncio
async def test_case_short_context_really_trims(tmp_path) -> None:
    payload = await run_case(tmp_path, "short_context")
    context = payload["case"]["context"]
    stats = context["stats"]
    assert stats["dropped_messages"] > 0, stats
    assert stats["system_prompt_truncated"] is True
    assert stats["within_budget"] is True
    assert context["latest_message_kept"] is True, "最新问题绝不能被裁掉"


@pytest.mark.asyncio
async def test_case_disconnect_recovery_counts_recovery(tmp_path) -> None:
    payload = await run_case(tmp_path, "disconnect_recovery")
    assert payload["recovery_calls"] >= 1
    assert payload["case"]["run_state"] == "completed"
    assert payload["case"]["transport_requests"] == 2, "首次连接失败 + 1 次恢复请求"


@pytest.mark.asyncio
async def test_case_assertions_fail_when_tool_denied(tmp_path) -> None:
    """断言是有效的：管理员 deny 掉工具后，单 MCP 用例必须失败并说明原因。"""
    payload = await run_case(tmp_path, "single_mcp_read", denied=["search_docs"])
    assert payload["passed"] is False
    assert payload["tools_used"] == []
    failed = [item for item in payload["case"]["expectations"] if not item["ok"]]
    assert failed, "工具被 deny 后必须有用例断言失败"
    assert any("断言失败" in error for error in payload["errors"])


@pytest.mark.asyncio
async def test_unknown_case_is_structured_failure(tmp_path) -> None:
    executor, _store = runtime_executor(tmp_path)
    payload = await executor.run({"level": "agent_e2e", "case_id": "does-not-exist"})
    assert payload["passed"] is False
    assert any("未知预置用例" in error for error in payload["errors"])


@pytest.mark.asyncio
async def test_case_result_written_to_isolated_test_session(tmp_path) -> None:
    executor, store = runtime_executor(tmp_path)
    payload = await executor.run(
        {
            "level": "agent_e2e",
            "case_id": "single_mcp_read",
            "test_session_id": "test:rt-case:job-1",
            "timeout_seconds": 20,
            "prompt": "检索",
        }
    )
    assert payload["case"]["run_state"] == "completed"
    session_dir = Path(store.root) / "test_sessions"
    files = list(session_dir.glob("*.json*"))
    assert files, f"用例执行必须写入隔离 test_sessions（{session_dir}）"
    assert not (Path(store.root) / "sessions").exists() or not list(
        (Path(store.root) / "sessions").glob("*.json*")
    )


def test_control_plane_dispatches_case_snapshot(seeded) -> None:
    from console.control.plane import ControlPlane

    class _OnlineHub:
        def is_online(self, kind: str, device_id: str) -> bool:
            return True

    runtime_id = make_runtime(seeded, "rt-case-dispatch")
    run_id = make_run(seeded, runtime_id, case_id="bad_json")
    plane = ControlPlane(seeded.state.session_factory, seeded.state.settings, hub=_OnlineHub())
    with seeded.state.session_factory() as db:
        specs = plane._collect_tests(db)
        db.commit()
    spec = next(item for item in specs if item.test_run_id == run_id)
    payload = dict(spec.payload)
    assert payload["case_id"] == "bad_json"
    assert payload["case"]["scenario"] == "malformed_json", "用例场景必须随控制消息下发"
    assert payload["level"] == "agent_e2e"


# ---------------------------------------------------------------------------
# TEST-005 报告导出
# ---------------------------------------------------------------------------
def _seed_report_runs(app, runtime_id: str) -> dict[str, list[str]]:
    """5 个同用例成功 Job（构成历史基线）+ 1 个失败 Job（含敏感 prompt）。

    导出时用 ``limit=2`` 只取最近两个作为「本次报告」，剩下 3 个成为历史基线样本。
    """
    history: list[str] = []
    from shared.protocols.test_cases import case_tool_specs, get_case

    case_tools = case_tool_specs(get_case("single_mcp_read"))
    for index in range(5):
        run_id = make_run(
            app, runtime_id, case_id="single_mcp_read", prompt=SECRET_PROMPT,
            tool_policy="read_only", tools=case_tools,
        )
        finish_run(app, run_id, succeeded_payload(total_ms=100 + index * 20))
        history.append(run_id)
    failed_id = make_run(
        app, runtime_id, case_id="bad_json", prompt=SECRET_PROMPT, mode="fast_tool"
    )
    failure_payload = succeeded_payload(model_calls=1, tool_rounds=0, total_ms=45)
    failure_payload.update(
        {
            "status": "failed",
            "passed": False,
            "state": "failed",
            "stop_reason": "provider_error",
            "errors": ["invalid_response: 流式响应不是合法 JSON: {not-json}"],
            "summary": "",
            "tools_used": [],
        }
    )
    finish_run(app, failed_id, failure_payload)
    return {"history": history, "failed": [failed_id]}


def test_export_json_report_has_env_params_duration_errors_baseline(
    seeded, client, admin_headers, monkeypatch
) -> None:
    monkeypatch.setenv("FA_BUILD_REVISION", "commit-test0045")
    runtime_id = make_runtime(seeded, "rt-report")
    _seed_report_runs(seeded, runtime_id)

    response = client.get(
        f"/api/v1/runtimes/{runtime_id}/tests/export",
        params={"case_id": "single_mcp_read", "limit": 2},
        headers=admin_headers,
    )
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("application/json")
    assert "attachment" in response.headers["content-disposition"]
    assert response.headers["x-redaction-scan"] == "passed"

    report = json.loads(response.content.decode("utf-8"))
    # ① 环境版本（build/commit 都必须有，且来自部署注入值）
    env = report["environment"]
    assert env["console"]["version"]
    assert env["console"]["build_revision"] == "commit-test0045"
    assert env["console"]["commit"] == "commit-test0045"
    assert env["runtime"]["id"] == runtime_id
    assert env["runtime"]["version"] == "0.1.0"
    assert env["runtime"]["effective_config_sha256"] == "sha256:baseline"

    # ② 参数（用例 + 工具名；不含 prompt 正文）
    assert len(report["runs"]) == 2
    case_params = report["parameters"]
    assert all(item["case_id"] == "single_mcp_read" for item in case_params)
    assert [tool["name"] for tool in case_params[0]["tools"]] == ["search_docs"]
    assert case_params[0]["tool_policy"] == "read_only"

    # ③ 耗时
    assert all(item["duration_ms"] for item in report["runs"])
    assert report["summary"]["total"] == 2
    assert report["summary"]["succeeded"] == 2

    # ④ 基线对照：3 个历史成功样本 → 中位数 120ms，且给出偏差
    baseline = report["baseline"]
    assert baseline["available"] is True, baseline
    assert baseline["source"] == "history_median"
    assert baseline["samples"] == 3
    assert baseline["metrics"]["total_ms"] == pytest.approx(120.0)
    assert any(
        item["delta_pct"].get("total_ms") is not None for item in baseline["comparison"]
    )

    # ⑤ 脱敏：原始 prompt / 凭据一律不得出现
    text = response.content.decode("utf-8")
    assert SECRET_PROMPT not in text
    for fragment in SECRET_FRAGMENTS:
        assert fragment not in text, f"凭据泄漏: {fragment}"
    assert report["redaction"]["policy_version"]


def test_export_report_includes_run_errors(seeded, client, admin_headers) -> None:
    runtime_id = make_runtime(seeded, "rt-report-errors")
    seeded_runs = _seed_report_runs(seeded, runtime_id)
    failed_id = seeded_runs["failed"][0]

    response = client.get(f"/api/v1/tests/{failed_id}/export", headers=admin_headers)
    assert response.status_code == 200, response.text
    report = json.loads(response.content.decode("utf-8"))
    run = report["runs"][0]
    assert run["status"] == "failed"
    assert run["stop_reason"] == "provider_error"
    assert "JSON" in run["errors"][0]
    assert run["duration_ms"] == 45


def test_export_mixed_scope_groups_baseline(seeded, client, admin_headers) -> None:
    """混合范围（多用例）→ 基线按 (等级, 用例) 分组给出，不拿苹果比橘子。"""
    runtime_id = make_runtime(seeded, "rt-report-mixed")
    _seed_report_runs(seeded, runtime_id)
    response = client.get(f"/api/v1/runtimes/{runtime_id}/tests/export", headers=admin_headers)
    assert response.status_code == 200, response.text
    baseline = json.loads(response.content.decode("utf-8"))["baseline"]
    assert baseline["source"] == "grouped"
    assert any(key.startswith("agent_e2e:single_mcp_read") for key in baseline["groups"])


def test_export_markdown_report_is_readable_and_clean(seeded, client, admin_headers, monkeypatch):
    monkeypatch.setenv("FA_BUILD_REVISION", "commit-md-001")
    runtime_id = make_runtime(seeded, "rt-report-md")
    _seed_report_runs(seeded, runtime_id)

    response = client.get(
        f"/api/v1/runtimes/{runtime_id}/tests/export",
        params={"format": "markdown"},
        headers=admin_headers,
    )
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/markdown")
    text = response.content.decode("utf-8")
    assert text.startswith("# FlashAgent 测试报告（脱敏）")
    assert "## 环境版本" in text and "commit-md-001" in text
    assert "## 参数" in text and "single_mcp_read" in text
    assert "## Job 明细（耗时 / 计数 / 错误）" in text
    assert "## 基线对照" in text
    assert "## 脱敏声明" in text
    assert "invalid_response" in text, "错误必须出现在报告里"
    for fragment in SECRET_FRAGMENTS:
        assert fragment not in text


def test_export_single_run_scope(seeded, client, admin_headers) -> None:
    runtime_id = make_runtime(seeded, "rt-report-single")
    run_id = make_run(seeded, runtime_id, case_id="no_tool_qa")
    finish_run(seeded, run_id, succeeded_payload(model_calls=1, tool_rounds=0, total_ms=30))

    response = client.get(f"/api/v1/tests/{run_id}/export", headers=admin_headers)
    assert response.status_code == 200, response.text
    report = json.loads(response.content.decode("utf-8"))
    assert report["scope"] == "run"
    assert [item["id"] for item in report["runs"]] == [run_id]
    # 单条样本 → 基线如实标记样本不足（不编造基线）
    assert report["baseline"]["available"] is False
    assert report["baseline"]["reason"] == "insufficient_samples"


def test_export_empty_report_404(seeded, client, admin_headers) -> None:
    runtime_id = make_runtime(seeded, "rt-report-empty")
    response = client.get(f"/api/v1/runtimes/{runtime_id}/tests/export", headers=admin_headers)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "TEST_REPORT_EMPTY"


def test_export_blocks_when_redaction_scan_hits(seeded, client, admin_headers, monkeypatch) -> None:
    """导出前扫描断言：序列化结果里出现密钥样式 → 拒绝导出 + 失败审计。"""
    runtime_id = make_runtime(seeded, "rt-report-leak")
    run_id = make_run(seeded, runtime_id, case_id="no_tool_qa")
    finish_run(seeded, run_id, succeeded_payload())

    def leaking_serialize(report, *, format):  # noqa: A002 - 保持调用签名
        body = json.dumps({"leak": "sk-live-abcdefgh12345678"})
        return body.encode("utf-8"), "application/json", "leak.json"

    monkeypatch.setattr(
        "console.services.test_report_service.serialize_report", leaking_serialize
    )
    response = client.get(f"/api/v1/runtimes/{runtime_id}/tests/export", headers=admin_headers)
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "REPORT_REDACTION_FAILED"

    with seeded.state.session_factory() as db:
        events = (
            db.query(AuditEvent)
            .filter(AuditEvent.action == "test.report.export", AuditEvent.outcome == "failure")
            .all()
        )
    assert events, "脱敏自检失败必须留审计"
    assert events[-1].target_id == runtime_id


def test_report_redacts_secret_shaped_values_in_errors() -> None:
    """值级脱敏：错误文本里的 Bearer/sk-/key=value 一律替换（就地验证扫描器本身）。"""
    from console.services import test_report_service as srv

    stats = srv.RedactionStats()
    text = srv.redact_text(
        "upstream 401 Authorization: Bearer abcdefgh12345678 key=sk-live-deadbeef0011",
        stats,
    )
    assert "abcdefgh12345678" not in text
    assert "sk-live-deadbeef0011" not in text
    assert text.count(srv.REDACTED) >= 1
    assert stats.values >= 1
    assert srv.scan_text(text) == []
    assert srv.scan_text("token=abcDEF123456") , "扫描器必须能命中未脱敏的凭据样式"


def test_assert_export_clean_rejects_prompt_echo() -> None:
    from console.api.errors import ApiError
    from console.services import test_report_service as srv

    clean = json.dumps({"summary": {"total": 1}}, ensure_ascii=False)
    assert srv.assert_export_clean(clean, [SECRET_PROMPT])["passed"] is True

    echoed = json.dumps({"note": SECRET_PROMPT}, ensure_ascii=False)
    with pytest.raises(ApiError) as excinfo:
        srv.assert_export_clean(echoed, [SECRET_PROMPT])
    assert excinfo.value.code == "REPORT_REDACTION_FAILED"
    assert excinfo.value.status_code == 500


@pytest.mark.asyncio
async def test_case_result_flows_from_runtime_to_export(tmp_path, seeded, client, admin_headers):
    """端到端：Runtime 真跑预置用例 → Console 落库 → 导出报告含断言明细。"""
    runtime_id = make_runtime(seeded, "rt-case-e2e")
    run_id = make_run(seeded, runtime_id, case_id="parallel_read_mcp")
    payload = await run_case(tmp_path, "parallel_read_mcp")
    finish_run(seeded, run_id, payload)

    detail = client.get(f"/api/v1/tests/{run_id}", headers=admin_headers)
    assert detail.status_code == 200
    case = detail.json()["data"]["result"]["case"]
    assert case["id"] == "parallel_read_mcp"
    assert case["assertions_passed"] == case["assertions_total"] >= 1
    assert case["tool_source"] == "local_fixture"

    response = client.get(
        f"/api/v1/tests/{run_id}/export",
        params={"format": "markdown"},
        headers=admin_headers,
    )
    assert response.status_code == 200, response.text
    text = response.content.decode("utf-8")
    assert "## 预置用例断言" in text
    assert "parallel_read_mcp" in text
    assert "tool_rounds=ok" in text


# ---------------------------------------------------------------------------
# 复审 r1 修复回归：BLOCKER-1 / MAJOR-2 / MAJOR-3 / MAJOR-4 / 安全 MINOR-5/6/7
# ---------------------------------------------------------------------------
def policy_executor(
    tmp_path: Path,
    *,
    allowed: list[str] | None = None,
    denied: list[str] | None = None,
    drop_allowed_key: bool = False,
    mcp_url: str = "",
):
    """按给定 ``tools.allowed`` / ``denied`` 装配 Runtime 执行器（授权口径回归用）。

    ``drop_allowed_key=True`` 模拟「没有配置该键」的 ``None`` 语义（不做工具级限制）；
    否则写入显式列表（空列表 = 显式空白名单）。
    """
    from runtime.config_store import RuntimeStateStore
    from runtime.test_executor import RuntimeTestExecutor
    from shared.protocols.config_schema import default_runtime_config

    store = RuntimeStateStore(tmp_path / "rt-policy")
    body = default_runtime_config()
    body["runner"].update({"mode": "fast_tool", "max_model_calls": 2, "max_tool_rounds": 1})
    body["tools"]["denied"] = list(denied or [])
    if drop_allowed_key:
        body["tools"].pop("allowed", None)
    else:
        body["tools"]["allowed"] = list(allowed or [])
    store.apply_config(
        version_id="v-policy", version_no=1, sha256="sha-policy", body=body,
        change_class="hot_reload",
    )
    return RuntimeTestExecutor(store, mcp_url=mcp_url), store


def test_snapshot_covers_every_case_semantic_field() -> None:
    """BLOCKER-1 固化：用例定义里的每个键都必须进快照（漏一个 = 真实路径判红）。"""
    from shared.protocols.test_cases import (
        CASE_SNAPSHOT_FIELDS,
        PRESET_CASES,
        case_snapshot,
        get_case,
    )

    snapshot_fields = set(CASE_SNAPSHOT_FIELDS)
    for case in PRESET_CASES:
        missing = set(case) - snapshot_fields
        assert not missing, f"用例 {case['id']} 的字段没有进快照白名单: {sorted(missing)}"
        snapshot = case_snapshot(case)
        assert snapshot["id"] == case["id"]
        assert snapshot["scenario"] == case["scenario"]
        assert snapshot["expectations"] == case["expectations"]
        # 深拷贝：改快照不能污染用例事实源
        snapshot["tools"].append("tampered")
        assert "tampered" not in get_case(case["id"])["tools"]
    # Runtime 用例执行器真正消费的语义字段必须在快照里
    consumed = {
        "id", "name", "level", "mode", "scenario", "prompt", "tool_policy",
        "timeout_seconds", "tools", "expectations", "context", "runner_overrides",
        "tool_backend",
    }
    assert consumed <= snapshot_fields


@pytest.mark.asyncio
async def test_all_seven_cases_pass_on_control_plane_dispatch_path(
    tmp_path, seeded, client, admin_headers
) -> None:
    """BLOCKER-1：7 个用例走**真实下发路径**（_collect_tests 逐字段形状 + 快照）全过。

    这条用例是缺陷的原始复现路径：Console 建 Job（固化快照）→ 控制面组装下发 payload →
    Runtime 按 payload 执行。之前快照丢 ``context`` / ``runner_overrides``，导致
    ``short_context`` / ``disconnect_recovery`` 必然判红。
    """
    from console.control.plane import ControlPlane
    from shared.protocols.test_cases import PRESET_CASES

    class _OnlineHub:
        def is_online(self, kind: str, device_id: str) -> bool:
            return True

    runtime_id = make_runtime(seeded, "rt-case-dispatch-all")
    run_ids: dict[str, str] = {}
    for case in PRESET_CASES:
        response = post_case(client, admin_headers, runtime_id, case["id"])
        assert response.status_code == 202, response.text
        run_ids[case["id"]] = response.json()["data"]["id"]

    plane = ControlPlane(seeded.state.session_factory, seeded.state.settings, hub=_OnlineHub())
    with seeded.state.session_factory() as db:
        specs = plane._collect_tests(db)
        db.commit()
    payloads = {spec.test_run_id: dict(spec.payload) for spec in specs}

    executor, _store = runtime_executor(tmp_path)
    failures: dict[str, object] = {}
    for case_id, run_id in run_ids.items():
        payload = payloads[run_id]
        assert payload["case_id"] == case_id
        assert payload["case"]["id"] == case_id
        result = await executor.run(payload)
        detail = result["case"]
        if result["passed"] is not True:
            failures[case_id] = (result["errors"], detail["expectations"])
        assert detail["assertions_passed"] == detail["assertions_total"] >= 1
    assert not failures, failures


@pytest.mark.asyncio
@pytest.mark.parametrize("case_id", ["single_mcp_read", "parallel_read_mcp", "tool_timeout"])
async def test_fixture_cases_ignore_configured_mcp_endpoint(
    tmp_path, monkeypatch, case_id
) -> None:
    """MAJOR-2：部署配了 MCP 端点后用例仍走本地夹具（确定性），且根本不建 MCP 客户端。"""
    import runtime.case_runner as case_runner

    def _explode(*args, **kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("夹具用例不应构造 MCP 客户端（会被真实 MCP 取代）")

    monkeypatch.setattr(case_runner, "McpHttpClient", _explode)
    executor, _store = policy_executor(tmp_path, mcp_url="http://mcp-stub.invalid/mcp")
    from shared.protocols.test_cases import get_case

    case = get_case(case_id)
    payload = await executor.run(
        {
            "level": case["level"],
            "case_id": case_id,
            "timeout_seconds": case["timeout_seconds"],
            "prompt": case["prompt"],
        }
    )
    detail = payload["case"]
    assert payload["passed"] is True, (payload["errors"], detail["expectations"])
    assert detail["tool_source"] == "local_fixture"
    assert detail["tool_backend"] == "fixture"
    assert detail["blocked_tools"] == []


@pytest.mark.asyncio
async def test_case_tools_outside_allowlist_are_not_dispatched(tmp_path) -> None:
    """MAJOR-3：``tools.allowed`` 白名单外的用例工具不下发、不执行，且原因可解释。"""
    from shared.protocols.test_cases import get_case

    executor, _store = policy_executor(tmp_path, allowed=["some_other_tool"])
    case = get_case("single_mcp_read")
    payload = await executor.run(
        {
            "level": case["level"],
            "case_id": "single_mcp_read",
            "timeout_seconds": case["timeout_seconds"],
            "prompt": case["prompt"],
            "tools": [],  # 即使请求体里塞了工具，也不能绕过白名单（只认用例声明）
        }
    )
    detail = payload["case"]
    assert payload["passed"] is False
    assert payload["tools_used"] == [], "白名单外工具不得执行"
    assert detail["blocked_tools"] == [{"name": "search_docs", "reason": "not_authorized"}]
    assert any("未获授权" in error for error in payload["errors"])


@pytest.mark.asyncio
async def test_mcp_case_with_empty_allowlist_sends_no_external_call(
    tmp_path, monkeypatch
) -> None:
    """空白名单（``allowed: []`` = 全禁）下真实 MCP 用例一个外部调用都不发。"""
    import runtime.case_runner as case_runner
    from shared.protocols.test_cases import get_case

    def _explode(*args, **kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("白名单为空时不得构造 MCP 客户端")

    monkeypatch.setattr(case_runner, "McpHttpClient", _explode)
    executor, _store = policy_executor(tmp_path, allowed=[], mcp_url="http://mcp-stub.invalid/mcp")
    case = dict(get_case("single_mcp_read"))
    case["tool_backend"] = "mcp"  # 显式声明走真实 MCP 的用例
    payload = await executor.run(
        {
            "level": case["level"],
            "case": case,
            "case_id": case["id"],
            "timeout_seconds": case["timeout_seconds"],
            "prompt": case["prompt"],
        }
    )
    detail = payload["case"]
    assert payload["passed"] is False
    assert detail["blocked_tools"] == [{"name": "search_docs", "reason": "not_authorized"}]
    assert detail["tool_source"] == "mcp"


@pytest.mark.asyncio
async def test_mcp_case_sends_narrow_allowed_tools_header(monkeypatch) -> None:
    """MAJOR-3：走真实 MCP 时第二层允许列表头只含本用例获准的工具（最窄集合）。"""
    import runtime.case_runner as case_runner
    from runtime.types import ToolResult
    from shared.protocols.test_cases import get_case

    captured: dict[str, object] = {}

    class _FakeMcpClient:
        def __init__(self, base_url: str, *, timeout_seconds: float = 10.0,
                     allowed_tools: set[str] | None = None) -> None:
            captured["base_url"] = base_url
            captured["allowed_tools"] = None if allowed_tools is None else set(allowed_tools)

        async def aclose(self) -> None:
            return None

        async def call_tool(self, call) -> ToolResult:  # noqa: ANN001
            return ToolResult(call_id=call.id, name=call.name, content={"ok": True}, is_error=False)

    monkeypatch.setattr(case_runner, "McpHttpClient", _FakeMcpClient)
    case = dict(get_case("parallel_read_mcp"))
    case["tool_backend"] = "mcp"
    payload = await case_runner.run_preset_case(
        case, request={}, store=None, mcp_url="http://mcp-stub.invalid/mcp"
    )
    assert payload["passed"] is True, (payload["errors"], payload["case"]["expectations"])
    assert payload["case"]["tool_source"] == "mcp"
    assert captured["allowed_tools"] == {"search_docs", "get_weather"}
    # MCP 侧第二层允许列表头（复审探针方式：直接看真实客户端会发出的头）
    from runtime.mcp_client import McpHttpClient

    header_client = McpHttpClient(
        "http://mcp-stub.invalid/mcp", allowed_tools={"search_docs", "get_weather"}
    )
    assert header_client._headers()["X-MCP-Allowed-Tools"] == "get_weather,search_docs"


@pytest.mark.asyncio
async def test_mcp_case_without_endpoint_fails_structurally(tmp_path) -> None:
    """声明走真实 MCP 但没配置端点 → 结构化失败，不静默降级成夹具（tool_source 不能骗人）。"""
    from shared.protocols.test_cases import get_case

    executor, _store = policy_executor(tmp_path)  # 无 mcp_url
    case = dict(get_case("single_mcp_read"))
    case["tool_backend"] = "mcp"
    payload = await executor.run(
        {
            "level": case["level"],
            "case": case,
            "case_id": case["id"],
            "timeout_seconds": case["timeout_seconds"],
            "prompt": case["prompt"],
        }
    )
    assert payload["passed"] is False
    assert any("MCP 端点" in error for error in payload["errors"])


def test_export_case_filter_paginates_past_window(seeded, client, admin_headers) -> None:
    """MAJOR-4：按用例过滤不得被窗口截断 —— 有数据就必须返回（不再 404）。"""
    runtime_id = make_runtime(seeded, "rt-report-window")
    case_run = make_run(seeded, runtime_id, case_id="no_tool_qa")
    finish_run(seeded, case_run, succeeded_payload(model_calls=1, tool_rounds=0, total_ms=30))
    # 用例 Job 之后再来 60 条普通 Job：旧实现在 limit=1 时只看最近 5 条 → 假 404
    for _ in range(60):
        other = make_run(seeded, runtime_id)
        finish_run(seeded, other, succeeded_payload())

    response = client.get(
        f"/api/v1/runtimes/{runtime_id}/tests/export",
        params={"case_id": "no_tool_qa", "limit": 1},
        headers=admin_headers,
    )
    assert response.status_code == 200, response.text
    report = json.loads(response.content.decode("utf-8"))
    assert [item["id"] for item in report["runs"]] == [case_run]
    assert int(response.headers["x-export-scanned"]) > 50, "扫描窗口必须如实回报"


def test_export_redacts_out_of_policy_token_formats(seeded, client, admin_headers) -> None:
    """MINOR-5：PAT / AWS AKID / 裸 32 位 hex 密钥也必须脱敏，且导出扫描 0 命中。"""
    from console.services import test_report_service as srv

    runtime_id = make_runtime(seeded, "rt-report-tokens")
    run_id = make_run(seeded, runtime_id, case_id="no_tool_qa")
    github_pat = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2"
    aws_akid = "AKIA" + "Q7X8Y9Z0A1B2C3D4"
    hex_key = "9f86d081884c7d659a2feaa0c55ad015"
    payload = succeeded_payload(model_calls=1, tool_rounds=0, total_ms=30)
    payload.update(
        {
            "status": "failed",
            "passed": False,
            "state": "failed",
            "stop_reason": "provider_error",
            "errors": [f"上游 401: pat={github_pat} akid={aws_akid} key={hex_key}"],
        }
    )
    finish_run(seeded, run_id, payload)

    response = client.get(f"/api/v1/runtimes/{runtime_id}/tests/export", headers=admin_headers)
    assert response.status_code == 200, response.text
    text = response.content.decode("utf-8")
    for fragment in (github_pat, aws_akid, hex_key):
        assert fragment not in text, f"策略外凭据泄漏: {fragment}"
    assert srv.scan_text(text) == [], "导出物必须 0 命中"
    patterns = json.loads(text)["redaction"]["patterns"]
    assert patterns.get("github_token"), patterns
    assert patterns.get("aws_access_key_id"), patterns
    assert patterns.get("hex_secret_32"), patterns


def test_export_survives_credential_shaped_key_name(seeded, client, admin_headers) -> None:
    """MINOR-6：键名命中凭据样式 → 值级脱敏该键，**不**整份 500。"""
    from console.services import test_report_service as srv

    runtime_id = make_runtime(seeded, "rt-report-keyname")
    run_id = make_run(seeded, runtime_id, case_id="no_tool_qa")
    weird_key = "sk-" + "AbCdEfGh12345678"
    with seeded.state.session_factory() as db:
        run = db.get(TestRun, run_id)
        request = json.loads(run.request_json or "{}")
        request["runner_policy"] = {weird_key: "pinned-value", "max_model_calls": 2}
        run.request_json = json.dumps(request, ensure_ascii=False)
        db.commit()

    response = client.get(f"/api/v1/runtimes/{runtime_id}/tests/export", headers=admin_headers)
    assert response.status_code == 200, response.text
    text = response.content.decode("utf-8")
    assert weird_key not in text
    assert "pinned-value" not in text
    report = json.loads(text)
    policy = report["parameters"][0]["runner_policy"]
    assert srv.REDACTED_KEY in policy, policy
    assert policy["max_model_calls"] == 2, "只藏可疑键，其余参数照常导出"
    assert srv.scan_text(text) == []


def test_export_get_does_not_write_request_session(seeded, client, admin_headers, caplog) -> None:
    """MINOR-7 / C-02：GET 导出不得在请求会话里写库（审计走独立写事务）。"""
    runtime_id = make_runtime(seeded, "rt-report-readonly")
    run_id = make_run(seeded, runtime_id, case_id="no_tool_qa")
    finish_run(seeded, run_id, succeeded_payload(model_calls=1, tool_rounds=0, total_ms=30))

    with caplog.at_level(logging.WARNING, logger="flashagent.console.api.deps"):
        response = client.get(f"/api/v1/runtimes/{runtime_id}/tests/export", headers=admin_headers)
    assert response.status_code == 200, response.text
    writes = [
        record.getMessage()
        for record in caplog.records
        if "read request performed write" in record.getMessage()
    ]
    assert not writes, writes

    # 审计仍然落库（独立会话提交），不是「不写就不留痕」
    with seeded.state.session_factory() as db:
        events = (
            db.query(AuditEvent)
            .filter(AuditEvent.action == "test.report.export", AuditEvent.target_id == runtime_id)
            .all()
        )
    assert [event.outcome for event in events] == ["success"]
