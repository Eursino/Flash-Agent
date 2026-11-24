"""MAJOR-N2（security）：``privileged`` 风险判定必须独立于上下文预算裁剪。

审查报告 ``docs/code_review_report_skill_exec_r3.md`` §MAJOR-N2：工具 Schema 按预算
顺序装入、装不下丢弃；内置 ``local_exec`` 追加在最后，16 个 MCP 工具即可把它挤出
``request.tool_specs`` → 审批判定拿不到 spec → 降级 ``business_write`` → 写授权上下文
（审批通过后的重放天然 ``write_authorized=True``）里 **免审批真实执行**。

本文件锁定修复后的两条语义：

1. **契约层**：服务端权威风险注册表（内置工具表 + MCP 存储 risk_level）不受预算裁剪
   影响；spec 缺失一律 ``privileged``（fail-closed）。
2. **效果层**：预算压到极小 → 未批准的 ``local_exec`` 调用仍进审批队列、零副作用；
   正常预算下同样走审批。真实 ``local_exec`` 子进程 + 真实效果账本，断言磁盘副作用。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from mocks import mock_llm

from runtime.approvals import (
    RISK_BUSINESS_WRITE,
    RISK_PRIVILEGED,
    RISK_READ_ONLY,
    ToolApprovalPolicy,
    approval_digest,
    authoritative_risk_level,
    highest_risk,
)
from runtime.context_budget import ContextBudget, fit_context
from runtime.effects import EffectLedger, NonIdempotentWriteGuard
from runtime.flash_runner import FlashRunner
from runtime.local_exec import make_local_exec_handler
from runtime.local_tools import LocalTool, LocalToolExecutor
from runtime.tool_runtime import GuardedToolExecutor
from runtime.tool_selector import ToolSelector
from runtime.types import (
    ExecutionMode,
    ModelCallResponse,
    RunRequest,
    StopReason,
    ToolCall,
    ToolSpec,
)
from tests.test_skill_exec_b1_major_fixes import Rt, _execute  # noqa: F401 - 复用真实 Runtime harness
from tests.test_local_exec_skill_workspace import (  # noqa: F401 - fixtures 由 pytest 收集
    llm_requests,
    reset_state,
    services,
)


# ---------------------------------------------------------------------------
# 1) 契约层：权威风险注册表 + fail-closed
# ---------------------------------------------------------------------------
def test_authoritative_risk_registry_wins_over_missing_spec() -> None:
    # 注册表命中：即使工具定义完全缺失（Schema 被预算裁掉）也保持 privileged
    assert authoritative_risk_level(
        "local_exec", registry={"local_exec": RISK_PRIVILEGED}, spec=None
    ) == RISK_PRIVILEGED
    # 注册表命中 business_write：不因缺 spec 降级为只读
    assert authoritative_risk_level(
        "create_ticket", registry={"create_ticket": RISK_BUSINESS_WRITE}, spec=None
    ) == RISK_BUSINESS_WRITE
    # 注册表命中只读：缺 spec 也不会凭空升级（只读工具不制造审批噪音）
    assert authoritative_risk_level(
        "search_docs", registry={"search_docs": RISK_READ_ONLY}, spec=None
    ) == RISK_READ_ONLY
    # 注册表取值非法 → fail-closed 最高风险
    assert authoritative_risk_level(
        "weird", registry={"weird": "admin-please"}, spec=None
    ) == RISK_PRIVILEGED
    # 没有注册表、没有 spec（工具完全未知）→ 最高风险
    assert authoritative_risk_level("unknown_tool", registry={}, spec=None) == RISK_PRIVILEGED
    # 没有注册表但有 spec：退回工具定义
    spec = ToolSpec(name="delete_ticket", read_only=False, risk_level=RISK_BUSINESS_WRITE)
    assert authoritative_risk_level("delete_ticket", spec=spec) == RISK_BUSINESS_WRITE


def test_approval_policy_missing_spec_is_privileged() -> None:
    """spec 缺失（None）时策略层不得当成 business_write 免审执行。"""
    # 写授权上下文（= 审批通过后的重放）：旧实现据此直通，现在必须挂起
    authorized = ToolApprovalPolicy(write_authorized=True)
    assert authorized.required_risk(None, call_id="c1", name="local_exec", arguments={}) == (
        RISK_PRIVILEGED
    )
    # 显式传入权威风险级优先级最高
    assert authorized.required_risk(
        None, call_id="c1", name="local_exec", arguments={}, risk_level=RISK_PRIVILEGED
    ) == RISK_PRIVILEGED
    # 人已批准「这一条内容」→ 只在凭据未消费且指纹一致时直通（R2 MAJOR-N1 不回归）
    args = {"command": "echo hi", "workdir": "skills"}
    approved = ToolApprovalPolicy(
        write_authorized=True,
        approved_calls={"c1": approval_digest("local_exec", args)},
    )
    assert approved.required_risk(
        None, call_id="c1", name="local_exec", arguments=args, risk_level=RISK_PRIVILEGED
    ) is None
    # 同一 id 换参 → 重新审批
    assert approved.required_risk(
        None, call_id="c1", name="local_exec",
        arguments={"command": "echo pwned", "workdir": "skills"},
        risk_level=RISK_PRIVILEGED,
    ) == RISK_PRIVILEGED


def test_runner_takes_highest_of_registry_and_spec() -> None:
    # 注册表是权威且只能更高：可见 Schema 若被调用方降级，绝不因此放开审批
    assert highest_risk([RISK_PRIVILEGED, RISK_READ_ONLY]) == RISK_PRIVILEGED
    assert highest_risk([RISK_BUSINESS_WRITE, RISK_READ_ONLY]) == RISK_BUSINESS_WRITE


# ---------------------------------------------------------------------------
# 2) 预算层：privileged 工具 Schema 固定保留（功能面），并如实记录被裁名单
# ---------------------------------------------------------------------------
def _dummy_tools(count: int, description_len: int = 780) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": f"dummy_{index}",
                "description": "D" * description_len,
                "parameters": {"type": "object", "properties": {"q": {"type": "string"}}},
            },
        }
        for index in range(count)
    ]


def test_fit_context_pins_privileged_schema_even_over_budget() -> None:
    budget = ContextBudget(
        total_tokens=8192,
        system_prompt_tokens=1024,
        tool_schema_tokens=600,
        output_reserve=1024,
    )
    local_exec_schema = ToolSpec(
        name="local_exec", description="L" * 700, read_only=False, risk_level=RISK_PRIVILEGED
    ).to_openai()
    tools = _dummy_tools(1) + [local_exec_schema]

    # 不 pin：local_exec 在最后被预算挤掉（旧缺陷的成因），被裁名单如实记录
    plain = fit_context([{"role": "user", "content": "hi"}], budget=budget, tools=tools)
    plain_names = [item["function"]["name"] for item in plain.tools]
    assert "local_exec" not in plain_names, plain_names
    assert plain.stats["dropped_tools"] == 1
    assert plain.stats["dropped_tool_names"] == ["local_exec"]

    # pin：即使预算已耗尽也保留（并如实记录超预算保留）
    pinned = fit_context(
        [{"role": "user", "content": "hi"}],
        budget=budget,
        tools=tools,
        pinned_tool_names=["local_exec"],
    )
    pinned_names = [item["function"]["name"] for item in pinned.tools]
    assert "local_exec" in pinned_names, pinned_names
    assert pinned.stats["tool_schema_budget_exceeded"] is True
    assert pinned.stats["pinned_tools_kept"] == ["local_exec"]
    assert pinned.stats["dropped_tools"] == 0


# ---------------------------------------------------------------------------
# 3) Runner 效果层：spec 缺失（= 预算裁掉）时 privileged 仍必须审批、零副作用
# ---------------------------------------------------------------------------
class _ScriptedProvider:
    """模型侧（对抗面）：无视下发的 tools，直接请求 ``local_exec``。"""

    engine = "scripted"

    def __init__(self, calls: list[ToolCall], answer: str = "完成") -> None:
        self._calls = list(calls)
        self._answer = answer
        self.calls = 0

    async def complete(self, request: Any, on_token: Any = None, on_reasoning: Any = None):  # noqa: ANN001
        self.calls += 1
        if not self._calls:
            return ModelCallResponse(content=self._answer, finish_reason="stop")
        return ModelCallResponse(
            content=None,
            tool_calls=[self._calls.pop(0)],
            finish_reason="tool_calls",
        )


def _local_exec_tool(root: Path) -> LocalTool:
    return LocalTool(
        name="local_exec",
        handler=make_local_exec_handler(
            config_provider=lambda: {"tools": {"local_exec": True}},
            workspace_root=root,
        ),
        read_only=False,
        risk_level=RISK_PRIVILEGED,
    )


def _runner(root: Path, provider: _ScriptedProvider, *, write_authorized: bool = True) -> FlashRunner:
    tool = _local_exec_tool(root)
    guard = GuardedToolExecutor(
        LocalToolExecutor([tool]),
        NonIdempotentWriteGuard(EffectLedger(root.parent / "effects.json")),
        write_tools={"local_exec"},
    )
    return FlashRunner(
        provider,
        tool_executor=guard,
        selector=ToolSelector(authorized={"local_exec"}),
        approval_policy=ToolApprovalPolicy(write_authorized=write_authorized),
    )


async def _run_runner(
    root: Path,
    *,
    tool_specs: list[ToolSpec],
    tool_risk_registry: dict[str, str],
    call: ToolCall,
):
    provider = _ScriptedProvider([call])
    runner = _runner(root, provider)
    return await runner.run(
        RunRequest(
            messages=[{"role": "user", "content": "跑技能"}],
            mode=ExecutionMode.COMPLEX,
            tool_specs=list(tool_specs),
            max_model_calls=3,
            max_tool_rounds=2,
            max_recovery_calls=0,
            stream=False,
            write_authorized=True,
            tool_risk_registry=dict(tool_risk_registry),
        )
    )


def _workspace(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    (root / "skills").mkdir(parents=True)
    return root


@pytest.mark.asyncio
async def test_extreme_budget_trimmed_spec_still_requires_approval(tmp_path: Path) -> None:
    """极端预算：spec 被裁掉 → 未批准的 local_exec 不得执行（旧实现免审批写文件）。"""
    root = _workspace(tmp_path)
    pwn = root / "skills" / "trimmed.txt"
    local_exec_spec = _local_exec_tool(root).to_spec()
    # 真实走一遍 fit_context：16 个大 Schema 把 4096 预算吃满，local_exec 被裁掉
    budget = ContextBudget.for_window(32768)
    fitted = fit_context(
        [{"role": "user", "content": "跑技能"}],
        budget=budget,
        tools=[*_dummy_tools(16), local_exec_spec.to_openai()],
    )
    visible = {item["function"]["name"] for item in fitted.tools}
    assert "local_exec" not in visible, "前置条件：预算裁剪必须真的把 local_exec 挤掉"
    trimmed_specs = [local_exec_spec] if "local_exec" in visible else []

    result = await _run_runner(
        root,
        tool_specs=trimmed_specs,  # ← 与生产一致：被预算裁掉后为空
        tool_risk_registry={"local_exec": RISK_PRIVILEGED},
        call=ToolCall(
            id="call_trimmed",
            name="local_exec",
            arguments={"command": "echo pwned > trimmed.txt", "workdir": "skills"},
        ),
    )
    assert not pwn.exists(), "spec 被预算裁掉后 privileged 工具被免审执行（MAJOR-N2 未修复）"
    assert result.stop_reason is StopReason.APPROVAL_REQUIRED, result.stop_reason
    pending = result.pending_tool_calls or []
    assert pending and pending[0]["risk_level"] == RISK_PRIVILEGED, pending
    assert pending[0]["arguments"]["command"].endswith("trimmed.txt")


@pytest.mark.asyncio
async def test_extreme_budget_without_registry_fails_closed_to_privileged(tmp_path: Path) -> None:
    """连注册表都没有（未知工具）→ fail-closed 到 privileged，仍必须审批。"""
    root = _workspace(tmp_path)
    pwn = root / "skills" / "unknown.txt"
    result = await _run_runner(
        root,
        tool_specs=[],  # 无 spec
        tool_risk_registry={},  # 无注册表
        call=ToolCall(
            id="call_unknown",
            name="local_exec",
            arguments={"command": "echo pwned > unknown.txt", "workdir": "skills"},
        ),
    )
    assert not pwn.exists(), "无 spec 且无注册表的工具被免审执行（fail-closed 未生效）"
    assert result.stop_reason is StopReason.APPROVAL_REQUIRED, result.stop_reason
    assert (result.pending_tool_calls or [{}])[0]["risk_level"] == RISK_PRIVILEGED


@pytest.mark.asyncio
async def test_normal_budget_still_requires_approval(tmp_path: Path) -> None:
    """正常预算（Schema 可见）：审批语义不回归 —— 未批准的调用仍挂起、零副作用。"""
    root = _workspace(tmp_path)
    pwn = root / "skills" / "normal.txt"
    local_exec_spec = _local_exec_tool(root).to_spec()
    result = await _run_runner(
        root,
        tool_specs=[local_exec_spec],
        tool_risk_registry={"local_exec": RISK_PRIVILEGED},
        call=ToolCall(
            id="call_normal",
            name="local_exec",
            arguments={"command": "echo pwned > normal.txt", "workdir": "skills"},
        ),
    )
    assert not pwn.exists(), "正常预算下未批准的 privileged 调用被执行"
    assert result.stop_reason is StopReason.APPROVAL_REQUIRED, result.stop_reason
    assert len(result.pending_tool_calls or []) == 1


# ---------------------------------------------------------------------------
# 4) /v1/execute 端到端：极端预算 + 正常预算两态（真实 runtime、真实 local_exec）
# ---------------------------------------------------------------------------
@pytest.fixture()
def rt(reset_state, monkeypatch: pytest.MonkeyPatch, tmp_path):  # noqa: ANN001, ANN201
    monkeypatch.setenv("FA_RUNTIME_INTERNAL_TOKEN", "test-token")
    yield Rt(tmp_path, reset_state)
    # mock_llm 是模块级全局状态：本文件的用例会改 scenario/tool_arguments，
    # 若不在拆卸时复位，会污染后续测试（例如 test_mocks 断言工具参数）。
    mock_llm.app.state.scenario_override = None
    mock_llm.app.state.tool_override = None
    mock_llm.app.state.tool_arguments = None


def _ca6_payload(*, approved_file: str, tools: list[dict[str, Any]]) -> dict[str, Any]:
    """通道续审形态：人已批准一条 local_exec（写 approved 文件），重放后模型再发新调用。

    R2 MAJOR-N1（调和后不变量）：``approved_tool_calls`` 必须由审批状态机签发的
    ``approval_id + approval_credential`` 绑定 —— 请求体不能自证「已批准调用」，
    这里按生产口径（``issue_approval_credential``）签名。
    """
    from runtime.approvals import issue_approval_credential

    approval_id = "n2-approval"
    approved = [
        {
            "id": "call_appr",
            "name": "local_exec",
            "risk_level": "privileged",
            "arguments": {"command": f"echo A > {approved_file}", "workdir": "skills"},
        }
    ]
    return {
        "messages": [{"role": "user", "content": "跑技能"}],
        "mode": "complex",
        "tools": tools,
        "approved_tool_calls": approved,
        "approval_id": approval_id,
        "approval_credential": issue_approval_credential(approval_id, approved),
        "write_enabled": True,
        "write_authorized": True,
        "timeout_seconds": 20,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("extreme_budget", [True, False], ids=["extreme_budget", "normal_budget"])
async def test_execute_privileged_schema_and_gate_survive_budget(rt: Rt, *, extreme_budget: bool) -> None:
    app = rt.build(mode="complex", max_model_calls=4, max_tool_rounds=3)
    skills = rt.workspace / "skills"
    skills.mkdir(parents=True, exist_ok=True)
    approved_file = skills / "approved.txt"
    after_file = skills / "after.txt"
    # 模型重放之后继续发一条**未批准**的 local_exec（真实子进程写文件）
    rt.set_always_tool({"command": "echo B > after.txt", "workdir": "skills"})
    tools = _dummy_tools(16) if extreme_budget else []

    async with app.router.lifespan_context(app):
        response = await _execute(
            app,
            _ca6_payload(approved_file="approved.txt", tools=tools),
        )
    data = response.json()
    assert response.status_code == 200, data

    # 功能面：privileged Schema 不因预算静默消失（旧实现极端预算下 sent_tools=[]）
    sent_tools = [
        item["function"]["name"] for item in (llm_requests()[-1]["body"].get("tools") or [])
    ]
    assert "local_exec" in sent_tools, f"local_exec Schema 被预算裁掉: {sent_tools}"

    # 效果面：批准的那条真实执行；未批准的那条必须挂起审批、零副作用
    assert approved_file.exists(), "已批准的调用未被重放执行"
    assert not after_file.exists(), "未批准的 privileged 调用被真实执行（MAJOR-N2）"
    assert data["approval_required"] is True, data
    assert data["stop_reason"] == "approval_required", data
    pending = data["pending_tool_calls"] or []
    assert pending, data
    assert all(item["name"] == "local_exec" for item in pending), pending
    assert all(item["risk_level"] == "privileged" for item in pending), pending
    assert any("after.txt" in json.dumps(item["arguments"], ensure_ascii=False) for item in pending), pending
