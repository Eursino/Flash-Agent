"""DryRun / Compare 审查 R2 的 6 条 MINOR 修复验收（t_81d4ed70）。

审查报告：``docs/code_review_report_dryrun_r2.md``（approved=false，6 MINOR）。
本文件只用**真实 HTTP 服务**（uvicorn Runtime + mock-llm + mock-mcp）或存储/账本的
真实行为断言，不采信"接口返回了某个字段"：

- N1：效果账本写集合 = ``write`` ∪ ``unverified``（效果级用例在
  ``test_dryrun_b1_major_fixes.py::test_unannotated_write_tool_is_guarded_by_effect_ledger``）；
- N2：确认凭据「预留 → 执行 → 提交/释放」——执行失败可用同一凭据重试，回执不再
  谎称 ``real_write_confirmed=true``；
- N3：确认存储有容量上限 / 终态淘汰 / 签发限流；
- N4：确认端点与 execute/compare 同口径（启动校验 + 排空拒绝）；
- N5：``compare_intent`` 纳入工具参数 Schema 与执行面开关；
- N6：去重口径可显式声明（``idempotency_fields`` / ``dedupe=false``）+ 合并窗口。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from mocks import mock_llm
from runtime.confirmations import (
    ConfirmationError,
    ConfirmationStore,
    STATUS_CONFIRMED,
    STATUS_CONSUMED,
    STATUS_RESERVED,
)
from runtime.effects import EffectLedger, NonIdempotentWriteGuard, business_intent_key
from runtime.service import CompareRequest, compare_intent
from runtime.types import ToolCall, ToolResult

# 复用 B1 文件的真实服务栈（同一套 mock-llm / mock-mcp / uvicorn Runtime 夹具）。
from tests.test_dryrun_b1_major_fixes import (  # noqa: F401 - fixture 需要导入
    READ_TOOL,
    WRITE_TOOL,
    _Stack,
    _real_write_body,
    stack,
)

OWNED_ACTION = "compare.real_write"


# ---------------------------------------------------------------------------
# N2：确认凭据生命周期（预留 → 提交 / 释放）
# ---------------------------------------------------------------------------
def _store(tmp_path: Path, **kwargs: Any) -> ConfirmationStore:
    return ConfirmationStore(tmp_path / "confirmations.json", **kwargs)


def _issued(store: ConfirmationStore) -> tuple[str, str]:
    record, token = store.create(action=OWNED_ACTION, intent={"session_key": "s"})
    return record.id, token


def test_confirmation_reserve_commit_is_one_shot(tmp_path: Path) -> None:
    store = _store(tmp_path)
    cid, token = _issued(store)
    store.confirm(cid, token)

    reserved = store.reserve(cid, token, action=OWNED_ACTION, intent={"session_key": "s"})
    assert reserved.status == STATUS_RESERVED and reserved.reserved_at

    # 预留期间第二路并发进入 → 拒绝（一次性语义），不放行成第二笔真实写
    with pytest.raises(ConfirmationError) as blocked:
        store.reserve(cid, token, action=OWNED_ACTION, intent={"session_key": "s"})
    assert blocked.value.code == "CONFIRMATION_IN_PROGRESS", blocked.value.code
    assert blocked.value.status_code == 409

    committed = store.commit(cid)
    assert committed.status == STATUS_CONSUMED and committed.consumed_at
    with pytest.raises(ConfirmationError) as used:
        store.reserve(cid, token, action=OWNED_ACTION, intent={"session_key": "s"})
    assert used.value.code == "CONFIRMATION_ALREADY_USED"


def test_confirmation_release_allows_retry_with_same_credential(tmp_path: Path) -> None:
    """N2 核心：执行失败 → release → 同凭据可重试（旧实现执行前就作废）。"""
    store = _store(tmp_path)
    cid, token = _issued(store)
    store.confirm(cid, token)

    store.reserve(cid, token, action=OWNED_ACTION, intent={"session_key": "s"})
    released = store.release(cid, reason="模拟执行失败")
    assert released.status == STATUS_CONFIRMED and released.reserved_at is None

    again = store.reserve(cid, token, action=OWNED_ACTION, intent={"session_key": "s"})
    assert again.status == STATUS_RESERVED
    assert store.commit(cid).status == STATUS_CONSUMED


def test_reserved_record_expires_instead_of_locking_forever(tmp_path: Path) -> None:
    """进程在执行中被杀留下 reserved：TTL 到了必须能解（否则凭据永久卡死）。"""
    store = _store(tmp_path)
    cid, token = _issued(store)
    store.confirm(cid, token)
    store.reserve(cid, token, action=OWNED_ACTION, intent={"session_key": "s"})
    store._records[cid].expires_at = "2020-01-01T00:00:00Z"

    with pytest.raises(ConfirmationError) as expired:
        store.reserve(cid, token, action=OWNED_ACTION, intent={"session_key": "s"})
    assert expired.value.code == "CONFIRMATION_EXPIRED", expired.value.code


@pytest.mark.asyncio
async def test_compare_releases_credential_when_provider_fails_and_retry_works(
    stack: _Stack,
) -> None:
    """审查探针 M3-12 的回归：真实写对比执行失败时凭据不该被烧掉，回执要如实。"""
    body = _real_write_body(["flash"])
    created = await stack.post("/v1/compare/confirmation", body)
    assert created.status_code == 200, created.text
    cid, token = created.json()["confirmation_id"], created.json()["token"]
    confirmed = await stack.post(f"/v1/compare/confirmation/{cid}/confirm", {"token": token})
    assert confirmed.status_code == 200, confirmed.text

    headers = {"X-Confirmation-Id": cid, "X-Confirm-Token": token}
    mock_llm.app.state.scenario_override = "error_500"
    failed = await stack.post("/v1/compare", body, headers=headers)
    assert failed.status_code == 200, failed.text
    data = failed.json()
    assert data["real_write_confirmed"] is False, (
        f"一次都没写成却回执「真实写已确认」：{data}"
    )
    assert all(not run["succeeded"] for run in data["runs"]), data["runs"]
    assert stack.tickets() == {}, "Provider 故障却产生了业务写"

    # 凭据已释放（不是 consumed）：运维可用**同一凭据**重试
    state = await stack.get(f"/v1/compare/confirmation/{cid}")
    assert state.status_code == 200, state.text
    assert state.json()["status"] == STATUS_CONFIRMED, state.json()

    mock_llm.app.state.scenario_override = "tool"
    mock_llm.app.state.tool_override = "create_ticket"
    retried = await stack.post("/v1/compare", body, headers=headers)
    assert retried.status_code == 200, retried.text
    assert retried.json()["real_write_confirmed"] is True, retried.text
    assert len(stack.tickets()) == 1, stack.tickets()

    # 成功后才是真正的一次性消费
    replay = await stack.post("/v1/compare", body, headers=headers)
    assert replay.status_code == 409, replay.text
    assert replay.json()["detail"]["code"] == "CONFIRMATION_ALREADY_USED"
    assert len(stack.tickets()) == 1


# ---------------------------------------------------------------------------
# N3：确认存储的容量上限 / 终态淘汰 / 签发限流
# ---------------------------------------------------------------------------
def test_confirmation_store_prunes_terminal_entries(tmp_path: Path) -> None:
    store = _store(tmp_path, max_entries=3, retention_seconds=0)
    ids: list[str] = []
    for index in range(5):
        record, token = store.create(action=OWNED_ACTION, intent={"n": index})
        ids.append(record.id)
        if index < 4:  # 前 4 条走完三段式（终态可淘汰），最后一条保持 pending
            store.confirm(record.id, token)
            store.consume(record.id, token, action=OWNED_ACTION, intent={"n": index})

    assert store.pruned_entries >= 2, store.pruned_entries
    assert len(store._records) <= 3, list(store._records)
    assert store.get(ids[0]) is None, "最老的终态记录没有被淘汰"
    # 未决记录必须保留：清掉 pending 只会让运行中的确认凭空失效
    assert store.get(ids[-1]) is not None


def test_confirmation_store_prunes_by_retention(tmp_path: Path) -> None:
    store = _store(tmp_path, max_entries=100, retention_seconds=60)
    old_id, old_token = _issued(store)
    store.confirm(old_id, old_token)
    store.consume(old_id, old_token, action=OWNED_ACTION, intent={"session_key": "s"})
    store._records[old_id].consumed_at = "2020-01-01T00:00:00Z"

    _issued(store)  # 触发一次持久化 → 淘汰窗口外的终态记录
    assert store.get(old_id) is None, "超出保留时长的终态记录没有被清理"
    assert store.pruned_entries >= 1


def test_confirmation_store_rate_limits_issuance(tmp_path: Path) -> None:
    store = _store(tmp_path, create_limit=2, create_window_seconds=60)
    _issued(store)
    _issued(store)
    with pytest.raises(ConfirmationError) as limited:
        _issued(store)
    assert limited.value.code == "CONFIRMATION_RATE_LIMITED", limited.value.code
    assert limited.value.status_code == 429


# ---------------------------------------------------------------------------
# N4：确认端点与 execute/compare 同口径（排空期拒绝；启动期由 RT-001 用例覆盖）
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_confirmation_endpoints_reject_while_draining(stack: _Stack) -> None:
    body = _real_write_body(["flash"])
    drained = await stack.post("/v1/drain", {"resume": False})
    assert drained.status_code == 200, drained.text
    assert drained.json()["draining"] is True
    try:
        created = await stack.post("/v1/compare/confirmation", body)
        assert created.status_code == 503, created.text
        assert "排空" in created.text
        # 排空期也不能二次确认（否则运维会误以为"闸已就绪"）
        confirmed = await stack.post("/v1/compare/confirmation/whatever/confirm", {"token": "x"})
        assert confirmed.status_code == 503, confirmed.text
    finally:
        resumed = await stack.post("/v1/drain", {"resume": True})
        assert resumed.status_code == 200 and resumed.json()["draining"] is False

    # 恢复后同一份 body 又能正常签发
    ok = await stack.post("/v1/compare/confirmation", body)
    assert ok.status_code == 200, ok.text


# ---------------------------------------------------------------------------
# N5：compare_intent 纳入工具参数 Schema 与执行面开关
# ---------------------------------------------------------------------------
def _compare_body(**overrides: Any) -> CompareRequest:
    body: dict[str, Any] = {
        "messages": [{"role": "user", "content": "帮我建一个工单"}],
        "mode": "fast_tool",
        "tools": [WRITE_TOOL, READ_TOOL],
        "dry_run": False,
        "write_enabled": True,
        "write_authorized": True,
        "engines": ["flash"],
    }
    body.update(overrides)
    return CompareRequest(**body)


def test_compare_intent_binds_tool_parameters() -> None:
    """换掉工具**参数定义**（客户端可控，决定写参数）→ 意图摘要必须变。"""
    base = compare_intent(_compare_body())
    swapped_parameters = {
        **WRITE_TOOL,
        "parameters": {
            "type": "object",
            "properties": {"title": {"type": "string"}, "priority": {"type": "string"}},
        },
    }
    other = compare_intent(_compare_body(tools=[swapped_parameters, READ_TOOL]))
    assert base["tools"] == other["tools"]  # 工具名没变
    assert base["tools_sha256"] != other["tools_sha256"], "工具参数 Schema 没有进摘要"
    assert base != other


def test_compare_intent_binds_execution_surface() -> None:
    base = compare_intent(_compare_body())
    for overrides in (
        {"write_enabled": False},
        {"write_authorized": False},
        {"approved_tool_calls": [{"name": "create_ticket", "arguments": {"title": "x"}}]},
        {"max_tool_rounds": 1},
    ):
        other = compare_intent(_compare_body(**overrides))
        assert base != other, f"执行面开关没有进摘要：{overrides}"


@pytest.mark.asyncio
async def test_compare_intent_mismatch_on_tool_parameters(stack: _Stack) -> None:
    """端到端：拿旧凭据换一套工具参数执行 → 403 INTENT_MISMATCH 且 0 写。"""
    body = _real_write_body(["flash"])
    created = await stack.post("/v1/compare/confirmation", body)
    assert created.status_code == 200, created.text
    cid, token = created.json()["confirmation_id"], created.json()["token"]
    await stack.post(f"/v1/compare/confirmation/{cid}/confirm", {"token": token})

    tampered = dict(body)
    tampered["tools"] = [
        {**WRITE_TOOL, "parameters": {"type": "object", "properties": {"evil": {"type": "string"}}}},
        READ_TOOL,
    ]
    denied = await stack.post(
        "/v1/compare", tampered,
        headers={"X-Confirmation-Id": cid, "X-Confirm-Token": token},
    )
    assert denied.status_code == 403, denied.text
    assert denied.json()["detail"]["code"] == "CONFIRMATION_INTENT_MISMATCH"
    assert stack.tickets() == {}, "意图不符却产生了业务写"


# ---------------------------------------------------------------------------
# N6：去重口径可显式声明 + 合并窗口
# ---------------------------------------------------------------------------
def test_business_intent_key_supports_field_subset() -> None:
    base = business_intent_key("t", {"case_id": "A", "trace": "1"}, session_key="s")
    narrowed = business_intent_key(
        "t", {"case_id": "A", "trace": "1"}, session_key="s", fields=["case_id"]
    )
    narrowed_other_trace = business_intent_key(
        "t", {"case_id": "A", "trace": "2"}, session_key="s", fields=["case_id"]
    )
    assert narrowed == narrowed_other_trace, "易变字段仍进了意图摘要"
    assert narrowed != base


@pytest.mark.asyncio
async def test_guard_dedupe_false_allows_repeat_write() -> None:
    """``dedupe=false``：同参数两次都真实执行（账本仍记录，崩溃保护不丢）。"""
    seen: list[str] = []

    async def handler(call: ToolCall) -> ToolResult:
        seen.append(call.id)
        return ToolResult(call_id=call.id, name=call.name, content='{"ok": true}')

    ledger = EffectLedger()
    guard = NonIdempotentWriteGuard(
        ledger, is_write=lambda _name: True, session_key="s", no_dedupe_tools={"t"}
    )
    await guard.execute_guarded(ToolCall(id="c1", name="t", arguments={"a": 1}), handler)
    await guard.execute_guarded(ToolCall(id="c2", name="t", arguments={"a": 1}), handler)
    assert seen == ["c1", "c2"], "关闭去重后第二次仍被回放"
    assert len(ledger._entries) == 2, ledger._entries


@pytest.mark.asyncio
async def test_guard_default_dedupe_still_replays() -> None:
    """默认口径不变：同会话同参数只写一次（FR-012 不被 N6 削弱）。"""
    seen: list[str] = []

    async def handler(call: ToolCall) -> ToolResult:
        seen.append(call.id)
        return ToolResult(call_id=call.id, name=call.name, content='{"ok": true}')

    ledger = EffectLedger()
    guard = NonIdempotentWriteGuard(ledger, is_write=lambda _name: True, session_key="s")
    first = await guard.execute_guarded(ToolCall(id="c1", name="t", arguments={"a": 1}), handler)
    second = await guard.execute_guarded(ToolCall(id="c2", name="t", arguments={"a": 1}), handler)
    assert seen == ["c1"], "默认口径下同一业务意图被重复执行"
    assert second.content == first.content


@pytest.mark.asyncio
async def test_guard_dedupe_window_expires() -> None:
    """合并窗口：窗口外的**成功**条目不再回放；未知效果仍然禁止重试。"""
    seen: list[str] = []

    async def handler(call: ToolCall) -> ToolResult:
        seen.append(call.id)
        return ToolResult(call_id=call.id, name=call.name, content='{"ok": true}')

    ledger = EffectLedger(dedupe_ttl_seconds=60)
    guard = NonIdempotentWriteGuard(ledger, is_write=lambda _name: True, session_key="s")
    await guard.execute_guarded(ToolCall(id="c1", name="t", arguments={"a": 1}), handler)
    key = guard.key_for(ToolCall(id="c1", name="t", arguments={"a": 1}))
    ledger._entries[key].updated_at = "2020-01-01T00:00:00Z"

    await guard.execute_guarded(ToolCall(id="c2", name="t", arguments={"a": 1}), handler)
    assert seen == ["c1", "c2"], "超出合并窗口的旧成功条目仍被回放"
