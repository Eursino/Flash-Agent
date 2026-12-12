"""W2-6 凭据值扫描：模式面（标识符）+ 真实值面（secret/*.env 的取值全文匹配）。

口径（来自 SEC-PRE-1 事故教训）：只查 ``password|token`` 这类**键名**不够 —— 真正的
泄漏是「值」出现在证据/日志/代码里，所以必须拿 secret 目录里的真实值（含 PG 连接 URL
拼出来的串）做全文匹配。
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

SECRET_DIR = Path("/opt/data/projects/flash-agent/secret")
SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", "var", "node_modules", ".venv"}

PATTERN = re.compile(
    r"password|passwd|secret|token[=:]|api[_-]?key|PRIVATE KEY|Bearer|Authorization",
    re.IGNORECASE,
)
MIN_VALUE_LEN = 8
#: 只有这些键的取值才算「凭据值」；主机名/库名/用户名（如 ``PG_DATABASE=flashagent``）
#: 是公开标识符，全文匹配它们只会把每个文件名都命中，等于没扫。
CREDENTIAL_KEY = re.compile(r"PASSWORD|PASSWD|SECRET|TOKEN|API[_-]?KEY|PRIVATE", re.IGNORECASE)


def real_values() -> dict[str, str]:
    """从 secret/*.env 收集真实取值（跳过 var 名/占位符/短值）。"""
    values: dict[str, str] = {}
    for env_file in SECRET_DIR.glob("*.env"):
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            value = value.strip().strip('"').strip("'")
            if not CREDENTIAL_KEY.search(key):
                continue
            if len(value) >= MIN_VALUE_LEN and not value.startswith("<"):
                values[f"{env_file.name}:{key.strip()}"] = value
    # 连接 URL 形式（含密码）也必须命中：历史泄漏就是这种形状
    pg = {}
    pg_file = SECRET_DIR / "pg.env"
    if pg_file.exists():
        for line in pg_file.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                key, value = line.split("=", 1)
                pg[key.strip()] = value.strip()
    if pg.get("PG_OWNER_PASSWORD"):
        values["pg-url-owner"] = (
            f"{pg.get('PG_OWNER_USER', '')}:{pg['PG_OWNER_PASSWORD']}"
            f"@{pg.get('PG_HOST', '')}"
        )
    return values


def walk(root: Path) -> list[Path]:
    files: list[Path] = []
    for path in root.rglob("*"):
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        if path.is_file() and path.stat().st_size < 8 * 1024 * 1024:
            files.append(path)
    return files


def _redact(line: str, values: dict[str, str]) -> str:
    """证据日志本身不能成为泄漏面：命中的真实值一律打码后再落盘。"""
    for value in values.values():
        if value:
            line = line.replace(value, "***REDACTED***")
    return line


def _rel(path: Path, root: Path) -> str:
    try:
        return str(path.relative_to(root))
    except ValueError:
        return str(path)


def main() -> int:
    roots = [Path(arg).resolve() for arg in sys.argv[1:]] or [Path(".").resolve()]
    files: list[Path] = []
    for root in roots:
        files.extend(walk(root) if root.is_dir() else [root])
    root = roots[0]
    values = real_values()
    pattern_hits: list[str] = []
    value_hits: list[str] = []
    scanned_bytes = 0
    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        scanned_bytes += len(text)
        for number, line in enumerate(text.splitlines(), start=1):
            if PATTERN.search(line):
                pattern_hits.append(
                    f"{_rel(path, root)}:{number}: {_redact(line.strip()[:160], values)}"
                )
            for name, value in values.items():
                if value and value in line:
                    value_hits.append(
                        f"{_rel(path, root)}:{number}: [{name}] "
                        f"{_redact(line.strip()[:160], values)}"
                    )

    print(f"scanned files={len(files)} bytes={scanned_bytes} pattern_hits={len(pattern_hits)} "
          f"real_value_hits={len(value_hits)}")
    print("--- real value hits (must be 0) ---")
    for hit in value_hits:
        print(hit)
    print("--- pattern hits (identifiers/field names expected) ---")
    for hit in pattern_hits[:200]:
        print(hit)
    if len(pattern_hits) > 200:
        print(f"... {len(pattern_hits) - 200} more")
    return 0 if not value_hits else 1


if __name__ == "__main__":
    raise SystemExit(main())
