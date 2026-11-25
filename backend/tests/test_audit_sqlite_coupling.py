"""`scripts/audit/audit_sqlite_coupling.py` 的自测（v1.1 设计依据的可验证性）。

重点不是「仓库当前命中多少」（实施过程中会逐步归零），而是三条方法学断言：

1. **只统计可执行耦合**：注释 / docstring 里出现的关键字不算，SQL 字符串字面量算；
2. **行号可回指**：每条命中的 snippet 必须等于该文件对应行的规范化内容（行号漂移会被抓出）；
3. **闸门语义**：`--max-product-blocking` 超限退出码 1，未超限退出码 0。

用 `--root` 指向临时夹具，测试与仓库当前计数解耦（实施到后期 blocking=0 也不会变红）。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "audit" / "audit_sqlite_coupling.py"

FIXTURE = '''"""模块 docstring：这里提到 PRAGMA user_version 与 json_valid，但都不是可执行耦合。"""

import sqlite3  # 驱动直依赖（应命中 sqlite3_import）

SQL_WAL = "PRAGMA journal_mode=WAL"          # 字符串里的真实 SQL（应命中 pragma）
CHECK_SQL = "CHECK (json_valid(payload))"    # 真实 DDL（应命中 json_valid_sql）
BEGIN_SQL = "BEGIN IMMEDIATE"                # 真实 SQL（应命中 begin_immediate）

# 纯注释：sqlite3.connect / PRAGMA busy_timeout / user_version 都不应命中
def connect():
    """函数 docstring：json_extract / BEGIN IMMEDIATE 也不应命中。"""
    return sqlite3.connect("console.db")
'''

FIXTURE_OTHER = """import sqlite3
ROW = sqlite3.connect("x.db")
"""


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def _report(root: Path) -> dict:
    proc = _run("--root", str(root))
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _fixture_root(tmp_path: Path) -> Path:
    package = tmp_path / "console"
    package.mkdir()
    (package / "sample.py").write_text(FIXTURE, encoding="utf-8")
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_sample.py").write_text(FIXTURE_OTHER, encoding="utf-8")
    return tmp_path


def test_excludes_comments_and_docstrings_but_keeps_sql_literals(tmp_path: Path) -> None:
    report = _report(_fixture_root(tmp_path))
    product_hits = [hit for hit in report["hits"] if hit["scope"] == "product"]
    by_rule = {hit["rule"] for hit in product_hits}

    # 注释/docstring 中的关键字不得命中
    assert "user_version" not in by_rule
    assert "json_extract_sql" not in by_rule
    # 可执行代码与 SQL 字符串必须命中
    assert "sqlite3_import" in by_rule
    assert "pragma" in by_rule
    assert "json_valid_sql" in by_rule
    assert "begin_immediate" in by_rule
    # 不应有任何命中落在注释行
    for hit in report["hits"]:
        assert not hit["snippet"].lstrip().startswith("#")
    # docstring 行也不得命中（把 docstring 里的词换成命中项即会变红）
    assert report["ignored_comment_or_docstring_lines"] > 0


def test_scope_splits_product_and_tests(tmp_path: Path) -> None:
    report = _report(_fixture_root(tmp_path))
    scopes = {hit["scope"] for hit in report["hits"]}
    assert scopes == {"product", "test"}
    assert report["totals"]["product_hits"] + report["totals"]["test_hits"] == report["totals"]["hits"]
    assert report["totals"]["hits"] == len(report["hits"])


def test_line_numbers_point_at_real_lines(tmp_path: Path) -> None:
    root = _fixture_root(tmp_path)
    report = _report(root)
    assert report["hits"]
    for hit in report["hits"]:
        path = root / hit["file"]
        line = path.read_text(encoding="utf-8").splitlines()[hit["line"] - 1]
        assert " ".join(line.strip().split())[:160] == hit["snippet"]


def test_rule_counts_are_consistent(tmp_path: Path) -> None:
    report = _report(_fixture_root(tmp_path))
    for rule, info in report["rules"].items():
        expected = len([hit for hit in report["hits"] if hit["rule"] == rule])
        assert info["hits"] == expected, rule
    blocking = len(
        [
            hit
            for hit in report["hits"]
            if hit["scope"] == "product" and hit["severity"] == "blocking"
        ]
    )
    assert report["totals"]["product_blocking"] == blocking


def test_markdown_output_contains_summary(tmp_path: Path) -> None:
    proc = _run("--root", str(_fixture_root(tmp_path)), "--markdown")
    assert proc.returncode == 0, proc.stderr
    assert "产品代码 **blocking**" in proc.stdout
    assert "| 规则 | 语义 | 严重度 | 命中 | 文件数 |" in proc.stdout


def test_gate_exit_codes(tmp_path: Path) -> None:
    root = _fixture_root(tmp_path)
    loose = _run("--root", str(root), "--max-product-blocking", "1000", "--out", str(tmp_path / "a.json"))
    assert loose.returncode == 0, loose.stderr
    strict = _run("--root", str(root), "--max-product-blocking", "0", "--out", str(tmp_path / "b.json"))
    assert strict.returncode == 1
    assert "FAIL product_blocking=" in strict.stderr


def test_repo_scan_is_deterministic_and_matches_markdown() -> None:
    first = _run()
    second = _run()
    assert first.returncode == 0 and second.returncode == 0
    a, b = json.loads(first.stdout), json.loads(second.stdout)
    assert a["totals"] == b["totals"]
    assert a["rules"] == b["rules"]

    markdown = _run("--markdown")
    assert markdown.returncode == 0, markdown.stderr
    assert f"**{a['totals']['hits']}**" in markdown.stdout
    assert f"**{a['totals']['product_blocking']}**" in markdown.stdout


# --------------------------------------------------- 业务层 adapter 收敛门禁
#
# v1.1 W3-1 起：方言判断只允许出现在 ``console/db/``（含迁移/脚本），业务层
# （console/api、console/services、console/control、runtime）必须 0 处 adapter 命中。

BUSINESS_SAMPLE = 'DB_URL = "sqlite:///./var/x.db"\n'


def _layered_root(tmp_path: Path, business_file: str, allowed_file: str | None) -> Path:
    for relative in (business_file, allowed_file):
        if not relative:
            continue
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(BUSINESS_SAMPLE, encoding="utf-8")
    return tmp_path


def test_business_adapter_count_and_confinement_field(tmp_path: Path) -> None:
    root = _layered_root(tmp_path, "console/services/sample.py", "console/db/sample.py")
    report = _report(root)
    # 两处 adapter 命中（services + db），但只有 services 那处算「业务层」
    assert report["totals"]["product_adapter"] == 2
    assert report["totals"]["product_adapter_business"] == 1
    confinement = report["confinement"]
    assert [item["file"] for item in confinement["business_adapter"]] == [
        "console/services/sample.py"
    ]


def test_business_adapter_gate_exit_codes(tmp_path: Path) -> None:
    polluted = _layered_root(tmp_path / "a", "console/services/sample.py", None)
    strict = _run("--root", str(polluted), "--max-business-adapter", "0", "--out", str(tmp_path / "a.json"))
    assert strict.returncode == 1
    assert "FAIL business_adapter=1" in strict.stderr
    assert "console/services/sample.py" in strict.stderr

    clean = _layered_root(tmp_path / "b", "console/db/sample.py", None)
    ok = _run("--root", str(clean), "--max-business-adapter", "0", "--out", str(tmp_path / "b.json"))
    assert ok.returncode == 0, ok.stderr
    assert "OK business_adapter=0" in ok.stderr

