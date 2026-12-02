"""凭据零泄漏自检（v1.3.5 INTEGRATE）。

只把 ``secret/*.env`` 里**像凭据的键**（键名含 PASS/SECRET/TOKEN/KEY/CREDENTIAL，
值 ≥8 字符）当真值，扫描本卡改动文件 + 证据产物（含矩阵日志）。
命中只打印「文件 + 变量名」，绝不打印值本身。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[4]
BASE = "33d0040"


def locate_secret_dir() -> Path:
    for candidate in (REPO, *REPO.parents):
        if (candidate / "secret").is_dir():
            return candidate / "secret"
    raise SystemExit("未找到 secret/ 目录（扫描无效，拒绝假绿）")


def load_values(secret_dir: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for path in sorted(secret_dir.glob("*.env")):
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if len(value) < 8:
                continue
            if any(token in key for token in ("PASS", "SECRET", "TOKEN", "KEY", "CREDENTIAL")):
                values[value] = f"{path.name}:{key}"
    return values


def scan(paths: list[Path], values: dict[str, str]) -> list[tuple[str, str]]:
    hits: list[tuple[str, str]] = []
    for path in paths:
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for value, name in values.items():
            if value in text:
                hits.append((str(path), name))
    return hits


def main(argv: list[str]) -> int:
    secret_dir = locate_secret_dir()
    values = load_values(secret_dir)
    changed = subprocess.run(
        ["git", "diff", "--name-only", BASE], cwd=REPO, capture_output=True, text=True, check=True
    ).stdout.splitlines()
    untracked = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard"],
        cwd=REPO, capture_output=True, text=True, check=True,
    ).stdout.splitlines()
    names = [name for name in [*changed, *untracked] if not name.startswith("var/")]
    paths = [REPO / name for name in names] + [Path(item) for item in argv]
    hits = scan(paths, values)
    print(f"scanned_files={len(paths)} secret_values={len(values)}")
    if hits:
        print(f"verdict=LEAK hits={len(hits)}")
        for path, name in hits:
            print(f"  {path} <- {name}")
        return 1
    print("verdict=CLEAN hits=0")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
