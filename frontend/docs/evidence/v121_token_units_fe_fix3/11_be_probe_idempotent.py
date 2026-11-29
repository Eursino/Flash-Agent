# t_a27c4c9f MINOR-3 后端对拍探针：normalize/parse 幂等口径 + 逐字文案 + sha 锁定
# 参照：backend 83b0db0（独立 worktree，只读）。运行：PYTHONPATH=<be_wt> .venv/bin/python 本脚本
import json
import os
import sys

from shared.protocols.providers import (
    MAX_TOKEN_VALUE, TokenUnitError, coerce_token_limit, parse_token_limit,
)
from shared.protocols.config_schema import (
    RUNTIME_CONFIG_SCHEMA, config_errors, normalize_token_units, sync_token_bounds,
)
from shared.protocols.config_merge import body_sha256, canonical_json

out = {"backend_ref": "83b0db0", "env_bounds": {
    "FA_CONFIG_MAX_INPUT_TOKENS": os.environ.get("FA_CONFIG_MAX_INPUT_TOKENS"),
    "FA_CONFIG_MAX_OUTPUT_TOKENS": os.environ.get("FA_CONFIG_MAX_OUTPUT_TOKENS"),
}}

P = {"base_url": "https://mock.local/v1", "model": "mock-small"}
BODIES = {
    # Python int 即 FE BigInt/number 已归一态的镜像（Python int 任意精度）
    "INT_BIG": {"provider": {**P, "max_tokens": 111111111111111111, "context_window": 999999999999999999}},
    "INT_SMALL": {"provider": {**P, "max_tokens": 393216, "context_window": 1048576}},
    "STR_UNIT": {"provider": {**P, "max_tokens": "384K", "context_window": "1M"}},
    "STR_DIGIT": {"provider": {**P, "max_tokens": "262144", "context_window": "1048576"}},
    "STR_BIG": {"provider": {**P, "max_tokens": "111111111111111111", "context_window": "999999999999999999"}},
}

# 1) 四态二次/三次归一幂等（判定 + 值 + 错误清单）
idem = {}
for name, body in BODIES.items():
    n1, e1 = normalize_token_units(body)
    n2, e2 = normalize_token_units(n1)
    n3, e3 = normalize_token_units(n2)
    idem[name] = {
        "errors_pass1": e1, "errors_pass2": e2, "errors_pass3": e3,
        "values_stable": n1 == n2 == n3,
        "input_untouched": body == BODIES[name],
        "normalized_max_tokens_type": type(n1["provider"]["max_tokens"]).__name__,
        "normalized_max_tokens": n1["provider"]["max_tokens"],
        "normalized_context_window": n1["provider"]["context_window"],
    }
out["idempotency"] = idem

# 2) parse_token_limit 对 int 原样返回（幂等内核口径）+ int64 边界文案
parse_checks = {}
for label, v in [("int_small", 393216), ("int_big", 111111111111111111),
                 ("int_max_safe", 9007199254740991), ("int_i64_max", MAX_TOKEN_VALUE)]:
    parse_checks[label] = {"input": v, "output": parse_token_limit(v), "identical": parse_token_limit(v) == v}
try:
    parse_token_limit(MAX_TOKEN_VALUE + 1)
    parse_checks["int_i64_overflow"] = "NO_ERROR(unexpected)"
except TokenUnitError as exc:
    parse_checks["int_i64_overflow"] = {"input": MAX_TOKEN_VALUE + 1, "error": str(exc)}
parse_checks["coerce_int"] = coerce_token_limit(111111111111111111, 0)
parse_checks["bool_reject"] = None
try:
    parse_token_limit(True)
except TokenUnitError as exc:
    parse_checks["bool_reject"] = str(exc)
out["parse_int_semantics"] = parse_checks

# 3) 已归一 int body 的校验文案（partial=True 镜像 :validate；config_errors 全量口径）
sync_token_bounds()
provider = RUNTIME_CONFIG_SCHEMA["properties"]["provider"]["properties"]
out["bounds_used"] = {"max_tokens_maximum": provider["max_tokens"]["maximum"],
                      "context_window_maximum": provider["context_window"]["maximum"]}
try:
    from console.services.config_service import validate_config_body
    real_partial = True
except Exception as exc:  # DB/env 依赖不可用时记录并回退 shared 重建
    real_partial = False
    out["partial_import_error"] = f"{type(exc).__name__}: {exc}"
out["real_validate_config_body_import"] = real_partial

int_big = BODIES["INT_BIG"]
if real_partial:
    oc = validate_config_body(int_big, partial=True)
    out["validate_partial_int_big"] = {"valid": oc.valid, "errors": list(oc.errors)}
    oc2 = validate_config_body(normalize_token_units(int_big)[0], partial=True)
    out["validate_partial_int_big_renormalized"] = {"valid": oc2.valid, "errors": list(oc2.errors)}
out["config_errors_int_big"] = config_errors(int_big)
out["config_errors_str_big_normalized"] = config_errors(normalize_token_units(BODIES["STR_BIG"])[0])

# 4) sha 锁定（归一后 canonical + sha256）
shas = {}
for name in ["STR_UNIT", "STR_DIGIT", "STR_BIG", "INT_BIG", "INT_SMALL"]:
    n, _ = normalize_token_units(BODIES[name])
    shas[name] = {"canonical": canonical_json(n), "sha256": body_sha256(n)}
out["sha"] = shas

# 5) publish 值未变判定（镜像 if inlined != body:）
n_int_big, _ = normalize_token_units(int_big)
out["publish_no_change_int_big"] = (n_int_big == int_big)

print(json.dumps(out, ensure_ascii=False, indent=1))