"""核实：Console JSON Schema 是否接受 tools.allowed=null（现网指引第 3 条的依据）。"""

from __future__ import annotations

import json
import sys

sys.path.insert(0, "/opt/data/projects/flash-agent/backend/flash-agent-backend/.worktrees/t_9208f9bd")

from shared.protocols.config_schema import (  # noqa: E402
    config_errors,
    default_runtime_config,
    schema_errors,
)


def main() -> int:
    body = default_runtime_config()
    body["tools"]["allowed"] = None
    print("allowed=null schema_errors:", json.dumps(schema_errors(body), ensure_ascii=False))
    print("allowed=null config_errors:", json.dumps(config_errors(body), ensure_ascii=False))

    empty = default_runtime_config()
    empty["tools"]["allowed"] = []
    print("allowed=[] schema_errors:", json.dumps(schema_errors(empty), ensure_ascii=False))

    omitted = default_runtime_config()
    print("omitted keys in tools:", sorted(omitted["tools"]))
    print("omitted schema_errors:", json.dumps(schema_errors(omitted), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
