"""W3-5c 证据零泄漏自检：把 secret/*.env 里的**实际值**拿去扫证据目录。

不做「按关键字 grep」——那只能证明没有明显的 ``PASSWORD=`` 形态；这里直接拿真值
匹配，命中即打印**文件名:行号**（值本身仍不打印），用于证明证据/日志里不含凭据。

用法：
    <venv>/bin/python docs/evidence/v11_w3_5b/scripts/leak_check.py [证据目录...]
输出：
    leak_check: files=<n> values=<n> hits=<n>       # hits=0 即零泄漏
"""

from __future__ import annotations

import sys
from pathlib import Path

SECRET_DIR = Path("/opt/data/projects/flash-agent/secret")
#: 需要自检的敏感键（只扫**口令**；用户名/主机名属标识符，证据里出现是可接受的）。
KEYS = (
    "PG_OWNER_PASSWORD",
    "PG_APP_PASSWORD",
    "PG_BACKUP_PASSWORD",
)
#: 短于此长度的值不参与匹配（避免 "postgres"/"5432" 这类通用词误报）。
MIN_LEN = 6


def secret_values() -> list[str]:
    values: list[str] = []
    for env_file in sorted(SECRET_DIR.glob("*.env")):
        for line in env_file.read_text(errors="replace").splitlines():
            if "=" not in line or line.strip().startswith("#"):
                continue
            key, value = line.split("=", 1)
            if key.strip() in KEYS:
                value = value.strip()
                if len(value) >= MIN_LEN and value not in values:
                    values.append(value)
    return values


def scan(roots: list[Path], values: list[str]) -> tuple[int, int]:
    files = 0
    hits = 0
    for root in roots:
        targets = [root] if root.is_file() else sorted(root.rglob("*"))
        for path in targets:
            if not path.is_file() or path.suffix in {".pyc", ".gz", ".zip"}:
                continue
            files += 1
            try:
                text = path.read_text(errors="replace")
            except OSError:
                continue
            for lineno, line in enumerate(text.splitlines(), start=1):
                for value in values:
                    if value in line:
                        hits += 1
                        print(f"HIT {path}:{lineno}")
                        break
    return files, hits


def main(argv: list[str]) -> int:
    default_root = Path(__file__).resolve().parents[1]
    roots = [Path(arg) for arg in argv[1:]] or [default_root]
    values = secret_values()
    files, hits = scan(roots, values)
    files -= 0
    # 本脚本自身持有 KEYS 常量（不含值），不会命中；误差方向安全。
    print(f"leak_check: files={files} values={len(values)} hits={hits}")
    return 0 if hits == 0 else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
