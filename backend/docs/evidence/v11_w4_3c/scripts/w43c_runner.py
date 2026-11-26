"""W4-3c 证据 runner：在指定代码树里执行一次「含 % 的 DSN」迁移，输出 JSON 结论。

用法（由 probe_evidence.py 以子进程方式调用，隔离 sys.path / 模块缓存）：
    python w43c_runner.py <tree> drill     <dsn>
    python w43c_runner.py <tree> harness   <dsn>

只输出一行 JSON；异常只记类型名与「异常文本是否含口令」布尔值，不回显原文。
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from urllib.parse import quote


def _load(tree: Path, name: str):
    path = tree / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"w43c_ev_{name}", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def main() -> int:
    tree = Path(sys.argv[1]).resolve()
    mode = sys.argv[2]
    dsn = sys.argv[3]
    password = sys.argv[4] if len(sys.argv) > 4 else ""
    schema = sys.argv[5] if len(sys.argv) > 5 else ""
    result: dict[str, object] = {"tree": str(tree), "mode": mode, "ok": False}
    sys.path.insert(0, str(tree))
    try:
        if mode == "drill":
            _load(tree, "backup_restore_drill").alembic_upgrade(dsn)
        elif mode == "harness":
            from tests.e2e.harness import ConsoleHarness  # noqa: PLC0415

            harness = ConsoleHarness(Path("/tmp/w43c-harness-unused"))
            harness.schema = schema
            harness.migrate()
        else:  # pragma: no cover
            raise SystemExit(f"unknown mode {mode}")
        result["ok"] = True
    except Exception as exc:  # noqa: BLE001 - 证据探针，异常即结论
        text = str(exc)
        result["error_type"] = type(exc).__name__
        result["error_contains_password"] = bool(password) and password in text
        result["error_contains_encoded_password"] = bool(password) and (
            quote(password, safe="") in text
        )
        result["error_is_interpolation"] = "invalid interpolation syntax" in text
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
