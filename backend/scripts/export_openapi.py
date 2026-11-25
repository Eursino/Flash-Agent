"""导出 Console OpenAPI 契约（前端据此生成类型，需求 §7.2/§12）。

用法（在 backend/flash-agent-backend 下执行；``--output`` 相对当前工作目录）：
    python scripts/export_openapi.py \
        --output ../../docs/contracts/openapi.json \
        --repo-output docs/contracts/openapi.json

注意：项目级契约在项目根 ``docs/contracts/openapi.json``（前端据此对齐），即相对本仓库
根目录的 ``../../docs/contracts/openapi.json``。
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def build_app():
    import sys

    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from console.config import Settings
    from console.main import create_app

    settings = Settings(
        env="development",
        # v1.1 W4-6：SQLite 退役，导出契约用 PG URL（只建 Engine，不连接数据库）。
        database_url="postgresql+psycopg://openapi-export@localhost:5432/openapi_export",
        session_secret="openapi-export-secret-at-least-32-chars",
        allowed_origins="http://localhost:5173",
    )
    return create_app(settings)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="导出 FlashAgent Console OpenAPI")
    parser.add_argument("--output", required=True, help="项目级输出路径（前端依赖）")
    parser.add_argument("--repo-output", default="docs/contracts/openapi.json",
                        help="仓库内副本路径")
    args = parser.parse_args(argv)

    app = build_app()
    spec = app.openapi()
    text = json.dumps(spec, ensure_ascii=False, indent=2, sort_keys=True) + "\n"

    outputs = [Path(args.output), ROOT / args.repo_output]
    for path in outputs:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        print(f"wrote {path} ({len(spec.get('paths', {}))} paths)")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
