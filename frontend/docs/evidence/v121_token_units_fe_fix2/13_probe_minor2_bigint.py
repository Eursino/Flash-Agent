"""t_5743161e MINOR-2 探针：>2^53（18 位）token 值归一 —— 真实后端 83b0db0 地面真值。

在 backend worktree（.worktrees/t_e455f06a_be @ 83b0db0）根目录运行：
    python3 <本文件绝对路径>
输出：raw/归一后/Number 舍入后 三种口径的 canonical_json + body_sha256，
以及 validate_config_body 对 >2^53 精确值的范围错误文案（pyRepr 精确数字）。
"""
import sys, json
sys.path.insert(0, '.')
from shared.protocols.config_merge import canonical_json, body_sha256
from shared.protocols.config_schema import (
    normalize_token_units, iter_schema_errors, RUNTIME_CONFIG_SCHEMA,
)

BIG_PROV = {"base_url": "https://mock.local/v1", "model": "mock-small",
            "max_tokens": "111111111111111111", "context_window": "999999999999999999"}
BIG_BODY = {"provider": dict(BIG_PROV)}
# 基线 FE（Number 中间态）会舍入成的值：
ROUNDED_BODY = {"provider": {**BIG_PROV, "max_tokens": 111111111111111100,
                             "context_window": 1000000000000000000}}
# update_version PATCH 场景（max_tokens 换 18 位值，context_window 保持 1M 归一值）
PATCH_BODY = {"provider": {**BIG_PROV, "max_tokens": "999999999999999999",
                           "context_window": "1M"}}

for name, body in [("big_create", BIG_BODY), ("big_patch", PATCH_BODY)]:
    norm, errs = normalize_token_units(body)
    print(f"== {name} ==")
    print("  raw_sha      ", body_sha256(body))
    print("  norm_sha     ", body_sha256(norm))
    print("  canonical_norm", canonical_json(norm))
    print("  errors       ", errs)
    print("  py_types     ", {k: type(v).__name__ for k, v in norm["provider"].items()})

print("== rounded (基线 FE Number 中间态口径) ==")
print("  rounded_sha  ", body_sha256(ROUNDED_BODY))
print("  canonical    ", canonical_json(ROUNDED_BODY))

norm, _ = normalize_token_units(BIG_BODY)
errs = list(iter_schema_errors(RUNTIME_CONFIG_SCHEMA, norm))
print("== schema errors on normalized big body (range 文案地面真值) ==")
for path, message in errs:
    if 'greater than' in message or 'maximum' in message:
        print("  err   ", '/'.join(str(p) for p in path), ':', message)

# MINOR-1 复核：publish 归一 sha（384K/1M → 90f444…，与前卡探针一致）
RAW_BODY = {"provider": {"base_url": "https://mock.local/v1", "model": "mock-small",
                         "max_tokens": "384K", "context_window": "1M"}}
n2, _ = normalize_token_units(RAW_BODY)
print("== publish normalize (384K/1M) ==")
print("  raw_sha ", body_sha256(RAW_BODY))
print("  norm_sha", body_sha256(n2))