"""SQLite → PostgreSQL 迁移耦合审计（v1.1 设计依据 + 实施进度度量）。

用法::

    .venv/bin/python scripts/audit/audit_sqlite_coupling.py            # JSON → stdout
    .venv/bin/python scripts/audit/audit_sqlite_coupling.py --markdown  # Markdown 表格
    .venv/bin/python scripts/audit/audit_sqlite_coupling.py --out /tmp/x.json

为什么需要它
------------
Console 的存储层是**深度 SQLite 绑定**的（WAL、进程内写闸、PRAGMA、``json_valid``
CHECK、``PRAGMA user_version``、sqlite3 Online Backup API、热库文件路径守卫）。
「迁 PostgreSQL」不是换一个 URL，而是要把这些点逐个分类：

- **blocking**：SQLite 专有，PostgreSQL 上直接报错或语义不同，迁移前必须替换；
- **adapter**：可以保留行为，但必须收敛到方言适配层（单一事实源），不允许散落；
- **test**：仅测试代码耦合，跟着实现一起改，不构成本体阻塞；
- **review**：需要人判断（例如 fsguard 对网络盘的拦截在 PG 模式下是否还有意义）。

本脚本只做**静态事实盘点**（AST 无关的正则扫描 + 行号回填），不修改任何代码。
输出是设计文档 ``docs/design/v1.1/01_postgresql_migration.md`` 的数据来源，
实施阶段可把 ``summary.product_blocking`` 作为收敛指标（目标 = 0）。
"""

from __future__ import annotations

import argparse
import ast
import io
import json
import re
import sys
import tokenize
from collections import Counter
from pathlib import Path
from typing import Any, cast

REPO_ROOT = Path(__file__).resolve().parents[2]

#: 参与扫描的源码根（相对仓库根）。顺序固定 → 输出稳定。
SOURCE_ROOTS = ("console", "runtime", "shared", "node", "scripts", "tests")
SKIP_DIRS = {"__pycache__", ".venv", "venv", ".git", "var", "node_modules", "evidence"}
SKIP_SUFFIXES = {".pyc", ".pyo", ".so"}
#: 审计脚本自身包含规则文本，若纳入扫描会自命中（噪声），显式排除。
SKIP_FILES = {"scripts/audit/audit_sqlite_coupling.py"}

#: 业务层路径前缀（v1.1 纪律：这些目录 **0 处** adapter 命中；只允许 ``console/db/``、
#: ``console/migrations/`` 与 ``scripts/``（运维/探针脚本）持有方言细节）。
BUSINESS_PREFIXES = ("console/api/", "console/services/", "console/control/", "runtime/")



