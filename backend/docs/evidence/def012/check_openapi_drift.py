"""DEF-012 核对项：live OpenAPI 与导出契约的 paths 差异定位。

用法：.venv/bin/python docs/evidence/def012/check_openapi_drift.py <contract.json>

做三件事：
1. 按 scripts/export_openapi.py 同款方式构建 app，取 app.openapi()（= 启动后
   /openapi.json 的内容，uvicorn 的 openapi_url 直接返回同一份 spec）；
2. 与给定契约文件的 paths 集合做双向差集；
3. 对同名 path 比较 operations（方法集合），列出方法级漂移。

结果同时打印到 stdout，供重定向落盘为证据。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]

sys.path.insert(0, str(ROOT))

from console.config import Settings  # noqa: E402
from console.main import create_app  # noqa: E402

METHODS = ("get", "post", "put", "patch", "delete", "head", "options")


def live_spec() -> dict:
    settings = Settings(
        env="development",
        database_url="sqlite:///./var/openapi_drift_check.db",
        session_secret="openapi-export-secret-at-least-32-chars",
        allowed_origins="http://localhost:5173",
    )
    return create_app(settings).openapi()


def load_live(path: str | None) -> tuple[str, dict]:
    """``path`` 为空时用 create_app().openapi()；否则读取已落盘的 live spec。"""
    if not path:
        return "live(create_app().openapi())", live_spec()
    return f"live(file {path})", json.loads(Path(path).read_text(encoding="utf-8"))


def main() -> int:
    args = sys.argv[1:]
    live_file = None
    if args and args[0] != "-":
        live_file = args[0]
        args = args[1:]
    contract_path = Path(args[0]) if args else ROOT / "docs/contracts/openapi.json"
    live_label, live = load_live(live_file)
    contract = json.loads(contract_path.read_text(encoding="utf-8"))

    live_paths = set(live.get("paths", {}))
    contract_paths = set(contract.get("paths", {}))

    print(f"{live_label} paths = {len(live_paths)}")
    print(f"contract({contract_path}) paths = {len(contract_paths)}")
    print()

    only_contract = sorted(contract_paths - live_paths)
    only_live = sorted(live_paths - contract_paths)
    print(f"only in contract ({len(only_contract)}):")
    for p in only_contract:
        methods = [m for m in METHODS if m in contract["paths"][p]]
        print(f"  - {p}  {methods}")
    print(f"only in live ({len(only_live)}):")
    for p in only_live:
        methods = [m for m in METHODS if m in live["paths"][p]]
        print(f"  + {p}  {methods}")
    print()

    method_drift = []
    for p in sorted(live_paths & contract_paths):
        lm = {m for m in METHODS if m in live["paths"][p]}
        cm = {m for m in METHODS if m in contract["paths"][p]}
        if lm != cm:
            method_drift.append((p, sorted(lm), sorted(cm)))
    print(f"method-level drift on shared paths ({len(method_drift)}):")
    for p, lm, cm in method_drift:
        print(f"  ~ {p}: live={lm} contract={cm}")

    # 顶层结构漂移（components / security 等）只提示，不算路径差异
    print()
    print("top-level keys live   :", sorted(live))
    print("top-level keys contract:", sorted(contract))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
