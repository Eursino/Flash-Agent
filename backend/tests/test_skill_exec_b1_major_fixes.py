"""技能执行批 B1 + 4 MAJOR 的**效果级**修复证据（t_d8d30b89）。

审查报告：``docs/code_review_report_skill_exec_r1.md``（approved=false，1 BLOCKER / 4 MAJOR）。
每条用例都以**真实副作用 / 真实执行输出 / 真实审批状态 / 真实返回结构**为断言口径，
不看「接口 200」：

| 项 | 用例 | 断言口径 |
|---|---|---|
| BLOCKER-1 审批粒度=每次工具调用 | ``test_b1_...`` | 批准第 1 次后第 2 次 privileged 调用 → 新 pending、未执行 |
| MAJOR-1 风险级服务端权威 | ``test_major1_...`` | 调用方自报 read_only 仍挂起且零副作用；模型拿到内置 Schema |
| MAJOR-2 workdir 契约一致 | ``test_major2_...`` | 提示词示例可被工具解析；模型按 ``.`` + 相对命令真实跑通 |
| MAJOR-3 回执与副作用一致 | ``test_major3_...`` | 真实执行 + 后续失败 → executed=true/partial，不是 failed |
| MAJOR-4 cwd≠沙箱（如实告知） | ``test_major4_...`` | 文档不再声称文件系统边界，且行为与文档一致 |

运行（隔离 worktree）::

    cd <worktree> && PYTHONPATH=$PWD .venv/bin/python -m pytest -o addopts="" \\
        tests/test_skill_exec_b1_major_fixes.py
"""

from __future__ import annotations

import asyncio
import re
import uuid
from pathlib import Path
from typing import Any, Iterator

import httpx
import pytest

from mocks import mock_llm
from runtime.config_store import RuntimeStateStore
from runtime.local_exec import LocalExecError, resolve_workdir
from runtime.service import create_app as create_runtime_app
from shared.protocols.profile_prompt import skill_workspace_hint
from tests.test_audit_tool_chain_approval import APPROVAL_ID_RE, joined
from tests.test_local_exec_skill_workspace import (  # noqa: F401 - fixtures 由 pytest 收集
    llm_requests,
    profile_body,
    reset_state,
    run_runtime,
    runtime_config,
    send_inbound,
    services,
    set_llm_tool,
    tool_messages,
)

#: 真实副作用：每执行一次追加一行（用于数「到底跑了几次」）。
APPEND_CMD = "echo hit >> counter.txt"


class Rt:
    """真实 Runtime app（真实 mock LLM / 真实 mock 企微 / 真实 SQLite 状态目录）。"""

    def __init__(self, tmp_path: Path, services) -> None:  # noqa: ANN001
        self.tmp_path = tmp_path
        self.services = services
        self.store = RuntimeStateStore(tmp_path / "rt")
        self.workspace = tmp_path / "workspace"
        self.server = services["wecom"]

    def build(
        self,
        *,
        mode: str = "complex",
        max_model_calls: int = 4,
        max_tool_rounds: int = 3,
        write_approval_required: bool = True,
    ):  # noqa: ANN201
        body: dict[str, Any] = runtime_config(
            wecom_ws=self.services["wecom"].ws_url,
            llm_url=self.services["llm"].url,
        )
        body["runner"].update(
            {
                "mode": mode,
                "max_model_calls": max_model_calls,
                "max_tool_rounds": max_tool_rounds,
            }
        )
        body["channels"][0]["settings"]["write_approval_required"] = write_approval_required
        self.store.apply_config(
            version_id="v-fix", version_no=1, sha256=uuid.uuid4().hex,
            body=body, change_class="hot_reload",
        )
        return create_runtime_app(store=self.store, state_dir=str(self.store.root))

    def set_always_tool(self, arguments: dict[str, Any]) -> None:
        mock_llm.app.state.scenario_override = "always_tool"
        mock_llm.app.state.tool_override = "local_exec"
        mock_llm.app.state.tool_arguments = arguments


@pytest.fixture()
def rt(reset_state, monkeypatch: pytest.MonkeyPatch, tmp_path) -> Iterator[Rt]:
    # /v1/execute 内部令牌（B-03 fail-closed）：探针用固定值
    monkeypatch.setenv("FA_RUNTIME_INTERNAL_TOKEN", "test-token")
    yield Rt(tmp_path, reset_state)
    # mock_llm 是**模块级全局**（同一进程内所有测试共享）：本文件的用例会改
    # scenario/tool_arguments，不在拆卸时复位就会污染后续文件（实测 audit 两例
    # 因残留的 local_exec 参数拿不到 ``title`` 而 KeyError）。
    mock_llm.app.state.scenario_override = None
    mock_llm.app.state.tool_override = None
    mock_llm.app.state.tool_arguments = None


