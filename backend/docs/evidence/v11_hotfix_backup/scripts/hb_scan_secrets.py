"""HOTFIX-BACKUP 凭据扫描 + 同类缺陷静态扫描。

1. 真实口令（secret/pg.env 里 3 个口令）逐字节出现在**任何被跟踪文件/证据产物**里 = 命中；
2. 口令的 URL 百分号编码形态同样扫（防「编码后落盘」）；
3. 静态扫描「把脱敏 URL 再喂给外部进程」的同根写法：
   ``str(engine.url)`` / ``str(target.url)`` / ``make_url(str(`` → 必须 0 处（docs/tests 允许
   作为反面教材出现在注释里，但代码路径不允许）。
输出只给布尔/计数，不回显口令。
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path
from urllib.parse import quote, quote_plus

REPO = Path("/opt/data/projects/flash-agent/backend/flash-agent-backend")
SECRET = Path("/opt/data/projects/flash-agent/secret/pg.env")
EVIDENCE = REPO / "docs" / "evidence" / "v11_hotfix_backup"

secrets: dict[str, str] = {}
for line in SECRET.read_text(encoding="utf-8").splitlines():
    line = line.strip()
    if line and not line.startswith("#") and "=" in line:
        key, value = line.split("=", 1)
        if "PASSWORD" in key:
            secrets[key] = value

variants: list[tuple[str, str]] = []
for key, value in secrets.items():
    variants.append((f"{key}#raw", value))
    variants.append((f"{key}#quote", quote(value, safe="")))
    variants.append((f"{key}#quote_plus", quote_plus(value, safe="")))

tracked = subprocess.run(
    ["git", "-C", str(REPO), "ls-files"], capture_output=True, text=True, check=True
).stdout.split()
targets = [REPO / rel for rel in tracked]
if EVIDENCE.exists():
    targets += sorted(p for p in EVIDENCE.rglob("*") if p.is_file())

hits: list[str] = []
scanned = 0
for path in targets:
    try:
        blob = path.read_bytes()
    except OSError:
        continue
    scanned += 1
    for label, needle in variants:
        if needle.encode("utf-8") in blob:
            hits.append(f"{path.relative_to(REPO)} :: {label}")

print(f"files_scanned={scanned}")
print(f"secret_variants={len(variants)}")
print(f"secret_hits={len(hits)}")
for item in hits[:10]:
    print("  HIT:", item)

# 静态：同根写法（用 AST 只认**真实调用**，注释/文档里的反面教材不算）
import ast


def _is_url_attr(node: ast.AST) -> bool:
    return isinstance(node, ast.Attribute) and node.attr == "url"


def _is_str_call(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in {"str", "fstr"}
    )


def _is_make_url(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "make_url"
    )


code_roots = [REPO / "console", REPO / "runtime", REPO / "shared", REPO / "scripts", REPO / "node"]
offenders: list[str] = []
for root in code_roots:
    for path in root.rglob("*.py"):
        if ".venv" in path.parts or "evidence" in path.parts:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if _is_str_call(node) and node.args and _is_url_attr(node.args[0]):
                offenders.append(f"{path.relative_to(REPO)}:{node.lineno} str(<*.url>)")
            elif _is_make_url(node) and node.args and _is_str_call(node.args[0]):
                offenders.append(f"{path.relative_to(REPO)}:{node.lineno} make_url(str(...))")
print(f"masked_url_reparse_sites={len(offenders)}")
for item in offenders[:10]:
    print("  SITE:", item)

ok = not hits and not offenders
print("SCAN_OK=" + str(ok))
raise SystemExit(0 if ok else 1)