#: 规则表。``severity`` 语义见模块 docstring；``scope`` = product / test。
RULES: tuple[dict[str, object], ...] = (
    {
        "code": "sqlite3_import",
        "label": "import sqlite3（Python sqlite3 模块直依赖）",
        "pattern": r"^\s*(?:import\s+sqlite3|from\s+sqlite3\s+import)",
        "severity": "blocking",
    },
    {
        "code": "sqlite3_api",
        "label": "sqlite3.* 驱动 API（connect/异常类型/backup API）",
        "pattern": r"\bsqlite3\.(?:connect|Error|OperationalError|IntegrityError|DatabaseError|ProgrammingError)\b",
        "severity": "blocking",
    },
    {
        "code": "pragma",
        "label": "PRAGMA 语句（journal_mode/synchronous/foreign_keys/busy_timeout…）",
        "pattern": r"\bPRAGMA\s+[A-Za-z_]",
        "severity": "blocking",
    },
    {
        "code": "begin_immediate",
        "label": "BEGIN IMMEDIATE（SQLite 写锁语义）",
        "pattern": r"BEGIN\s+IMMEDIATE",
        "severity": "blocking",
    },
    {
        "code": "user_version",
        "label": "PRAGMA user_version（SQLite 版本号旁路）",
        "pattern": r"\buser_version\b",
        "severity": "blocking",
    },
    {
        "code": "json_valid_sql",
        "label": "json_valid() CHECK 约束（SQLite JSON1）",
        "pattern": r"\bjson_valid\s*\(",
        "severity": "blocking",
    },
    {
        "code": "json_extract_sql",
        "label": "json_extract()/func.json_extract（SQLite JSON1，PG 为 jsonb 运算符）",
        "pattern": r"\bjson_extract\s*\(",
        "severity": "blocking",
    },
    {
        "code": "sqlite_dialect",
        "label": "显式 sqlite 方言对象/插入构造",
        "pattern": r"sqlalchemy\.dialects\.sqlite|sqlite_insert|sqlite3_insert",
        "severity": "blocking",
    },
    {
        "code": "sqlite_url",
        "label": "sqlite:// URL 分支（配置/校验/文档）",
        "pattern": r"[\"']sqlite(?:\+\w+)?:",
        "severity": "adapter",
    },
    {
        "code": "sqlite_file_binding",
        "label": "SQLite 文件级假设（file: URI / 数据库文件路径 / 同卷备份）",
        "pattern": r"\bdatabase_path\s*\(|\bdatabase_file\s*\(|file:\S*uri=true|\bsqlite_master\b",
        "severity": "adapter",
    },
    {
        "code": "wal_sync",
        "label": "WAL / synchronous 假设",
        "pattern": r"journal_mode|wal_checkpoint|synchronous\s*=",
        "severity": "adapter",
    },
    {
        "code": "backup_api",
        "label": "sqlite3 在线备份/完整性检查 API",
        "pattern": r"\.backup\s*\(|integrity_check|foreign_key_check",
        "severity": "blocking",
    },
    {
        "code": "connection_kwargs",
        "label": "pysqlite 连接参数（check_same_thread / timeout）",
        "pattern": r"check_same_thread",
        "severity": "adapter",
    },
    {
        "code": "rowid_autoincrement",
        "label": "rowid / AUTOINCREMENT / WITHOUT ROWID 等 SQLite 表特性",
        "pattern": r"\bAUTOINCREMENT\b|\bWITHOUT\s+ROWID\b|\browid\b",
        "severity": "blocking",
    },
    {
        "code": "fs_guard",
        "label": "热库文件系统守卫（statfs 魔数 / 网络盘拒绝）",
        "pattern": r"\bstatfs\b|NETWORK_FILESYSTEM_TYPES|FA_DB_FS_GUARD_ENABLED",
        "severity": "review",
    },
)

_COMPILED = tuple(
    {**rule, "regex": re.compile(str(rule["pattern"]))} for rule in RULES
)


def _iter_files(root: Path = REPO_ROOT) -> list[Path]:
    files: list[Path] = []
    if root.resolve() == REPO_ROOT.resolve():
        roots = [REPO_ROOT / name for name in SOURCE_ROOTS if (REPO_ROOT / name).is_dir()]
    else:
        roots = [root]
    for source_root in roots:
        for path in sorted(source_root.rglob("*.py")):
            relative = path.relative_to(root).as_posix()
            parts = set(path.relative_to(root).parts)
            if parts & SKIP_DIRS:
                continue
            if path.suffix in SKIP_SUFFIXES or relative in SKIP_FILES:
                continue
            files.append(path)
    return files


def _scope(relative: str) -> str:
    return "test" if relative.startswith("tests/") else "product"