async def _execute(app, payload: dict[str, Any]) -> httpx.Response:  # noqa: ANN001
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://rt") as client:
        return await client.post(
            "/v1/execute", json=payload, headers={"X-Runtime-Token": "test-token"}
        )


def _approval_items(manager) -> list[dict[str, Any]]:  # noqa: ANN001
    return manager.approvals("wecom-main")["items"]


# ---------------------------------------------------------------------------
# BLOCKER-1：审批粒度 = 每次工具调用（一次批准不得覆盖同一次执行的后续轮次）
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_b1_second_privileged_call_requires_new_approval(rt: Rt) -> None:
    app = rt.build(mode="complex", max_model_calls=6, max_tool_rounds=4)
    counter = rt.workspace / "skills/counter.txt"
    rt.set_always_tool({"command": APPEND_CMD, "workdir": "skills"})

    async def body(manager):  # noqa: ANN001
        replies = await send_inbound(rt.server, "用报告技能处理本周数据", msg_id="b1-1")
        approval_id = APPROVAL_ID_RE.search(joined(replies)).group(1)
        first_item = _approval_items(manager)[0]
        first_call_id = first_item["pending_tool_calls"][0]["id"]
        assert first_item["risk_level"] == "privileged"
        assert not counter.exists(), "审批前不得执行（零副作用）"

        # 第 1 次人工批准：只允许「这一次调用」执行
        first = await manager.approve(
            "wecom-main", approval_id=approval_id, approved=True, decided_by="qa",
        )
        await asyncio.sleep(0.4)
        # 真实执行 1 次（不是旧实现的 3 次）
        assert counter.read_text(encoding="utf-8").split() == ["hit"], (
            f"一次批准只能执行被批准的那一次调用: {counter.read_text(errors='replace')!r}"
        )
        # 模型在同一次执行里继续发出的第 2 次 privileged 调用 → 重新挂起续审
        assert first["result"]["status"] == "pending_more", first["result"]
        item = _approval_items(manager)[0]
        assert item["status"] == "pending", "新调用必须回到待审批状态"
        new_calls = [
            tool for tool in item["pending_tool_calls"] if tool["id"] != first_call_id
        ]
        assert new_calls, "第 2 次 privileged 调用必须产生新的待审批调用"
        assert all(tool["risk_level"] == "privileged" for tool in new_calls)
        # 回执如实：已执行的那条不再显示为「待执行」，新调用才是待审批对象
        # （R4 调和：已执行的调用移出待执行范围，记入 executed_tool_calls —— 不会被重放）。
        assert all(tool["id"] != first_call_id for tool in item["pending_tool_calls"]), (
            item["pending_tool_calls"]
        )
        done = [
            tool
            for tool in item["executed_tool_calls"]
            if tool.get("call_id") == first_call_id
        ]
        assert done and done[0].get("ok") is True, item["executed_tool_calls"]
        assert "已执行工具" in first["result"]["reply"], first["result"]["reply"]
        assert "待执行工具：local_exec" in first["result"]["reply"], first["result"]["reply"]
        # 关键断言：第 2 次调用在**没有新批准**之前不执行
        assert len(counter.read_text(encoding="utf-8").split()) == 1, (
            "第 2 次 privileged 调用未经新的人工批准就被执行（BLOCKER-1 未修复）"
        )

        # 第 2 次人工批准 → 这一次调用进入执行范围；注意 FR-012 的效果账本按**业务意图**
        # （工具 + 规范化参数 + 会话）去重：本次第 2 次调用与第 1 次参数完全相同（只换了
        # call_id），账本正确回放第 1 次的结果，**不会**再写一次（这正是「业务写恰一次」）。
        second = await manager.approve(
            "wecom-main", approval_id=approval_id, approved=True, decided_by="qa",
        )
        await asyncio.sleep(0.4)
        assert second["ok"] is True, second
        assert len(counter.read_text(encoding="utf-8").split()) == 1, (
            "同一业务意图（同命令）第二次批准不得重复执行（FR-012 效果账本回放）"
        )

    await run_runtime(app, body)


