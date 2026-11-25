"""PG 唯一化的**静态门禁**（v1.1 W3-7，对应 04 W3-7 验收）。

逐条对应验收口径，全部用 AST 判定（注释/docstring 里的叙述不算「引用」），
不连数据库，PG / SQLite 两个矩阵都会跑：

1. ``console/db/base.py`` 无 PRAGMA / 写闸 / SQLite 符号（方言中立门面）；
2. ``console/db/backup.py`` 只走 ``pg_dump``/``pg_restore``（无 ``sqlite3``、无
   sqlite3 Online Backup API 函数）；
3. 业务层（``console/api``、``console/services``、``console/control``、``runtime``）
   0 处 SQLite 直依赖（不 import ``sqlite3``、不 import ``dialect.sqlite``、
   不出现 ``PRAGMA``/``user_version`` 语句字面量）；
4. ``fsguard`` 只被**历史导入工具**与**过渡期 SQLite 方言**引用（容器入口不再调用）；
5. ``/ready`` 的版本事实源是 ``alembic_version``（PG profile 不追踪 ``user_version``）。

变异可验证：把任一条被禁的符号加回源码（哪怕只是 import），对应用例会变红。
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

BUSINESS_DIRS = ("console/api", "console/services", "console/control", "runtime")

#: 允许引用 ``console.db.fsguard`` 的模块（相对仓库根）。
#:
#: - ``scripts/migrate_and_bootstrap.py``：历史 SQLite 库导入/迁移工具（alembic 写库
#:   之前执行本地盘守卫，本卡保留）；
#: - ``console/db/dialect/sqlite.py``：过渡期回归方言（W4-6 整块删除）；
#: - ``console/db/fsguard.py`` 自身（re-export 开关解析 + CLI）。
FSGUARD_IMPORTERS = {
    "scripts/migrate_and_bootstrap.py",
    "console/db/dialect/sqlite.py",
    "console/db/fsguard.py",
}

#: 已从 ``console.db.base`` 移出的 SQLite 专属符号（W3-7 前是兼容 re-export）。
REMOVED_FROM_BASE = (
    "BUSY_TIMEOUT_MS",
    "GatedSession",
    "POOL_SIZE",
    "WRITE_SEEN_KEY",
    "_WRITE_GATE",
    "_acquire_write_gate",
    "read_pragmas",
    "sqlite_busy_timeout_ms",
    "write_gate_timeout_ms",
    "write_gate_timeout_seconds",
)


def _iter_modules(*rel_roots: str):
    for rel in rel_roots:
        base = ROOT / rel
        paths = [base] if base.is_file() else sorted(base.rglob("*.py"))
        for path in paths:
            if "__pycache__" in path.parts:
                continue
            yield path


def _relative(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _imported_modules(path: Path) -> set[str]:
    """模块级 import 的完整模块名集合（``import a.b`` / ``from a.b import c``）。"""
    modules: set[str] = set()
    for node in ast.walk(_tree(path)):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            modules.add(node.module)
            modules.update(f"{node.module}.{alias.name}" for alias in node.names)
    return modules


def _string_constants(path: Path) -> list[str]:
    """源码里的字符串字面量（含 f-string 的常量片段；注释/docstring 也在此列）。"""
    values: list[str] = []
    for node in ast.walk(_tree(path)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            values.append(node.value)
    return values


def _code_string_constants(path: Path) -> list[str]:
    """仅**可执行**字符串字面量：排除模块/函数/类的 docstring。"""
    tree = _tree(path)
    docstrings: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = getattr(node, "body", None)
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                if isinstance(body[0].value.value, str):
                    docstrings.add(id(body[0].value))
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in docstrings
    ]


def _defined_function_names(path: Path) -> set[str]:
    return {
        node.name
        for node in ast.walk(_tree(path))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


# ---------------------------------------------------------------- 1. base.py
def test_base_facade_has_no_sqlite_dependency() -> None:
    """``console/db/base.py`` 不再 import/转发任何 SQLite 专属实现。"""
    path = ROOT / "console/db/base.py"
    modules = _imported_modules(path)
    assert not any("dialect.sqlite" in name for name in modules), modules
    assert "sqlite3" not in modules, modules
    for literal in _code_string_constants(path):
        assert "PRAGMA" not in literal.upper(), literal
        assert "user_version" not in literal, literal


def test_base_module_no_longer_exports_sqlite_symbols() -> None:
    """写闸/PRAGMA/busy_timeout 等符号已从门面移除（测试直接引方言模块）。"""
    from console.db import base

    still_there = [name for name in REMOVED_FROM_BASE if hasattr(base, name)]
    assert still_there == [], f"console.db.base 仍暴露 SQLite 专属符号：{still_there}"


# ---------------------------------------------------------------- 2. backup.py
def test_backup_module_is_postgres_only() -> None:
    """``console/db/backup.py`` 只保留 pg_dump/pg_restore 实现。"""
    path = ROOT / "console/db/backup.py"
    modules = _imported_modules(path)
    assert "sqlite3" not in modules, modules
    assert not any("dialect.sqlite" in name for name in modules), modules

    defined = _defined_function_names(path)
    assert "create_postgres_backup" in defined
    assert "restore_postgres_backup" in defined
    for removed in ("create_backup", "verify_backup", "restore_backup", "database_path"):
        assert removed not in defined, f"SQLite 备份函数仍留在 backup.py：{removed}"

    source = path.read_text(encoding="utf-8")
    assert "pg_dump" in source and "pg_restore" in source
    for literal in _code_string_constants(path):
        assert "PRAGMA" not in literal.upper(), literal
        assert "sqlite_master" not in literal, literal


def test_sqlite_backup_implementation_lives_in_dialect_package() -> None:
    """sqlite3 在线备份实现只剩过渡期方言模块（W4-6 整块删除）。"""
    path = ROOT / "console/db/dialect/sqlite_backup.py"
    assert path.exists(), "SQLite 备份实现应位于 console/db/dialect/sqlite_backup.py"
    modules = _imported_modules(path)
    assert "sqlite3" in modules
    defined = _defined_function_names(path)
    assert {"create_backup", "verify_backup", "restore_backup"} <= defined


# ---------------------------------------------------------- 3. business layers
def test_business_layers_have_zero_sqlite_direct_dependency() -> None:
    """业务层不 import sqlite3 / dialect.sqlite，也不出现 PRAGMA/user_version 语句。"""
    offenders: list[str] = []
    for path in _iter_modules(*BUSINESS_DIRS):
        modules = _imported_modules(path)
        bad_imports = {
            name for name in modules if name == "sqlite3" or "dialect.sqlite" in name
        }
        if bad_imports:
            offenders.append(f"{_relative(path)}: import {sorted(bad_imports)}")
        for literal in _code_string_constants(path):
            upper = literal.upper()
            if "PRAGMA " in upper or "USER_VERSION" in upper or "SQLITE_MASTER" in upper:
                offenders.append(f"{_relative(path)}: 语句字面量 {literal!r}")
    assert offenders == [], "业务层仍直连 SQLite：\n" + "\n".join(offenders)


def test_api_dependency_uses_dialect_capacity_contract() -> None:
    """写前容量预检走 ``profile.assert_capacity``，不再直连文件级 storage helper。"""
    path = ROOT / "console/api/deps.py"
    modules = _imported_modules(path)
    assert not any(name.endswith("assert_engine_storage") for name in modules), modules
    tree = _tree(path)
    attributes = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    assert "assert_capacity" in attributes


# ---------------------------------------------------------------- 4. fsguard
def test_fsguard_referenced_only_by_historical_import_tool_and_dialect() -> None:
    """``fsguard`` 的 import 方仅限历史导入工具 + 过渡期 SQLite 方言（+ 自身）。"""
    importers: set[str] = set()
    for path in _iter_modules("console", "runtime", "shared", "scripts"):
        if path.name == "fsguard.py":
            continue
        if "console.db.fsguard" in _imported_modules(path):
            importers.add(_relative(path))
    assert importers <= FSGUARD_IMPORTERS, f"新增 fsguard 引用：{sorted(importers - FSGUARD_IMPORTERS)}"


def test_container_entrypoint_does_not_invoke_fsguard() -> None:
    """容器入口只做 URL 方言闸；fsguard 由历史导入工具在 alembic 之前调用。"""
    lines = (ROOT / "deploy/entrypoint-console.sh").read_text(encoding="utf-8").splitlines()
    executable = [
        line.strip()
        for line in lines
        if line.strip() and not line.strip().startswith("#")
    ]
    offenders = [line for line in executable if "fsguard" in line]
    assert offenders == [], offenders


# ------------------------------------------------------------ 5. /ready 版本源
def test_postgres_profile_uses_alembic_version_only() -> None:
    """PG profile 不追踪 ``user_version``/写闸；版本事实源是 ``alembic_version``。"""
    from console.db.dialect.postgres import POSTGRES_PROFILE

    caps = POSTGRES_PROFILE.capabilities
    assert caps.supports_user_version is False
    assert caps.supports_write_gate is False
    assert caps.supports_begin_immediate is False

    literals = "".join(_code_string_constants(ROOT / "console/db/dialect/postgres.py"))
    assert "alembic_version" in literals
    assert "PRAGMA" not in literals.upper()
