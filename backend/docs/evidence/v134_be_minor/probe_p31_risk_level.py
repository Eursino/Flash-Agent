"""v1.3.4 / P3-1 证伪探针：审批风险级是否以 Runtime 判定为权威源（不降级）。

用法（在任一棵树下执行，``PYTHONPATH`` 指向被测树根）：

    PYTHONPATH=<基线 worktree f8b7aa3> python docs/evidence/v134_be_minor/probe_p31_risk_level.py before
    PYTHONPATH=<本 worktree>          python docs/evidence/v134_be_minor/probe_p31_risk_level.py after

基线（v1.3.3）现象：历史审批单 / 工具项缺 ``risk_level`` 时，卡片回执按
``business_write`` 展示（P3-1：「privileged 被降级显示为业务写」）；且审批契约
``ChannelApprovalOut`` 没有 ``risk_level`` 字段（前端类型无从对齐）。

after 断言：
- 审批单缺顶层 risk_level → 按待执行调用取最高档（privileged）；
- 工具项也缺 → fail-closed privileged（绝不 business_write）；
- 卡片「风险级」与回执文案都显示 privileged / 高危；
- 审批契约声明 risk_level，且 privileged 原样透传。
"""

from __future__ import annotations

import json
import sys

problems: list[str] = []


def main(tag: str) -> int:
    from runtime.channels.wecom import approval_notice, approval_payload, build_approval_card

    legacy = {
        "id": "legacy-a-1",
        "status": "pending",
        "text": "执行本地高危命令",
        # 历史数据：顶层与工具项都没有 risk_level
        "pending_tool_calls": [
            {"call_id": "c-1", "name": "local_exec", "arguments": {"command": "x"}},
        ],
    }
    payload = approval_payload(legacy)
    card = build_approval_card(legacy, task_id="legacy-a-1", ttl_seconds=900)
    card_risk = [
        entry["value"] for entry in card["horizontal_content_list"] if entry["keyname"] == "风险级"
    ]
    notice = approval_notice(legacy)
    notice_line = next(
        (line for line in notice.splitlines() if "待执行工具" in line), ""
    )

    saved = {"id": "stored-a-1", "status": "pending", "risk_level": "privileged",
             "pending_tool_calls": [{"name": "local_exec", "risk_level": "privileged"}]}
    stored_payload = approval_payload(saved)

    from console.api.schemas import ChannelApprovalOut

    props = ChannelApprovalOut.model_json_schema()["properties"]
    schema_has_risk = "risk_level" in props
    tools_has_risk = "pending_tool_calls" in props
    model_dump = ChannelApprovalOut.model_validate(saved).model_dump()

    print(f"=== probe tag={tag} module={sys.modules['runtime.channels.wecom'].__file__} ===")
    print(f"  payload(legacy).risk_level       = {payload['risk_level']!r}")
    print(f"  card.风险级                       = {card_risk}")
    print(f"  notice 待执行工具行               = {notice_line!r}")
    print(f"  payload(stored privileged)       = {stored_payload['risk_level']!r}")
    print(f"  contract has risk_level          = {schema_has_risk}")
    print(f"  contract has pending_tool_calls  = {tools_has_risk}")
    print(f"  response_model privileged dump    = {model_dump.get('risk_level')!r}")

    if tag == "after":
        if payload["risk_level"] != "privileged":
            problems.append("历史审批单未按待执行调用回填 privileged")
        if card_risk != ["privileged"]:
            problems.append(f"审批卡片风险级降级：{card_risk}")
        if "privileged" not in notice_line or "高危" not in notice_line:
            problems.append(f"回执文案降级：{notice_line!r}")
        if stored_payload["risk_level"] != "privileged":
            problems.append("落库 privileged 未原样透传")
        if not (schema_has_risk and tools_has_risk):
            problems.append("审批契约未声明 risk_level / pending_tool_calls")
        if model_dump.get("risk_level") != "privileged":
            problems.append("response_model 剥掉了 risk_level")
        if problems:
            print("  AFTER 结论：FAIL")
            for item in problems:
                print(f"    - {item}")
            return 1
        print("  AFTER 结论：PASS（权威源一致，无降级）")
        return 0

    downgraded = payload["risk_level"] != "privileged" or card_risk != ["privileged"]
    print(f"  BEFORE 结论：{'P3-1 可复现（降级 + 契约缺字段）' if downgraded and not schema_has_risk else '未复现'}")
    return 0 if downgraded and not schema_has_risk else 1


if __name__ == "__main__":
    tag = sys.argv[1] if len(sys.argv) > 1 else "after"
    raise SystemExit(main(tag))
