"""t_a7e0a397：本地执行工具 ``local_exec`` + 技能制品落盘的**效果级**证据。

覆盖（每一条都以真实副作用/真实执行输出为断言口径，不看「接口 200」）：

| 需求 | 用例 |
|---|---|
| SEC-008 上传约束（扩展名/大小/内容/穿越） | ``test_skill_script_upload_*`` |
| 发布期内联技能文件（path+version+sha256+body） | ``test_publish_inlines_skill_scripts`` |
| 配置收敛 → 工作区落盘 + sha 核验 + system_prompt 路径提示 | ``test_apply_config_materializes_skill_scripts`` |
| 版本切换清理旧文件 | ``test_version_switch_removes_stale_skill_files`` |
| 技能可用性闭环：SKILL 说「跑脚本」→ local_exec → 审批 → 真实执行 → 结果回对话 | ``test_skill_script_runs_only_after_approval`` |
| 拒绝 → 不执行 | ``test_reject_does_not_execute_local_command`` |
| 穿越路径被拒 | ``test_workdir_traversal_is_rejected`` |
| 超时强杀 | ``test_timeout_kills_process_group`` |
| 管理员禁用开关生效 | ``test_disabled_switch_hides_and_blocks_local_exec`` |
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

from mocks import mock_llm
from mocks.mock_wecom import app as mock_wecom_app
from mocks.mock_wecom import reset_state as reset_wecom_state
from runtime.config_store import RuntimeStateStore
from runtime.local_tools import LocalTool, LocalToolExecutor
from runtime.service import create_app as create_runtime_app
from runtime.types import ToolCall
from shared.protocols.skill_artifacts import sha256_text
from tests.test_audit_tool_chain_approval import (
    APPROVAL_ID_RE,
    TOOL_ANSWER,
    InProcessServer,
    MockWeComServer,
    joined,
    wait_for,
)

SKILL_MD = (
    "# SKILL report\n\n"
    "生成周报时运行 `python3 scripts/run.py`，把输出直接回复用户。\n"
)
#: 技能脚本：打印固定标记 + 在工作目录里落一个文件（真实副作用，便于断言）。
SCRIPT_V1 = (
    "import pathlib\n"
    "print('REPORT_READY:' + pathlib.Path.cwd().name)\n"
    "pathlib.Path('output.txt').write_text('done', encoding='utf-8')\n"
)
SCRIPT_V2 = (
    "import pathlib\n"
    "print('REPORT_V2')\n"
    "pathlib.Path('output.txt').write_text('v2', encoding='utf-8')\n"
)


# ---------------------------------------------------------------------------
# 真实 HTTP / WS 服务（进程内 uvicorn）
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def services():
    llm = InProcessServer(mock_llm.app).start()
    wecom = MockWeComServer(mock_wecom_app).start()
    try:
        yield {"llm": llm, "wecom": wecom}
    finally:
        wecom.stop()
        llm.stop()


@pytest.fixture()
def reset_state(services, monkeypatch: pytest.MonkeyPatch):
    mock_llm.app.state.requests = []
    mock_llm.app.state.scenario_override = None
    mock_llm.app.state.tool_override = None
    mock_llm.app.state.tool_arguments = None
    reset_wecom_state()
    # 技能执行不依赖 MCP：显式清掉端点，验证「无 MCP 也能跑技能脚本」。
    monkeypatch.delenv("FA_MCP_URL", raising=False)
    monkeypatch.delenv("FA_MOCK_MCP_URL", raising=False)
    monkeypatch.setenv("FA_ALLOW_WRITE_TOOLS", "0")
    monkeypatch.setenv("FA_LAST_GOOD_PROBE", "0")
    # 工作区根固定为 pytest tmp（不写真实 /workspace）
    monkeypatch.delenv("FA_RUNTIME_WORKSPACE", raising=False)
    return services


def llm_requests() -> list[dict[str, Any]]:
    return list(mock_llm.app.state.requests)


def tool_messages() -> list[str]:
    if not llm_requests():
        return []
    return [
        str(message.get("content") or "")
        for message in llm_requests()[-1]["body"]["messages"]
        if message.get("role") == "tool"
    ]


def set_llm_tool(name: str, arguments: dict[str, Any] | None = None) -> None:
    mock_llm.app.state.scenario_override = "tool"
    mock_llm.app.state.tool_override = name
    mock_llm.app.state.tool_arguments = arguments


def profile_body(*, script: str = SCRIPT_V1, extra_files: list[dict] | None = None,
                 skill_md: str = SKILL_MD) -> dict[str, Any]:
    """构造一份已内联的 ``body.profile``（结构与发布期内联结果一致）。"""
    files = [
        {
            "path": "skills/report/scripts/run.py",
            "version": 1,
            "sha256": sha256_text(script),
            "body": script,
        },
        *(extra_files or []),
    ]
    return {
        "profile_id": "p-skill",
        "profile_slug": "p-skill",
        "profile_name": "报告助手",
        "documents": [
            {
                "kind": "SKILL",
                "path": "skills/report/SKILL.md",
                "version": 1,
                "sha256": sha256_text(skill_md),
                "body": skill_md,
            }
        ],
        "manifest": [
            {
                "kind": "SKILL",
                "path": "skills/report/SKILL.md",
                "version": 1,
                "sha256": sha256_text(skill_md),
            }
        ],
        "skill_files": files,
    }


def runtime_config(*, wecom_ws: str, llm_url: str, local_exec: bool = True) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "runner": {
            "engine": "flash",
            "mode": "fast_tool",
            "max_model_calls": 2,
            "max_tool_rounds": 1,
            "max_recovery_calls": 0,
            "max_visible_tools": 8,
        },
        "provider": {"base_url": f"{llm_url}/v1", "model": "mock-small"},
        "tools": {"allowed": ["local_exec"], "denied": [], "local_exec": local_exec},
        "profile": profile_body(),
        "channels": [
            {
                "name": "wecom-main",
                "channel_type": "wecom",
                "enabled": True,
                "settings": {
                    "bot_id": "bot-1",
                    "allowed_users": ["zhangsan"],
                    "require_mention": False,
                    "max_segment_chars": 800,
                    "write_approval_required": True,
                    "heartbeat_seconds": 1.0,
                    "reconnect_max_seconds": 1.0,
                    "long_connection_url": wecom_ws,
                    "secret_env": "",
                },
            }
        ],
    }


@pytest.fixture()
def runtime_env(reset_state, tmp_path):
    store = RuntimeStateStore(tmp_path / "rt")

    def build(*, local_exec: bool = True, profile: dict[str, Any] | None = None,
              version_id: str = "v-skill", version_no: int = 1):
        body = runtime_config(
            wecom_ws=reset_state["wecom"].ws_url,
            llm_url=reset_state["llm"].url,
            local_exec=local_exec,
        )
        if profile is not None:
            body["profile"] = profile
        store.apply_config(
            version_id=version_id, version_no=version_no, sha256=uuid.uuid4().hex,
            body=body, change_class="hot_reload",
        )
        return create_runtime_app(store=store, state_dir=str(tmp_path / "rt"))

    return {
        "store": store,
        "build": build,
        "server": reset_state["wecom"],
        "workspace": tmp_path / "workspace",
    }


async def run_runtime(app, body):  # noqa: ANN001
    async with app.router.lifespan_context(app):
        manager = app.state.channel_manager
        await wait_for(
            lambda: manager.state("wecom-main").get("connected") is True, label="通道长连接"
        )
        return await body(manager)


async def send_inbound(server: MockWeComServer, text: str, *, msg_id: str):
    server.push(text=text, user_id="zhangsan", msg_id=msg_id)
    return await wait_for(lambda: server.replies_for(msg_id), label=f"回包 {msg_id}")


# ---------------------------------------------------------------------------
# 1. SEC-008：技能脚本上传约束（Console 真机 HTTP）
# ---------------------------------------------------------------------------
def _create_profile(client, headers) -> str:
    response = client.post(
        "/api/v1/profiles",
        json={"name": "技能助手", "slug": f"skill-{uuid.uuid4().hex[:8]}"},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]["id"]


def test_skill_script_upload_accepts_whitelisted_script(client, admin_headers) -> None:
    profile_id = _create_profile(client, admin_headers)
    response = client.post(
        f"/api/v1/profiles/{profile_id}/artifacts",
        json={"kind": "SKILL", "path": "skills/report/scripts/run.py", "body": SCRIPT_V1},
        headers=admin_headers,
    )
    assert response.status_code == 201, response.text
    data = response.json()["data"]
    assert data["path"] == "skills/report/scripts/run.py"
    assert data["sha256"] == sha256_text(SCRIPT_V1)


@pytest.mark.parametrize(
    "path, expected_code",
    [
        ("skills/report/scripts/run.txt", "ARTIFACT_EXTENSION"),   # 非白名单扩展名
        ("skills/report/scripts/run.exe", "ARTIFACT_EXTENSION"),   # 只收文本脚本
        ("skills/report/../../etc/run.py", "ARTIFACT_PATH_TRAVERSAL"),
        ("/tmp/run.py", "ARTIFACT_PATH_ABSOLUTE"),
        ("skills//run.py", "ARTIFACT_PATH_TRAVERSAL"),
    ],
)
def test_skill_script_upload_rejects_bad_paths(client, admin_headers, path, expected_code) -> None:
    profile_id = _create_profile(client, admin_headers)
    response = client.post(
        f"/api/v1/profiles/{profile_id}/artifacts",
        json={"kind": "SKILL", "path": path, "body": "print(1)"},
        headers=admin_headers,
    )
    assert response.status_code in {400, 422}, response.text
    code = response.json()["error"]["code"]
    assert code.startswith(expected_code) or code.startswith("ARTIFACT_PATH"), (
        path, code,
    )


def test_skill_script_upload_rejects_nul_and_oversize(client, admin_headers) -> None:
    profile_id = _create_profile(client, admin_headers)
    base = f"/api/v1/profiles/{profile_id}/artifacts"
    nul = client.post(
        base,
        json={"kind": "SKILL", "path": "skills/report/scripts/nul.py", "body": "print('a')\x00"},
        headers=admin_headers,
    )
    assert nul.status_code == 400, nul.text
    assert nul.json()["error"]["code"] == "ARTIFACT_CONTENT_INVALID"

    huge = "print('x')\n" * 40000
    too_big = client.post(
        base,
        json={"kind": "SKILL", "path": "skills/report/scripts/huge.py", "body": huge},
        headers=admin_headers,
    )
    assert too_big.status_code in {413, 400}, too_big.text


# ---------------------------------------------------------------------------
# 2. 发布期内联技能文件（Console 发布 → body.profile.skill_files）
# ---------------------------------------------------------------------------
def _publish_config(app, *, body: dict[str, Any]) -> str:
    from console.services import config_service

    with app.state.session_factory() as db:
        template = config_service.create_template(
            db, name=f"tpl-{uuid.uuid4().hex[:8]}", scope_type="global", scope_id="",
            body=body, created_by=None,
        )
        version = config_service.create_version(
            db, template_id=template.id, body=body, change_summary="技能落盘",
            created_by=None,
        )
        outcome = config_service.validate_version(db, version.id)
        assert outcome.valid, outcome.errors
        config_service.publish_version(db, version_id=version.id, publisher_id="tester")
        db.commit()
        return version.id


def _config_body(profile_id: str) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "runner": {"engine": "flash", "mode": "fast_tool", "max_model_calls": 2,
                   "max_tool_rounds": 1},
        "provider": {"base_url": "http://mock-llm:8090/v1", "model": "mock-small"},
        "profile": {"profile_id": profile_id},
        "tools": {"allowed": ["local_exec"]},
    }


def test_publish_inlines_skill_scripts(app) -> None:
    from console.db.models import ConfigVersion
    from console.services import resource_service

    with app.state.session_factory() as db:
        profile = resource_service.create_profile(
            db, name="技能助手", slug=f"skill-{uuid.uuid4().hex[:8]}", description="",
            created_by=None,
        )
        for kind, path, text in (
            ("SKILL", "skills/report/SKILL.md", SKILL_MD),
            ("SKILL", "skills/report/scripts/run.py", SCRIPT_V1),
        ):
            resource_service.create_artifact(
                db, profile=profile, kind=kind, path=path, body=text, created_by=None,
                status="published",
            )
        db.commit()
        profile_id = profile.id

    version_id = _publish_config(app, body=_config_body(profile_id))
    with app.state.session_factory() as db:
        stored = db.get(ConfigVersion, version_id)
        body = json.loads(stored.body_json)
        profile = body["profile"]
        # 文档段只含 SKILL.md；脚本走 skill_files（不进 system_prompt）
        assert [doc["path"] for doc in profile["documents"]] == ["skills/report/SKILL.md"]
        assert [item["path"] for item in profile["skill_files"]] == [
            "skills/report/scripts/run.py"
        ]
        entry = profile["skill_files"][0]
        assert entry["sha256"] == sha256_text(SCRIPT_V1)
        assert entry["body"] == SCRIPT_V1
        assert entry["version"] == 1


# ---------------------------------------------------------------------------
# 3. 配置收敛 → 工作区落盘（sha 核验）+ system_prompt 路径提示
# ---------------------------------------------------------------------------
def test_apply_config_materializes_skill_scripts(runtime_env) -> None:
    runtime_env["build"]()
    target = runtime_env["workspace"] / "skills/report/scripts/run.py"
    assert target.is_file(), "技能脚本必须真的落盘到工作区"
    assert target.read_text(encoding="utf-8") == SCRIPT_V1
    assert hashlib.sha256(target.read_bytes()).hexdigest() == sha256_text(SCRIPT_V1)

    manifest = json.loads(
        (runtime_env["workspace"] / "skills/.fa_manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["files"]["skills/report/scripts/run.py"] == sha256_text(SCRIPT_V1)
    sync = runtime_env["store"].last_skill_sync()
    assert sync and sync["ok"], sync

    prompt = runtime_env["store"].channel_system_prompt()
    # 技能段带「落盘目录」提示，模型才知道脚本真实位置与执行方式
    assert "skills/report" in prompt and "local_exec" in prompt
    assert str(runtime_env["workspace"] / "skills") in prompt


def test_version_switch_removes_stale_skill_files(runtime_env) -> None:
    store = runtime_env["store"]
    runtime_env["build"]()
    stale = runtime_env["workspace"] / "skills/report/scripts/old.py"
    stale.write_text("print('old')", encoding="utf-8")
    # 把 stale 纳入本模块写过的清单：先按「含 old.py」的版本落一次盘
    profile = profile_body(
        extra_files=[{
            "path": "skills/report/scripts/old.py",
            "version": 1,
            "sha256": sha256_text("print('old')\n"),
            "body": "print('old')\n",
        }]
    )
    runtime_env["build"](profile=profile, version_id="v-skill-2", version_no=2)
    assert stale.is_file()
    # 下一版删掉 old.py、脚本内容升级 → 旧文件必须被清理，新内容生效
    runtime_env["build"](profile=profile_body(script=SCRIPT_V2),
                         version_id="v-skill-3", version_no=3)
    assert not stale.exists(), "版本切换必须清理旧技能文件"
    target = runtime_env["workspace"] / "skills/report/scripts/run.py"
    assert target.read_text(encoding="utf-8") == SCRIPT_V2
    assert store.last_skill_sync()["removed"] == ["skills/report/scripts/old.py"]


# ---------------------------------------------------------------------------
# 4. 技能可用性闭环（企微 → mock-llm 请求 local_exec → 审批 → 真实执行）
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_skill_script_runs_only_after_approval(runtime_env) -> None:
    app = runtime_env["build"]()
    server = runtime_env["server"]
    output = runtime_env["workspace"] / "skills/report/output.txt"
    set_llm_tool("local_exec", {"command": "python3 scripts/run.py", "workdir": "skills/report",
                                "timeout": 10})

    async def body(manager):  # noqa: ANN001
        replies = await send_inbound(server, "用报告技能处理本周数据", msg_id="skill-1")
        reply = joined(replies)
        approval_id = APPROVAL_ID_RE.search(reply).group(1)
        assert "local_exec" in reply and "privileged" in reply
        assert not output.exists(), "审批前不得执行技能脚本（无任何副作用）"
        item = manager.approvals("wecom-main")["items"][0]
        assert item["risk_level"] == "privileged"
        assert item["pending_tool_calls"][0]["arguments"]["command"] == "python3 scripts/run.py"
        # 模型拿到的 Schema 里有 local_exec；system_prompt 带技能目录
        first = llm_requests()[0]["body"]
        assert "local_exec" in {tool["function"]["name"] for tool in first["tools"]}
        assert "skills/report" in first["messages"][0]["content"]

        result = await manager.approve(
            "wecom-main", approval_id=approval_id, approved=True, decided_by="admin",
        )
        assert result["result"]["status"] == "executed", result["result"]
        assert output.is_file(), "批准后必须真实执行技能脚本"
        assert output.read_text(encoding="utf-8") == "done"
        # 脚本真实输出回填模型 → 模型据此作答 → 结果回到对话
        assert any("REPORT_READY:report" in content for content in tool_messages()), tool_messages()
        assert TOOL_ANSWER in str(result["result"]["reply"])

    await run_runtime(app, body)


@pytest.mark.asyncio
async def test_reject_does_not_execute_local_command(runtime_env) -> None:
    app = runtime_env["build"]()
    server = runtime_env["server"]
    output = runtime_env["workspace"] / "skills/report/output.txt"
    set_llm_tool("local_exec", {"command": "python3 scripts/run.py", "workdir": "skills/report"})

    async def body(manager):  # noqa: ANN001
        replies = await send_inbound(server, "用报告技能处理本周数据", msg_id="skill-deny-1")
        approval_id = APPROVAL_ID_RE.search(joined(replies)).group(1)
        result = await manager.approve(
            "wecom-main", approval_id=approval_id, approved=False, decided_by="qa",
        )
        assert result["result"]["status"] == "rejected"
        assert not output.exists(), "拒绝路径不得执行任何命令"

    await run_runtime(app, body)


@pytest.mark.asyncio
async def test_workdir_traversal_is_rejected(runtime_env) -> None:
    app = runtime_env["build"]()
    server = runtime_env["server"]
    outside = runtime_env["workspace"].parent / "escaped.txt"
    set_llm_tool("local_exec", {"command": "echo pwned > ../escaped.txt", "workdir": "skills/../../"})

    async def body(manager):  # noqa: ANN001
        replies = await send_inbound(server, "用报告技能处理本周数据", msg_id="skill-esc-1")
        approval_id = APPROVAL_ID_RE.search(joined(replies)).group(1)
        result = await manager.approve(
            "wecom-main", approval_id=approval_id, approved=True, decided_by="admin",
        )
        assert result["result"]["status"] == "executed", result["result"]
        assert not outside.exists(), "穿越路径必须被拒绝，命令不得执行"
        assert any("WORKDIR" in content for content in tool_messages()), tool_messages()

    await run_runtime(app, body)


@pytest.mark.asyncio
async def test_timeout_kills_process_group(runtime_env) -> None:
    app = runtime_env["build"]()
    server = runtime_env["server"]
    output = runtime_env["workspace"] / "skills/report/late.txt"
    set_llm_tool(
        "local_exec",
        {"command": "sleep 5; echo late > late.txt", "workdir": "skills/report", "timeout": 1},
    )

    async def body(manager):  # noqa: ANN001
        replies = await send_inbound(server, "用报告技能处理本周数据", msg_id="skill-timeout-1")
        approval_id = APPROVAL_ID_RE.search(joined(replies)).group(1)
        started = time.monotonic()
        result = await manager.approve(
            "wecom-main", approval_id=approval_id, approved=True, decided_by="admin",
        )
        elapsed = time.monotonic() - started
        assert result["result"]["status"] == "executed", result["result"]
        assert elapsed < 4.5, f"超时后必须立即终止，实测耗时 {elapsed:.1f}s"
        # 进程组被 SIGKILL：超时后的写入不会发生
        await asyncio.sleep(1.0)
        assert not output.exists(), "超时后子进程仍写入了文件（未强杀）"
        assert any("LOCAL_EXEC_TIMEOUT" in content for content in tool_messages()), tool_messages()

    await run_runtime(app, body)


@pytest.mark.asyncio
async def test_disabled_switch_hides_and_blocks_local_exec(runtime_env) -> None:
    app = runtime_env["build"](local_exec=False)
    server = runtime_env["server"]
    mock_llm.app.state.scenario_override = None
    mock_llm.app.state.tool_override = None
    mock_llm.app.state.tool_arguments = None

    async def body(manager):  # noqa: ANN001
        replies = await send_inbound(server, "用报告技能处理本周数据", msg_id="skill-off-1")
        text = joined(replies)
        assert APPROVAL_ID_RE.search(text) is None, text
        assert manager.approvals("wecom-main")["items"] == []
        tools = {tool["function"]["name"] for tool in (llm_requests()[0]["body"].get("tools") or [])}
        assert "local_exec" not in tools, tools
        # 禁用时如实告诉模型「脚本无法执行」，不让它假装跑过脚本
        assert "已禁用本地执行工具" in llm_requests()[0]["body"]["messages"][0]["content"]

    await run_runtime(app, body)


# ---------------------------------------------------------------------------
# 5. 执行器单元级：参数校验 / 输出上限（不经过通道的确定性用例）
# ---------------------------------------------------------------------------
def _executor(tmp_path: Path, *, enabled: bool = True) -> LocalToolExecutor:
    from runtime.local_exec import make_local_exec_handler

    tool = LocalTool(
        name="local_exec",
        handler=make_local_exec_handler(
            config_provider=lambda: {"tools": {"local_exec": enabled}},
            workspace_root=tmp_path,
        ),
        read_only=False,
        risk_level="privileged",
    )
    return LocalToolExecutor([tool])


@pytest.mark.asyncio
async def test_executor_rejects_absolute_workdir_and_caps_output(tmp_path: Path) -> None:
    executor = _executor(tmp_path)
    absolute = await executor.execute(
        ToolCall(id="c1", name="local_exec", arguments={"command": "echo x", "workdir": "/etc"})
    )
    assert absolute.is_error and "LOCAL_EXEC_WORKDIR_INVALID" in absolute.content

    big = await executor.execute(
        ToolCall(id="c2", name="local_exec",
                 arguments={"command": "python3 -c \"print('A'*200000)\""})
    )
    assert not big.is_error, big.content
    payload = json.loads(big.content)
    assert payload["stdout_truncated"] is True
    assert len(payload["stdout"]) <= 64 * 1024


@pytest.mark.asyncio
async def test_executor_disabled_switch_blocks_run(tmp_path: Path) -> None:
    executor = _executor(tmp_path, enabled=False)
    result = await executor.execute(
        ToolCall(id="c1", name="local_exec", arguments={"command": "echo x"})
    )
    assert result.is_error and "LOCAL_EXEC_DISABLED" in result.content
    assert not (tmp_path / "x").exists()