def _ignored_lines(source: str) -> tuple[set[int], list[tuple[int, int]], dict[int, int]]:
    """返回（纯注释行, docstring 行范围, 行内注释起始列）。

    只忽略**注释部分**与 docstring：``import sqlite3  # 注释`` 这一行仍要参与匹配
    （代码部分 ``import sqlite3`` 是真实耦合），否则行尾注释会把整行洗掉。
    """
    comment_only: set[int] = set()
    inline_comment_col: dict[int, int] = {}
    docstrings: list[tuple[int, int]] = []
    lines = source.splitlines()
    try:
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type != tokenize.COMMENT:
                continue
            lineno, col = token.start
            prefix = lines[lineno - 1][:col] if lineno - 1 < len(lines) else ""
            if prefix.strip():
                inline_comment_col[lineno] = col
            else:
                comment_only.add(lineno)
    except (tokenize.TokenError, IndentationError, SyntaxError):
        pass
    try:
        tree = ast.parse(source)
    except SyntaxError:
        tree = None
    if tree is not None:
        for node in ast.walk(tree):
            if not isinstance(
                node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            ):
                continue
            body = getattr(node, "body", None)
            if not body or not isinstance(body[0], ast.Expr):
                continue
            value = body[0].value
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                start = body[0].lineno
                docstrings.append((start, getattr(body[0], "end_lineno", start) or start))
    return comment_only, docstrings, inline_comment_col


def _in_docstring(lineno: int, docstrings: list[tuple[int, int]]) -> bool:
    return any(start <= lineno <= end for start, end in docstrings)



def scan(root: Path = REPO_ROOT) -> dict[str, Any]:
    hits: list[dict[str, Any]] = []
    ignored_total = 0
    files = _iter_files(root)
    for path in files:
        relative = path.relative_to(root).as_posix()
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:  # pragma: no cover - 权限/损坏文件
            continue
        comments, docstrings, inline_comment_col = _ignored_lines("\n".join(lines))
        ignored_total += len(comments) + sum(end - start + 1 for start, end in docstrings)
        for lineno, line in enumerate(lines, start=1):
            if lineno in comments or _in_docstring(lineno, docstrings):
                continue
            column = inline_comment_col.get(lineno)
            effective = line[:column] if column is not None else line
            if not effective.strip():
                continue
            for rule in _COMPILED:
                if rule["regex"].search(effective):  # type: ignore[union-attr]
                    hits.append(
                        {
                            "rule": rule["code"],
                            "label": rule["label"],
                            "severity": rule["severity"],
                            "scope": _scope(relative),
                            "file": relative,
                            "line": lineno,
                            "snippet": " ".join(line.strip().split())[:160],
                        }
                    )

    by_rule: dict[str, dict[str, Any]] = {}
    for rule in RULES:
        code = str(rule["code"])
        rule_hits = [hit for hit in hits if hit["rule"] == code]
        by_rule[code] = {
            "label": rule["label"],
            "severity": rule["severity"],
            "hits": len(rule_hits),
            "files": sorted({str(hit["file"]) for hit in rule_hits}),
        }

    severity_counts = Counter(str(hit["severity"]) for hit in hits)
    product_hits = [hit for hit in hits if hit["scope"] == "product"]
    product_blocking = [hit for hit in product_hits if hit["severity"] == "blocking"]
    business_adapter = [
        hit
        for hit in product_hits
        if hit["severity"] == "adapter" and str(hit["file"]).startswith(BUSINESS_PREFIXES)
    ]
    per_file = Counter(str(hit["file"]) for hit in product_hits)
    return {
        "repo_root": str(root),
        "scanned_files": len(files),
        "ignored_comment_or_docstring_lines": ignored_total,
        "totals": {
            "hits": len(hits),
            "product_hits": len(product_hits),
            "test_hits": len(hits) - len(product_hits),
            "product_blocking": len(product_blocking),
            "product_adapter": sum(
                1 for hit in product_hits if hit["severity"] == "adapter"
            ),
            "product_adapter_business": len(business_adapter),
            "product_review": sum(
                1 for hit in product_hits if hit["severity"] == "review"
            ),
            "by_severity": dict(sorted(severity_counts.items())),
            "files_with_product_hits": len(per_file),
        },
        "confinement": {
            "business_prefixes": list(BUSINESS_PREFIXES),
            "business_adapter_hits": len(business_adapter),
            "business_adapter": [
                {
                    "file": hit["file"],
                    "line": hit["line"],
                    "rule": hit["rule"],
                    "snippet": hit["snippet"],
                }
                for hit in business_adapter
            ],
        },
        "rules": by_rule,
        "files": [
            {"file": name, "hits": count}
            for name, count in sorted(per_file.items(), key=lambda item: (-item[1], item[0]))
        ],
        "hits": hits,
    }


