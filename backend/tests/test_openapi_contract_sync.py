"""契约同步回归：``docs/contracts/openapi.json`` 必须与 app 实际 spec 一致。

第 2 轮验收中出现「live 77 paths vs 导出 79 paths」的疑问。核对结论（证据
``docs/evidence/def012/openapi_paths_*.log``）是导出无假差、live 与契约在
HEAD 上逐 path 一致。本条测试把该结论固化成断言，避免以后有人改了路由却忘记
重新导出契约（前端据契约生成类型，漏导出 = 类型与实现漂移）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CONTRACT_PATHS = [
    ROOT / "docs/contracts/openapi.json",          # 仓库副本
    ROOT.parents[1] / "docs/contracts/openapi.json",  # 项目级副本（前端依赖）
]


def _app_spec() -> dict:
    from console.config import Settings
    from console.main import create_app

    settings = Settings(
        env="development",
        database_url="postgresql+psycopg://openapi-export@localhost:5432/openapi_export",
        session_secret="openapi-export-secret-at-least-32-chars",
        allowed_origins="http://localhost:5173",
    )
    return create_app(settings).openapi()


@pytest.mark.parametrize("contract", CONTRACT_PATHS, ids=lambda p: str(p))
def test_contract_matches_live_app_spec(contract: Path) -> None:
    if not contract.exists():
        pytest.skip(f"{contract} 不存在（仅本仓库内副本必测）")
    spec = _app_spec()
    exported = json.loads(contract.read_text(encoding="utf-8"))

    live_paths = set(spec.get("paths", {}))
    exported_paths = set(exported.get("paths", {}))
    assert live_paths == exported_paths, (
        f"{contract} 与 app spec 的 paths 不一致："
        f"仅契约有={sorted(exported_paths - live_paths)} "
        f"仅 app 有={sorted(live_paths - exported_paths)}；"
        f"改了路由请重跑 scripts/export_openapi.py"
    )
    assert exported == spec, f"{contract} 与 app spec 内容不一致（components/info 等也有漂移）"
