"""真实后端 golden 探针 v3（t_9e1df41d 收尾）：对拍 t_9bd98757 @ 83b0db0（M-1/MINOR 修复后）。

与 be_golden.json/be_golden2.json（修复前）的差异：
- 非 ASCII 数字（²/全角/阿拉伯-印度数字）→ 单条中文 TokenUnitError（不再 500）
- >18 位纯数字串 / 换算后超 int64 → 「超出可表示范围」
- validate_partial 的 token 路径 type 英文错误被丢弃（MINOR-2，单条中文）
- env 收紧上限时默认值同步收紧（MINOR-3）
"""
import json
import os
import sys

BE = "/opt/data/projects/flash-agent/backend/flash-agent-backend/.worktrees/t_9bd98757"
sys.path.insert(0, BE)
os.chdir(BE)

from shared.protocols.providers import (  # noqa: E402
    parse_token_limit, TokenUnitError, max_output_tokens, max_input_tokens,
)
from shared.protocols import config_schema as cs  # noqa: E402
from console.services.config_service import validate_config_body  # noqa: E402

out = {"backend_commit": "83b0db0", "parse": [], "validate_partial": [], "normalize": [],
       "env": [], "defaults": []}

LONG = "9" * 4301
parse_inputs = [
    1024, "1M", "262k", "384K", "1.5M", "1m", "262K", "1024", " 262k ",
    0, -1024, "0", "0k", "1G", "abc", "-1k", "", "  ", 1.5, True, False,
    None, "1.5", "1024.0", "1e3", [1], {"a": 1},
    "999999999999999999999999k", "0.0000000000000000000000000001M",
    "1.0000000000000000001M", "123456789012345678901234567890k",
    # M-1 口径新增
    "²", "1²", "１２３", "١٢٣", "１２３k", LONG,
    "9223372036854775807",          # 19 位 → 超量级（位数守卫）
    "999999999999999999",           # 18 位 → 接受（< int64）
    "9007199254740992",             # 2^53 字符串
    9007199254740992,               # 2^53 number（double 精确）
    "9007199254740991k",            # = 9223372036854774784 ≤ int64 → 接受
    "9007199254740992k",            # = 9223372036854775808 > int64 → 超量级
    "999999999999999999k",          # 超量级
    "0.5k", "1.5k", "0.0009765625M", "0.0001k",
]
for v in parse_inputs:
    try:
        parsed = parse_token_limit(v)
        out["parse"].append({"input": v, "ok": True, "value": parsed, "value_str": str(parsed)})
    except TokenUnitError as e:
        out["parse"].append({"input": v, "ok": False, "error": str(e)})
    except Exception as e:  # 修复后不应出现；若出现即 M-1 未收敛
        out["parse"].append({"input": v, "ok": False, "unexpected_exception": f"{type(e).__name__}: {e}"})

for field, values in {
    "max_tokens": [0, -1, 1, 393216, 393217, "262k", "1M", "1G", "abc", 1.5, True, None,
                   [], {}, "²", LONG, "999999999999999999999999k", "9223372036854775807",
                   "9007199254740992k", 9007199254740992],
    "context_window": [2047, 2048, 1048576, 1048577, "1M", "262k", "1G", 0, True, "²", LONG],
}.items():
    for v in values:
        r = validate_config_body({"provider": {field: v}}, partial=True)
        out["validate_partial"].append({
            "field": field, "input": v, "valid": r.valid, "errors": r.errors,
        })

for cw, mt in [("262k", "1M"), ("1M", "262k"), (None, "1G"), ("abc", None),
               (32768, 1024), ("262k", None), ("²", "1²"), (LONG, None),
               ("999999999999999999999999k", "9007199254740992k")]:
    provider = {}
    if cw is not None:
        provider["context_window"] = cw
    if mt is not None:
        provider["max_tokens"] = mt
    normalized, errs = cs.normalize_token_units({"provider": provider})
    out["normalize"].append({
        "input": provider, "normalized_provider": normalized["provider"], "errors": errs,
    })

# MINOR-3：env 收紧上限 → 默认值同步收紧（default_runtime_config + validate_provider_options）
from console.services import resource_service as rs  # noqa: E402
for env in [{}, {"FA_CONFIG_MAX_OUTPUT_TOKENS": "512"}, {"FA_CONFIG_MAX_OUTPUT_TOKENS": "1"},
            {"FA_CONFIG_MAX_INPUT_TOKENS": "4096"}, {"FA_CONFIG_MAX_INPUT_TOKENS": "1024"}]:
    for k in ("FA_CONFIG_MAX_OUTPUT_TOKENS", "FA_CONFIG_MAX_INPUT_TOKENS"):
        os.environ.pop(k, None)
    os.environ.update(env)
    out["defaults"].append({
        "env": env,
        "default_runtime_max_tokens": cs.default_runtime_config()["provider"]["max_tokens"],
        "preset_defaults": rs.validate_provider_options(
            None, base_url="https://mock.local/v1", model_id="mock-small",
            provider_kind="openai_compatible", options={},
        ),
    })
for k in ("FA_CONFIG_MAX_OUTPUT_TOKENS", "FA_CONFIG_MAX_INPUT_TOKENS"):
    os.environ.pop(k, None)

print(json.dumps(out, ensure_ascii=False, indent=1, default=str))