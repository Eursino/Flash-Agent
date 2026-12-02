"""t_8f643fc8 后端契约探针：tools.local_exec anyOf 校验错误文案 + resolve 归一口径。

运行：cd backend/.worktrees/t_ad5ccbad && PYTHONPATH=. ../../.venv/bin/python <本脚本>
输出 JSON 到 stdout（FE 镜像对拍 golden）。
"""
import json
import sys

from console.services.config_service import validate_config_body
from shared.protocols.config_schema import (
    RUNTIME_CONFIG_SCHEMA,
    resolve_local_exec_settings,
)

# 值矩阵：旧 boolean / 历史脏字符串 / 新对象 / 非法形态
VALUES = [
    True, False,
    "true", "false", "0", "no", "off", "TRUE", " yes ", "1",
    1, 0, None, [], [True],
    {},
    {"enabled": True},
    {"enabled": False},
    {"enabled": True, "auto_approve": True},
    {"enabled": True, "auto_approve": False},
    {"enabled": False, "auto_approve": True},
    {"auto_approve": True},
    {"auto_approve": False},
    {"auto_approve": "true"},
    {"auto_approve": 1},
    {"enabled": "true", "auto_approve": True},
    {"enabled": None, "auto_approve": True},
    {"enabled": True, "auto_approve": True, "bogus": 1},
    {"enabled": 1},
]

def dump_value(v):
    """JSON 可序列化表达（None→null 保持）。"""
    return v

out = {"backend_commit": "c69d126", "cases": []}
for v in VALUES:
    body = {"tools": {"local_exec": v}}
    partial = validate_config_body(body, partial=True)
    settings = resolve_local_exec_settings(body)
    out["cases"].append({
        "value": dump_value(v),
        "partial_errors": partial.errors,
        "partial_valid": partial.valid,
        "resolved": {"enabled": settings.enabled, "auto_approve": settings.auto_approve},
    })

# resolve 边缘：缺键 / tools 非对象 / config 非对象 / None
edge = [
    ("missing_key", {"tools": {}}),
    ("tools_not_object", {"tools": "x"}),
    ("config_none", None),
    ("config_not_mapping", [1]),
    ("no_tools_key", {}),
]
out["resolve_edge"] = [
    {"name": name, "config": cfg,
     "resolved": {"enabled": s.enabled, "auto_approve": s.auto_approve}}
    for name, cfg in edge
    for s in [resolve_local_exec_settings(cfg)]
]

# 完整 body（partial=False）下对象形态是否被 config_errors 接受（runner/provider 补齐）
full = {
    "schema_version": "1.0",
    "runner": {"engine": "flash", "mode": "fast_tool", "max_model_calls": 2,
               "max_tool_rounds": 1, "timeout_seconds": 60},
    "provider": {"base_url": "http://mock-llm:8090/v1", "model": "mock-small"},
    "tools": {"local_exec": {"enabled": True, "auto_approve": True}},
}
full_out = validate_config_body(full, partial=False)
out["full_body_object_form"] = {"valid": full_out.valid, "errors": full_out.errors}

# schema 节点本体（FE 逐键镜像对拍）
out["local_exec_schema_node"] = RUNTIME_CONFIG_SCHEMA["properties"]["tools"]["properties"]["local_exec"]

json.dump(out, sys.stdout, ensure_ascii=False, indent=1)
print()