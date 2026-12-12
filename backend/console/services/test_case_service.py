"""TEST-004 预置用例的 Console 侧装配（预填参数 / 结果回填）。

刻意**不改** ``test_service`` 的既有签名（多卡并行时那是冲突热点）：用例快照与断言
结论直接写进本 Job 的 ``request_json`` / ``result_json``，读取侧（测试详情、报告导出）
不需要任何新表或迁移。

约定：

- ``request_json.case_id`` + ``request_json.case``：发起时固化的用例快照 —— 之后用例库
  改版也不会改变历史 Job 的「当时在验什么」；
- ``result_json.case``：Runtime 回传的断言明细（含 ``case_passed`` 与底层 ``run_state``）。
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy.orm import Session

from console.api.errors import ApiError
from console.db.models import TestRun
from shared.protocols import test_cases as cases_proto

#: 用例里允许调用方覆盖的通用请求字段（断言/场景不可被覆盖）。
OVERRIDABLE_FIELDS: tuple[str, ...] = (
    "level",
    "mode",
    "prompt",
    "tool_policy",
    "timeout_seconds",
    "tools",
)


def require_case(case_id: str) -> dict[str, Any]:
    case = cases_proto.get_case(case_id)
    if case is None:
        raise ApiError(
            400,
            "INVALID_TEST_CASE",
            f"预置用例不存在: {case_id}",
            details={"available": [item["id"] for item in cases_proto.PRESET_CASES]},
        )
    return case


def prefill(case: dict[str, Any], *, provided: set[str], payload: dict[str, Any]) -> dict[str, Any]:
    """按用例预填请求参数：调用方显式给了的字段优先，其余用用例内置值。

    ``level`` 由用例决定（一条「错误 JSON」用例不能被当成 L1 健康检查跑），显式给成
    别的等级直接 400，避免「用例结论」与「等级」错配。
    """
    defaults = cases_proto.prefilled_request(case)
    resolved: dict[str, Any] = {}
    for field in OVERRIDABLE_FIELDS:
        if field in provided and payload.get(field) is not None:
            resolved[field] = payload[field]
        else:
            resolved[field] = defaults.get(field)
    if resolved["level"] != case["level"]:
        raise ApiError(
            400,
            "CASE_LEVEL_MISMATCH",
            f"用例 {case['id']} 的等级固定为 {case['level']}，不能改成 {resolved['level']}",
        )
    resolved["case_id"] = case["id"]
    resolved["case"] = case
    return resolved


def attach_case_request(db: Session, run: TestRun, case: dict[str, Any]) -> None:
    """把用例快照固化进 ``request_json``（发起时调用，幂等）。

    快照字段集合由 ``shared.protocols.test_cases.CASE_SNAPSHOT_FIELDS`` 单点定义：
    Runtime 用例执行器会消费**全部**语义字段（``context`` / ``runner_overrides`` /
    ``scenario`` …），这里手写白名单会漏字段 —— 漏一个就让真实下发路径上的用例永远
    判红（BLOCKER-1）。因此这里不再维护第二份白名单，直接取协议里的快照。
    """
    request = _load(run.request_json)
    request["case_id"] = case.get("id")
    request["case"] = cases_proto.case_snapshot(case)
    run.request_json = json.dumps(request, ensure_ascii=False)
    db.add(run)
    db.flush()


def attach_case_result(db: Session, run: TestRun, payload: dict[str, Any]) -> None:
    """Runtime 回报里的用例断言明细写进 ``result_json.case``（非用例 Job 直接跳过）。"""
    detail = payload.get("case")
    if not isinstance(detail, dict) or not detail.get("id"):
        return
    result = _load(run.result_json)
    # 只收结构化字段：断言明细里没有用户内容（answer/actual 由 Runtime 负责不含正文）。
    result["case"] = _sanitize_case_detail(detail)
    run.result_json = json.dumps(result, ensure_ascii=False)
    db.add(run)
    db.flush()


def _sanitize_case_detail(detail: dict[str, Any]) -> dict[str, Any]:
    """白名单字段 + 断言只留 ``name/ok``，杜绝把模型输出正文写进 Job 结果。"""
    expectations = []
    for item in detail.get("expectations") or []:
        if isinstance(item, dict) and item.get("name"):
            expectations.append({"name": str(item["name"]), "ok": bool(item.get("ok"))})
    context = detail.get("context") if isinstance(detail.get("context"), dict) else {}
    stats = context.get("stats") if isinstance(context.get("stats"), dict) else {}
    return {
        "id": detail.get("id"),
        "name": detail.get("name"),
        "requirement": detail.get("requirement"),
        "scenario": detail.get("scenario"),
        "level": detail.get("level"),
        "mode": detail.get("mode"),
        "tool_backend": detail.get("tool_backend"),
        "tool_source": detail.get("tool_source"),
        # MAJOR-3：用例工具因授权口径未下发时，原因必须随结果落库（报告要能解释判红）
        "blocked_tools": [
            {"name": str(item.get("name")), "reason": str(item.get("reason"))}
            for item in detail.get("blocked_tools") or []
            if isinstance(item, dict) and item.get("name")
        ][:32],
        "engine_version": detail.get("engine_version"),
        "runtime_version": detail.get("runtime_version"),
        "run_state": detail.get("run_state"),
        "stop_reason": detail.get("stop_reason"),
        "case_passed": detail.get("case_passed"),
        "assertions_total": detail.get("assertions_total"),
        "assertions_passed": detail.get("assertions_passed"),
        "tools_used": [str(name) for name in detail.get("tools_used") or []][:32],
        "expectations": expectations,
        "context": {
            "dropped_messages": stats.get("dropped_messages"),
            "system_prompt_truncated": stats.get("system_prompt_truncated"),
            "compressed": stats.get("compressed"),
            "within_budget": stats.get("within_budget"),
            "latest_message_kept": context.get("latest_message_kept"),
        }
        if context
        else None,
    }


def _load(raw: str | None) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
        return value if isinstance(value, dict) else {}
    except ValueError:
        return {}


__all__ = [
    "OVERRIDABLE_FIELDS",
    "attach_case_request",
    "attach_case_result",
    "prefill",
    "require_case",
]