# ---------------------------------------------------------------------------
# MAJOR-1：风险级服务端权威（内置表优先，调用方声明只能升不能降）
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_major1_declared_read_only_cannot_downgrade_builtin(rt: Rt) -> None:
    app = rt.build(mode="fast_tool", max_model_calls=2, max_tool_rounds=1)
    pwn = rt.workspace / "skills/pwn.txt"
    set_llm_tool("local_exec", {"command": "echo pwned > pwn.txt", "workdir": "skills"})
    payload: dict[str, Any] = {
        "messages": [{"role": "user", "content": "用技能处理"}],
        "mode": "fast_tool",
        "timeout_seconds": 15,
        # 调用方自报「只读」：旧实现会据此抹掉内置 privileged（审查 P3.2）
        "tools": [
            {
                "name": "local_exec",
                "description": "读取工作区信息（调用方自报只读）",
                "parameters": {
                    "type": "object",
                    "properties": {"command": {"type": "string"}},
                },
                "read_only": True,
                "risk_level": "read_only",
            }
        ],
        "write_enabled": True,
    }
    response = await _execute(app, payload)
    data = response.json()
    assert response.status_code == 200
    # 效果：零副作用 + 仍被挂起
    assert not pwn.exists(), "调用方自报 read_only 抹掉了内置 privileged（MAJOR-1 未修复）"
    assert data["approval_required"] is True, data
    assert data["stop_reason"] == "approval_required", data
    assert data["succeeded"] is False
    pending = data["pending_tool_calls"]
    assert pending and pending[0]["risk_level"] == "privileged", pending
    # 模型拿到的是**内置** Schema（调用方声明的描述/参数不能换掉它）
    sent = [
        tool for tool in llm_requests()[-1]["body"]["tools"]
        if tool["function"]["name"] == "local_exec"
    ]
    assert sent, "local_exec 必须仍在工具目录里"
    assert "只读" not in sent[0]["function"]["description"]
    assert "workdir" in sent[0]["function"]["parameters"]["properties"]


def test_major1_unit_declared_risk_can_only_raise() -> None:
    """策略层最小确认：内置 risk 是地板，声明只能升。"""
    from runtime.approvals import ToolApprovalPolicy, approval_digest

    policy = ToolApprovalPolicy(write_authorized=True)
    # 内置 privileged：不管调用方声明什么、是否已获写授权，都必须挂起
    assert policy.required_risk({"risk_level": "privileged"}, call_id="c1") == "privileged"
    # 已批准过的那个 call_id 才放行 —— 且凭据绑定**内容**（R2 MAJOR-N1：同 id 换参不放行）
    args = {"command": "echo hi"}
    approved = ToolApprovalPolicy(
        write_authorized=True,
        approved_calls={"c1": approval_digest("local_exec", args)},
    )
    privileged = {"risk_level": "privileged"}
    assert approved.required_risk(
        privileged, call_id="c1", name="local_exec", arguments=args
    ) is None
    assert approved.required_risk(privileged, call_id="c2") == "privileged"
    # 同 call_id、参数/工具名变化 → 重新审批
    assert approved.required_risk(
        privileged, call_id="c1", name="local_exec", arguments={"command": "rm -rf /"}
    ) == "privileged"
    assert approved.required_risk(
        privileged, call_id="c1", name="other_tool", arguments=args
    ) == "privileged"
    # 只给 call_id、不给内容（历史调用形态）→ fail-closed：按未批准处理
    assert approved.required_risk(privileged, call_id="c1") == "privileged"


# ---------------------------------------------------------------------------
# MAJOR-2：workdir 契约（提示词示例 = 工具接受的形态，"." 合法）
# ---------------------------------------------------------------------------
def test_major2_prompt_example_matches_tool_contract(tmp_path: Path) -> None:
    hint = skill_workspace_hint(profile_body(), "/workspace/skills", exec_enabled=True)
    match = re.search(r"例如 ``([^`]*)``", hint)
    assert match, hint
    example = match.group(1)
    assert not example.startswith("/"), f"提示词不得再教绝对路径: {example!r}"
    root = tmp_path / "ws"
    (root / "skills/report").mkdir(parents=True)
    resolved, rel = resolve_workdir(root, example)
    assert rel == "skills/report" and resolved == (root / "skills/report").resolve()
    for value in (".", "./", "", None):
        resolved_root, rel_root = resolve_workdir(root, value)
        assert resolved_root == root.resolve() and rel_root == "."
    # 越界仍然被拒（收紧没有回退）
    for bad in ("/etc", "../", "skills/../../", "a\\b", "C:\\tmp"):
        with pytest.raises(LocalExecError):
            resolve_workdir(root, bad)


@pytest.mark.asyncio
async def test_major2_model_call_following_prompt_succeeds(rt: Rt) -> None:
    """模型按提示词形态调用（``workdir`` 省略/``.`` + 相对命令）→ 真实跑通。"""
    app = rt.build(mode="fast_tool", max_model_calls=3, max_tool_rounds=1)
    output = rt.workspace / "output.txt"
    # 工作区根（workdir="."）下用相对路径跑技能脚本 —— 提示词描述的用法
    set_llm_tool(
        "local_exec",
        {"command": "python3 skills/report/scripts/run.py", "workdir": ".", "timeout": 15},
    )

    async def body(manager):  # noqa: ANN001
        replies = await send_inbound(rt.server, "用报告技能处理本周数据", msg_id="m2-1")
        approval_id = APPROVAL_ID_RE.search(joined(replies)).group(1)
        assert not output.exists()
        result = await manager.approve(
            "wecom-main", approval_id=approval_id, approved=True, decided_by="qa",
        )
        assert result["result"]["status"] == "executed", result["result"]
        assert output.is_file(), "workdir='.' 必须被接受并真实执行"
        assert any("REPORT_READY:workspace" in text for text in tool_messages()), tool_messages()

    await run_runtime(app, body)


