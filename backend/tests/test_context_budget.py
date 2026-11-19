"""ME-001/002/006：Session 隔离键、/new 重置、压缩阈值、16K/32K Context Budget。"""

from __future__ import annotations

import pytest

from runtime.config_store import RuntimeStateStore
from runtime.context_budget import (
    ContextBudget,
    SessionKey,
    estimate_tokens,
    fit_context,
    is_reset_command,
)


def _messages(count: int, chars: int = 400) -> list[dict]:
    return [
        {"role": "user" if index % 2 == 0 else "assistant",
         "content": f"msg-{index}:" + "x" * chars}
        for index in range(count)
    ]


@pytest.mark.parametrize("window", [16384, 32768])
def test_context_budget_fits_window(window):
    budget = ContextBudget.for_window(window)
    messages = _messages(300)
    tools = [
        {"type": "function", "function": {"name": f"tool_{index}", "description": "d" * 2000,
                                          "parameters": {"type": "object", "properties": {}}}}
        for index in range(20)
    ]
    fitted = fit_context(messages, budget=budget, system_prompt="system " * 2000, tools=tools)
    assert fitted.stats["within_budget"] is True
    assert fitted.stats["estimated_tokens"] <= window
    assert fitted.stats["dropped_messages"] > 0
    assert fitted.stats["dropped_tools"] > 0
    # 最新消息必须保留
    assert fitted.messages[-1]["content"] == messages[-1]["content"]


def test_32k_keeps_more_history_than_16k():
    messages = _messages(300)
    small = fit_context(messages, budget=ContextBudget.for_window(16384))
    large = fit_context(messages, budget=ContextBudget.for_window(32768))
    assert len(large.messages) > len(small.messages)


def test_compression_threshold_folds_old_messages():
    budget = ContextBudget.for_window(16384)
    fitted = fit_context(_messages(200), budget=budget)
    assert fitted.stats["compressed"] is True
    assert fitted.messages[0]["role"] == "system"
    assert "历史已压缩" in fitted.messages[0]["content"]


def test_tool_result_truncation():
    budget = ContextBudget.for_window(16384)
    huge = {"role": "tool", "tool_call_id": "c1", "name": "search",
            "content": "y" * 50000}
    fitted = fit_context([huge], budget=budget)
    assert fitted.stats["truncated_tool_results"] == 1
    assert fitted.messages[-1]["content"].endswith("[truncated]")
    assert len(fitted.messages[-1]["content"]) < 50000


def test_invalid_budget_rejected():
    with pytest.raises(ValueError):
        ContextBudget(total_tokens=4096, system_prompt_tokens=2048,
                      tool_schema_tokens=2048, output_reserve=2048)


def test_session_key_isolation_and_validation():
    key = SessionKey("rt-1", "wecom", "user-a", "dm:user-a")
    assert key.as_string() == "rt-1|wecom|user-a|dm:user-a"
    assert SessionKey.parse(key.as_string()) == key
    assert key.is_group() is False
    assert SessionKey("rt-1", "wecom", "user-a", "group:g1").is_group() is True
    with pytest.raises(ValueError):
        SessionKey("rt-1", "wecom", "user/a", "dm")

    private = SessionKey("rt-1", "wecom", "user-a", "dm:user-a")
    group = SessionKey("rt-1", "wecom", "user-a", "group:g1")
    assert private.as_string() != group.as_string()


def test_store_session_restore_and_reset(tmp_path):
    store = RuntimeStateStore(tmp_path)
    key = "rt-1|wecom|user-a|dm:user-a"
    store.append_session_turn(key, [{"role": "user", "content": "hi"}])
    store.append_session_turn(key, [{"role": "assistant", "content": "hello"}])
    assert [m["role"] for m in store.session_messages(key)] == ["user", "assistant"]

    store.reset_session(key)
    assert store.session_messages(key) == []
    record = store.get_session(key)
    assert record["reset_at"]

    # 隔离：另一个用户/群会话看不到同一历史
    assert store.session_messages("rt-1|wecom|user-b|dm:user-b") == []


def test_reset_command_detection():
    assert is_reset_command("/new") is True
    assert is_reset_command(" ／NEW ") is True
    assert is_reset_command("/reset") is True
    assert is_reset_command("please /new later") is False


def test_estimator_is_conservative():
    assert estimate_tokens("中文测试") >= 1
    assert estimate_tokens("a" * 100) > 30
