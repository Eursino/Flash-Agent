"""INTEGRATE-F1 凭据真实值全文扫描（口径 = SEC-PRE-1）。

两条面：

1. **真实值面（0 命中才算过）**：从 ``secret/*.env`` 取凭据形态键的**真实取值**
   （键名含 PASS/SECRET/TOKEN/KEY/PRIVATE，且值 ≥8 字符、不是路径占位），
   再加上**连接 URL 变体**（``user:password@host`` 与完整 DSN
   ``postgresql+psycopg://user:password@host:port/db``）——历史泄漏就是 URL 形状。
2. **模式面（只作说明，不作判定）**：``password|token=|Bearer`` 这类标识符会大量
   自然出现（字段名、错误码、注释），保留输出便于人工抽查。

扫描范围：给定根目录全树（跳过 .git/venv/var/node_modules/.pytest_cache）+ 项目级
``docs/contracts``（本卡重导出的契约副本也必须是 0 命中）。

落盘纪律：命中的行先打码再打印，扫描输出本身不能成为新的泄漏面。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", "var", "node_modules", ".venv"}
MIN_VALUE_LEN = 8
CREDENTIAL_KEY = re.compile(r"PASSWORD|PASSWD|SECRET|TOKEN|API[_-]?KEY|PRIVATE", re.IGNORECASE)
PATTERN = re.compile(
    r"password|passwd|secret|token[=:]|api[_-]?key|PRIVATE KEY|Bearer|Authorization",
    re.IGNORECASE,
)
FALLBACK_SECRET_DIR = Path("/opt/data/projects/flash-agent/secret")


def find_secret_dir(start: Path) -> Path:
    """按「祖先里有 secret/ 目录」探测；scratch worktree 里也能找到真实 secret。"""
    for parent in [start, *start.parents]:
        candidate = parent / "secret"
        if (candidate / "pg.env").is_file():
            return candidate
    return FALLBACK_SECRET_DIR


def parse_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def real_values(secret_dir: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for env_file in sorted(secret_dir.glob("*.env")):
        env = parse_env(env_file)
        for key, value in env.items():
            if not CREDENTIAL_KEY.search(key):
                continue
            if len(value) < MIN_VALUE_LEN or value.startswith(("<", "/")):
                continue
            values[f"{env_file.name}:{key}"] = value

    pg = parse_env(secret_dir / "pg.env")
    host = pg.get("PG_HOST", "")
    port = pg.get("PG_PORT", "5432")
    database = pg.get("PG_DATABASE", "flashagent")
    for role in ("OWNER", "APP", "BACKUP"):
        password = pg.get(f"PG_{role}_PASSWORD")
        user = pg.get(f"PG_{role}_USER")
        if not password or not user:
            continue
        values[f"pg-url-{role.lower()}-userinfo"] = f"{user}:{password}@{host}"
        values[f"pg-dsn-{role.lower()}-psycopg"] = (
            f"postgresql+psycopg://{user}:{password}@{host}:{port}/{database}"
        )
        values[f"pg-dsn-{role.lower()}-plain"] = (
            f"postgresql://{user}:{password}@{host}:{port}/{database}"
        )
    return values


def walk(root: Path) -> list[Path]:
    files: list[Path] = []
    for path in root.rglob("*"):
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        try:
            if path.is_file() and path.stat().st_size < 8 * 1024 * 1024:
                files.append(path)
        except OSError:
            continue
    return files


def redact(line: str, values: dict[str, str]) -> str:
    for value in values.values():
        if value:
            line = line.replace(value, "***REDACTED***")
    return line


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: scan_credentials.py <root> [extra_root ...]")
        return 2
    roots = [Path(item).resolve() for item in sys.argv[1:]]
    secret_dir = find_secret_dir(roots[0])
    values = real_values(secret_dir)
    print(f"secret_dir={secret_dir} secret_values={len(values)}")
    if not values:
        # 假绿保护：拿不到真实值就绝不能报 0 命中
        print("VERDICT=NO_SECRET_VALUES_SCANNED")
        return 3

    files: list[Path] = []
    for root in roots:
        files.extend(walk(root))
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
            try:
                shown = str(path)
            except OSError:  # pragma: no cover - 路径不可打印
                shown = "<unprintable>"
            if PATTERN.search(line):
                pattern_hits.append(f"{shown}:{number}: {redact(line.strip()[:160], values)}")
            for name, value in values.items():
                if value and value in line:
                    value_hits.append(
                        f"{shown}:{number}: [{name}] {redact(line.strip()[:160], values)}"
                    )

    print(f"scanned files={len(files)} chars={scanned_bytes}")
    print(f"real_value_hits={len(value_hits)} pattern_hits={len(pattern_hits)}")
    print("--- real value hits (must be 0) ---")
    for hit in value_hits:
        print(hit)
    print("--- pattern hits (identifiers / field names, informational) ---")
    for hit in pattern_hits[:50]:
        print(hit)
    if len(pattern_hits) > 50:
        print(f"... {len(pattern_hits) - 50} more")
    print("VERDICT=" + ("LEAK" if value_hits else "CLEAN"))
    return 0 if not value_hits else 1


if __name__ == "__main__":
    raise SystemExit(main())