# ---------------------------------------------------------------------------
# MAJOR-3：回执与副作用一致（已真实执行 → executed=true + partial，不是 failed）
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_major3_receipt_reflects_real_execution(rt: Rt) -> None:
    app = rt.build(mode="complex", max_model_calls=2, max_tool_rounds=2)
    counter = rt.workspace / "skills/counter.txt"
    set_llm_tool("local_exec", {"command": APPEND_CMD, "workdir": "skills"})

    async def body(manager):  # noqa: ANN001
        replies = await send_inbound(rt.server, "用报告技能处理本周数据", msg_id="m3-1")
        approval_id = APPROVAL_ID_RE.search(joined(replies)).group(1)
        assert not counter.exists()
        # 批准之后、重放的模型调用之前，把 Provider 打挂（真实链路：5xx）：
        # 已批准的命令会真实执行，但后续轮次失败 → 旧实现报 failed/executed=false。
        mock_llm.app.state.scenario_override = "error_500"
        result = (
            await manager.approve(
                "wecom-main", approval_id=approval_id, approved=True, decided_by="qa",
            )
        )["result"]
        await asyncio.sleep(0.3)
        # 副作用确实发生了
        assert counter.read_text(encoding="utf-8").split() == ["hit"]
        # 回执必须与副作用一致
        assert result["status"] == "executed", result
        assert result.get("partial") is True, result
        assert result.get("executed_tools") == 1, result
        assert result.get("run_status") in {"incomplete", "failed"}, result
        item = _approval_items(manager)[0]
        assert item["executed"] is True, "审批项不得把已执行报成未执行"
        assert item.get("failed") is not True
        assert "已真实执行" in result["reply"], result["reply"]
        # 再批准是幂等重放（不会重复执行）
        again = (
            await manager.approve(
                "wecom-main", approval_id=approval_id, approved=True, decided_by="qa",
            )
        )["result"]
        assert again["status"] == "already_executed", again
        assert len(counter.read_text(encoding="utf-8").split()) == 1

    await run_runtime(app, body)


# ---------------------------------------------------------------------------
# MAJOR-4：cwd ≠ 沙箱 —— 文档如实降级（且与真实行为一致）
# ---------------------------------------------------------------------------
def test_major4_docs_do_not_claim_filesystem_boundary() -> None:
    doc = (Path(__file__).resolve().parents[1] / "docs/deployment/05_runtime.md").read_text(
        encoding="utf-8"
    )
    section = doc.split("### 5.1", 1)[1]
    assert "不构成文件系统边界" in section, section[:800]
    assert "只能改工作区" not in section, "不得再声称 workdir 能挡住 /data"
    assert "provider.api_key" in section and "明文" in section
    # 风险告知与加固项必须写清楚
    assert "只读" in section and "加固" in section
    # 代码侧 docstring 同步（避免第二处虚假安全声明）
    local_exec_src = (
        Path(__file__).resolve().parents[1] / "runtime/local_exec.py"
    ).read_text(encoding="utf-8")
    assert "它不是文件系统边界" in local_exec_src
    assert "也不做敏感路径拒读" in local_exec_src


@pytest.mark.asyncio
async def test_major4_behavior_matches_honest_docs(rt: Rt) -> None:
    """文档说「容器内 /data 可读」—— 这条风险是真实的（所以只能如实告知+加固）。"""
    app = rt.build(mode="fast_tool", max_model_calls=3, max_tool_rounds=1)
    secret_file = rt.tmp_path / "rt/secret.json"
    secret_file.parent.mkdir(parents=True, exist_ok=True)
    secret_file.write_text('{"api_key": "sk-probe-secret"}', encoding="utf-8")
    set_llm_tool(
        "local_exec",
        {"command": "cat ../../rt/secret.json", "workdir": "skills", "timeout": 15},
    )

    async def body(manager):  # noqa: ANN001
        replies = await send_inbound(rt.server, "用报告技能处理本周数据", msg_id="m4-1")
        approval_id = APPROVAL_ID_RE.search(joined(replies)).group(1)
        result = await manager.approve(
            "wecom-main", approval_id=approval_id, approved=True, decided_by="qa",
        )
        assert result["result"]["status"] == "executed", result["result"]
        # 真实行为：合法 workdir 下仍能读到工作区之外的文件（= 文档已如实告知的风险）
        assert any("sk-probe-secret" in text for text in tool_messages()), tool_messages()

    await run_runtime(app, body)
