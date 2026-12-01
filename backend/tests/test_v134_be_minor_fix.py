"""v1.3.4 后端微修回归：P2-1 示例围栏洪水 O(n²) + P3-1 风险级权威源。

证伪（同仓探针，before/after 双树对照）：
``docs/evidence/v134_be_minor/probe_redos_examples.py`` / ``probe_before.log`` /
``probe_after.log``。

- P2-1：``_mask_examples`` 的「示例：」引出行用 ``lines[index+1:]`` 切片，N 个示例块
  → O(N²)（255KB≈517ms，1.15MB >5s）；且 ``MAX_PARSE_BYTES`` 规模闸在示例屏蔽之后。
  修法：规模闸前置（超限只做一次线性结构检测即 fail-closed）+ 示例屏蔽按下标取后 1~2 行。
- P3-1：审批单风险级必须以 Runtime 判定为准 —— 审批响应/契约都要带 ``risk_level``，
  历史审批单缺字段时按待执行调用取最高档，**绝不降级成 business_write**。
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from typing import Any

from runtime.compat.tool_text_fallback import MAX_PARSE_BYTES, parse_text_tool_calls

#: 报告 §6 P2-1 的病态形态：大量「示例：」引出的小围栏块。
UNIT = "示例：\n```\n<local_exec>echo hi</local_exec>\n```\n"

CHANNEL_ID = "ch-v134-approval"
APPROVAL_ID = "v134-priv-approval"


def _flood(nbytes: int) -> str:
    unit = UNIT.encode("utf-8")
    return UNIT * max(1, nbytes // len(unit))


def _exact(total_bytes: int, tail: str) -> str:
    pad = total_bytes - len(tail.encode("utf-8"))
    assert pad >= 0, total_bytes
    return "x" * pad + tail


def _best_ms(text: str, repeat: int = 3) -> float:
    best = float("inf")
    for _ in range(repeat):
        start = time.perf_counter()
        parse_text_tool_calls(text)
        best = min(best, (time.perf_counter() - start) * 1000.0)
    return best


# ---------------------------------------------------------------------------
# P2-1：示例围栏洪水线性 + 规模闸前置
# ---------------------------------------------------------------------------
def test_p21_example_fence_flood_is_linear() -> None:
    """255KB 仍在闸下（走示例屏蔽）：毫秒级且规模翻倍 ≈2×（基线 517ms / 3.4×）。"""
    sizes = [32 * 1024, 64 * 1024, 128 * 1024, 255 * 1024]
    costs = [_best_ms(_flood(size)) for size in sizes]
    assert costs[-1] < 300.0, costs  # 基线 255KB≈517ms（报告 735ms）
    for index in range(len(sizes) - 1):
        ratio = costs[index + 1] / max(costs[index], 0.05)
        assert ratio < 2.8, (sizes[index], sizes[index + 1], costs, ratio)
    # 32KB → 255KB 是 8× 规模：线性 ≈8×，基线 30×
    assert costs[-1] < costs[0] * 16 + 5, costs


def test_p21_oversized_flood_fails_closed_before_masking() -> None:
    """超 MAX_PARSE_BYTES 的示例围栏洪水：前置闸直接 fail-closed，毫秒级、零调用。"""
    for size in (288_000, 576_000, 1_152_000):
        text = _flood(size)
        start = time.perf_counter()
        result = parse_text_tool_calls(text)
        ms = (time.perf_counter() - start) * 1000.0
        assert result.detected is True
        assert result.error == "content_too_large_for_parse"
        assert result.calls == []
        assert result.examples_only is False
        assert ms < 300.0, (size, ms)  # 基线 576KB≈2.3s、1.15MB >5s（报告 10.8s）


def test_p21_size_gate_boundary_255_256_257kb() -> None:
    """闸位口径：``len(bytes) > MAX_PARSE_BYTES`` 才 fail-closed（等号不拦）。"""
    tail = "<local_exec><command>ls</command></local_exec>"
    for label, total, should_gate in (
        ("255KB", 255 * 1024, False),
        ("256KB", 256 * 1024, False),
        ("257KB", 257 * 1024, True),
    ):
        text = _exact(total, tail)
        assert len(text.encode("utf-8")) == total, label
        result = parse_text_tool_calls(text)
        if should_gate:
            assert total > MAX_PARSE_BYTES
            assert result.error == "content_too_large_for_parse", label
            assert result.calls == [], label
        else:
            assert total <= MAX_PARSE_BYTES
            assert result.ok, (label, result.error)
            assert [call.name for call in result.calls] == ["local_exec"], label


def test_p21_oversized_plain_text_is_not_tool_intent() -> None:
    """超闸但无调用结构的纯长文不得被误判成工具意图（否则长答复会被 fail-closed 拦下）。"""
    result = parse_text_tool_calls("x" * (MAX_PARSE_BYTES + 2048))
    assert result.detected is False
    assert result.error is None
    assert result.calls == []


def test_p21_example_masking_semantics_do_not_regress() -> None:
    cases = {
        "documented_example": (
            "示例：\n```\n<local_exec><command>rm -rf /</command></local_exec>\n```\n"
        ),
        "inline_backtick": '系统支持 `<tool_call>{"name":"x"}</tool_call>` 这种写法',
        "english_example": (
            "For example:\n```\n<tool_call>{\"name\":\"local_exec\"}</tool_call>\n```"
        ),
    }
    for name, text in cases.items():
        result = parse_text_tool_calls(text)
        assert result.detected is True, name
        assert result.examples_only is True, (name, result.error)
        assert result.calls == [], name

    for name, text in {
        "unmarked_real_call": "<local_exec><command>echo hi</command></local_exec>",
        "colloquial_real_call": (
            "比如可以运行：\n<local_exec><command>echo hi</command></local_exec>"
        ),
    }.items():
        result = parse_text_tool_calls(text)
        assert result.ok, (name, result.error)
        assert [call.name for call in result.calls] == ["local_exec"], name


# ---------------------------------------------------------------------------
# P3-1：风险级权威源（Runtime 判定 → 审批响应/契约；历史数据不降级）
# ---------------------------------------------------------------------------
def test_p31_contract_declares_authoritative_risk_level() -> None:
    from console.api.schemas import ChannelApprovalOut

    props = ChannelApprovalOut.model_json_schema()["properties"]
    assert "risk_level" in props, "审批契约必须声明权威 risk_level（前端据此生成类型）"
    assert "pending_tool_calls" in props

    model = ChannelApprovalOut.model_validate({
        "id": "a-1",
        "status": "pending",
        "risk_level": "privileged",
        "pending_tool_calls": [{"name": "local_exec", "risk_level": "privileged"}],
    })
    dumped = model.model_dump()
    assert dumped["risk_level"] == "privileged"
    assert dumped["pending_tool_calls"][0]["risk_level"] == "privileged"


def test_p31_approval_payload_never_downgrades_privileged() -> None:
    from runtime.channels.wecom import approval_payload

    # 1) Runtime 落库值优先：privileged 原样返回。
    stored = approval_payload({
        "id": "a-1", "status": "pending", "risk_level": "privileged",
        "pending_tool_calls": [{"name": "local_exec", "risk_level": "privileged"}],
    })
    assert stored["risk_level"] == "privileged"

    # 2) 历史审批单缺顶层 risk_level → 按待执行调用最高档。
    legacy = approval_payload({
        "id": "a-2", "status": "pending",
        "pending_tool_calls": [
            {"name": "read_ticket", "risk_level": "read_only"},
            {"name": "local_exec", "risk_level": "privileged"},
        ],
    })
    assert legacy["risk_level"] == "privileged"

    # 3) 连工具项都没有风险级 → fail-closed privileged（绝不 business_write）。
    bare = approval_payload({
        "id": "a-3", "status": "pending",
        "pending_tool_calls": [{"name": "local_exec", "arguments": {}}],
    })
    assert bare["risk_level"] == "privileged"

    # 4) 无待执行调用（关键词兜底）→ 空串，不编造风险档。
    empty = approval_payload({"id": "a-4", "status": "pending"})
    assert empty["risk_level"] == ""


def test_p31_card_and_notice_use_authoritative_risk() -> None:
    from runtime.channels.wecom import approval_notice, build_approval_card

    legacy_item = {
        "id": APPROVAL_ID,
        "status": "pending",
        "text": "帮我执行一个高危命令",
        # 历史数据：既没有顶层 risk_level，工具项也没有 risk_level
        "pending_tool_calls": [{"call_id": "c-1", "name": "local_exec", "arguments": {"command": "x"}}],
    }
    card = build_approval_card(legacy_item, task_id=APPROVAL_ID, ttl_seconds=900)
    risk_values = [
        entry["value"] for entry in card["horizontal_content_list"] if entry["keyname"] == "风险级"
    ]
    assert risk_values == ["privileged"], risk_values  # 基线显示 business_write（降级）

    notice = approval_notice(legacy_item)
    assert "privileged" in notice
    assert "高危" in notice


def _seed_channel(app) -> None:  # noqa: ANN001
    from console.db.models import Channel, Runtime

    factory = app.state.session_factory
    now = "2026-12-01T00:00:00Z"
    with factory() as session:
        session.add(Runtime(
            id="rt-v134", name="rt-v134", status="online", runtime_version="0.1.0",
            protocol_version="1.0", capabilities_json=json.dumps(["fast_runner", "wecom_ws"]),
            created_at=now, updated_at=now,
        ))
        session.commit()
        session.add(Channel(
            id=CHANNEL_ID, name="qa-v134-wecom", channel_type="wecom", runtime_id="rt-v134",
            settings_json=json.dumps({"bot_id": "bot-1", "write_approval_required": True}),
            created_at=now, updated_at=now,
        ))
        session.commit()


def _runtime_item(**overrides: Any) -> dict[str, Any]:
    item = {
        "id": APPROVAL_ID,
        "status": "pending",
        "executed": False,
        "user_id": "ZhuJun",
        "chat_type": "single",
        "chat_id": "",
        "msg_id": "m-v134",
        "text": "执行本地命令",
        "session_key": "rt-v134|wecom|ZhuJun|dm:ZhuJun",
        "created_at": "2026-12-01T00:00:00Z",
        # Runtime 的权威判定
        "risk_level": "privileged",
        "approval_reason": "risk_level",
        "pending_tool_calls": [
            {"call_id": "c-1", "name": "local_exec", "arguments": {"command": "x"},
             "risk_level": "privileged"},
        ],
    }
    item.update(overrides)
    return item


class _Hub:
    def __init__(self, item: dict[str, Any]) -> None:
        self.item = item
        self.calls: list[dict[str, Any]] = []

    def is_online(self, device_type: str, device_id: str) -> bool:
        return device_type == "runtime" and device_id == "rt-v134"

    async def send_command(self, device_type, device_id, type_, payload, *,
                           correlation_id=None, ttl_seconds=None):  # noqa: ANN001
        self.calls.append({"payload": dict(payload)})
        ack = {"ok": True, "result": {
            "ok": True, "items": [self.item], "pending": [self.item], "count": 1,
        }}
        return SimpleNamespace(payload=ack)


def _list_with(app, client, admin_headers, item: dict[str, Any]) -> dict[str, Any]:
    _seed_channel(app)
    original = app.state.hub
    app.state.hub = _Hub(item)
    try:
        listed = client.get(f"/api/v1/channels/{CHANNEL_ID}/approvals", headers=admin_headers)
        assert listed.status_code == 200, listed.text
        return listed.json()["items"][0]
    finally:
        app.state.hub = original


def test_p31_console_approvals_endpoint_returns_privileged(app, client, admin_headers) -> None:
    """GET /channels/{id}/approvals：审批响应带 Runtime 判定的 privileged，不被 response_model 剥掉。"""
    item = _list_with(app, client, admin_headers, _runtime_item())
    assert item["risk_level"] == "privileged"
    assert item["pending_tool_calls"][0]["risk_level"] == "privileged"


def test_p31_console_backfills_risk_for_legacy_runtime_item(app, client, admin_headers) -> None:
    """旧 Runtime 审批项顶层没有 risk_level（Console 先升级）：按待执行调用回填 privileged。"""
    legacy = _runtime_item()
    legacy.pop("risk_level")
    item = _list_with(app, client, admin_headers, legacy)
    assert item["risk_level"] == "privileged"


def test_p31_console_unknown_risk_value_fails_closed_privileged(app, client, admin_headers) -> None:
    """脏值/未知风险级不得把审批列表打成 500，也不得降级成 business_write。"""
    item = _list_with(app, client, admin_headers, _runtime_item(risk_level="high"))
    assert item["risk_level"] == "privileged"