def to_markdown(report: dict[str, Any]) -> str:
    totals = cast(dict[str, int], report["totals"])
    lines = [
        "## 静态耦合盘点（`scripts/audit/audit_sqlite_coupling.py`）",
        "",
        f"- 扫描 Python 文件：**{report['scanned_files']}** 个（跳过注释/docstring {report.get('ignored_comment_or_docstring_lines', 0)} 行，只统计可执行耦合）",
        f"- 命中总数：**{totals['hits']}**（产品代码 {totals['product_hits']} / 测试代码 {totals['test_hits']}）",
        f"- 产品代码 **blocking**：**{totals['product_blocking']}** / adapter：{totals['product_adapter']}"
        f" / review：{totals['product_review']}",
        f"- 业务层 adapter（`{'`/`'.join(BUSINESS_PREFIXES)}`）：**{totals.get('product_adapter_business', 0)}** 处"
        "（门禁：`--max-business-adapter 0`）",
        f"- 有产品代码命中的文件：**{totals['files_with_product_hits']}** 个",
        "",
        "| 规则 | 语义 | 严重度 | 命中 | 文件数 |",
        "|---|---|---|---:|---:|",
    ]
    rules = cast(dict[str, dict[str, Any]], report["rules"])
    for code, info in rules.items():
        lines.append(
            f"| `{code}` | {info['label']} | {info['severity']} | {info['hits']} | "
            f"{len(info['files'])} |"
        )
    lines += ["", "命中文件 TOP（产品代码）：", "", "| 文件 | 命中 |", "|---|---:|"]
    for row in cast(list[dict[str, Any]], report["files"])[:15]:
        lines.append(f"| `{row['file']}` | {row['hits']} |")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--markdown", action="store_true", help="输出 Markdown 汇总表")
    parser.add_argument("--out", type=Path, help="把 JSON 写入文件而不是 stdout")
    parser.add_argument(
        "--root",
        type=Path,
        default=REPO_ROOT,
        help="扫描根目录（默认仓库根；测试可指向临时夹具）",
    )
    parser.add_argument(
        "--max-product-blocking",
        type=int,
        default=None,
        help="产品代码 blocking 命中超过该值时以退出码 1 结束（实施期收敛闸门）",
    )
    parser.add_argument(
        "--max-business-adapter",
        type=int,
        default=None,
        help=(
            "业务层（console/api|services|control、runtime）adapter 命中超过该值时以退出码 1 结束"
            "（v1.1 W3-1 起收敛到 0：方言判断只允许在 console/db/）"
        ),
    )
    args = parser.parse_args(argv)

    report = scan(args.root)
    if args.markdown:
        sys.stdout.write(to_markdown(report))
    else:
        payload = json.dumps(report, ensure_ascii=False, indent=2)
        if args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(payload + "\n", encoding="utf-8")
            print(f"written: {args.out} ({len(payload)} bytes)")
        else:
            print(payload)

    threshold = args.max_product_blocking
    if threshold is not None:
        blocking = int(report["totals"]["product_blocking"])  # type: ignore[index]
        if blocking > threshold:
            print(
                f"[audit] FAIL product_blocking={blocking} > {threshold}",
                file=sys.stderr,
            )
            return 1
        print(f"[audit] OK product_blocking={blocking} <= {threshold}", file=sys.stderr)

    business_threshold = args.max_business_adapter
    if business_threshold is not None:
        business = int(report["totals"]["product_adapter_business"])  # type: ignore[index]
        if business > business_threshold:
            offenders = report["confinement"]["business_adapter"]  # type: ignore[index]
            detail = ", ".join(
                f"{item['file']}:{item['line']}({item['rule']})" for item in offenders[:10]
            )
            print(
                f"[audit] FAIL business_adapter={business} > {business_threshold}: {detail}",
                file=sys.stderr,
            )
            return 1
        print(f"[audit] OK business_adapter={business} <= {business_threshold}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
