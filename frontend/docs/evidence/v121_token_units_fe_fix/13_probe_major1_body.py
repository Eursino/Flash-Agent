import sys, json
sys.path.insert(0, '.')
from shared.protocols.config_merge import canonical_json, body_sha256
from shared.protocols.config_schema import normalize_token_units

RAW_PROV = {"base_url": "https://mock.local/v1", "model": "mock-small",
            "max_tokens": "384K", "context_window": "1M"}
TARGET_RAW = "049208026b2b3f21a812e0198bbac19583f9510a69fba181197098c17deaaadc"
TARGET_NORM = "90f444bef944e0e63f91b57e5f19a9300dc2b6291f51c2fd33c2d44f632fc3dd"

candidates = {
    "provider_only": {"provider": dict(RAW_PROV)},
    "schema+provider": {"schema_version": "1.0", "provider": dict(RAW_PROV)},
}
for name, body in candidates.items():
    raw_sha = body_sha256(body)
    norm, errs = normalize_token_units(body)
    norm_sha = body_sha256(norm)
    print(f"== {name} ==")
    print("  raw_sha ", raw_sha, "MATCH_RAW" if raw_sha == TARGET_RAW else "")
    print("  norm_sha", norm_sha, "MATCH_NORM" if norm_sha == TARGET_NORM else "")
    print("  normalized_provider", json.dumps(norm.get("provider"), ensure_ascii=False, sort_keys=True))
    print("  canonical_raw", canonical_json(body))