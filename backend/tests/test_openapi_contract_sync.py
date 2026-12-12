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


def _main_repo_root() -> Path:
    """仓库**主**工作树根（本仓库支持 ``git worktree``：worktree 里 ``ROOT`` 只是子目录）。

    v1.2 W4-FIX：契约「项目级副本」的定位此前写成 ``ROOT.parents[1]``，在
    ``<repo>/.worktrees/<task>`` 布局下会指向主仓库自己的 ``docs/contracts/``
    ——那是**另一个 checkout 的 HEAD**，不是项目级契约，于是 worktree 里跑全量矩阵
    会假红（主仓库停在旧提交时更是必然红）。这里按 ``.git`` 文件里的 ``gitdir``
    还原主工作树根，再取它的项目根。
    """
    dot_git = ROOT / ".git"
    if dot_git.is_dir():
        return ROOT
    if dot_git.is_file():
        text = dot_git.read_text(encoding="utf-8").strip()
        if text.startswith("gitdir:"):
            git_dir = Path(text.split(":", 1)[1].strip())
            if not git_dir.is_absolute():
                git_dir = (ROOT / git_dir).resolve()
            # <main>/.git/worktrees/<task> → 主工作树根 = parents[2]
            if git_dir.parent.name == "worktrees":
                return git_dir.parents[2]
    return ROOT


def _contract_paths() -> list[Path]:
    paths = [ROOT / "docs/contracts/openapi.json"]  # 仓库副本（当前 checkout）
    project_copy = _main_repo_root().parents[1] / "docs/contracts/openapi.json"
    if project_copy not in paths:
        paths.append(project_copy)  # 项目级副本（前端依赖）
    return paths


CONTRACT_PATHS = _contract_paths()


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
