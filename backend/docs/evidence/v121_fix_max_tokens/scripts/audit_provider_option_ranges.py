"""审计：Runtime 契约 Schema 与 Console Provider 选项 Schema 的**同名选项取值范围**差异。

本卡（t_c2b54645）的根因是同一语义（``max_tokens``）在两处各写一个字面量而漂移。
这个探针把「两处 schema 的共享键」逐一对比 min/max，输出差异清单，作为
「是否还有别的选项同样不一致」的核查证据。

不连数据库、只 import，可在任意 check out 上跑：

    python docs/evidence/v121_fix_max_tokens/scripts/audit_provider_option_ranges.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from console.api.schemas import PROVIDER_OPTIONS_JSON_SCHEMA  # noqa: E402
from shared.protocols.config_schema import RUNTIME_CONFIG_SCHEMA  # noqa: E402


def _bound(schema: dict, key: str) -> tuple:
    return (schema.get(key, {}).get("minimum"), schema.get(key, {}).get("maximum"))


def main() -> int:
    contract = RUNTIME_CONFIG_SCHEMA["properties"]["provider"]["properties"]
    option = PROVIDER_OPTIONS_JSON_SCHEMA["properties"]
    shared = sorted(set(contract) & set(option))
    print(f"runtime provider keys = {len(contract)}, console option keys = {len(option)}")
    print(f"shared keys ({len(shared)}): {shared}")
    mismatches = 0
    for key in shared:
        rc, oc = _bound(contract, key), _bound(option, key)
        mark = "SAME" if rc == oc else "DIFF"
        if rc != oc:
            mismatches += 1
        print(f"{mark:4} {key:24} runtime(min,max)={rc} console(min,max)={oc}")
    only_runtime = sorted(set(contract) - set(option))
    only_console = sorted(set(option) - set(contract))
    print(f"only in runtime schema: {only_runtime}")
    print(f"only in console options: {only_console}")
    print(f"mismatched shared keys = {mismatches}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
