"""凭据零泄漏自检：用真实 secret 取值扫描本卡改动面 + 证据包。

读取 ``/opt/data/projects/flash-agent/secret/*.env`` 里的**真实取值**（长度 ≥ 8，
跳过变量名/空值/明显占位），在目标文件集合里逐字节比对；命中即打印文件与取值前缀
（只打印前 4 字符 + 长度，绝不打印完整取值）并以退出码 1 失败。

用法：
    python scripts/leak_check.py <file-or-dir> [...]
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

SECRET_DIR = Path("/opt/data/projects/flash-agent/secret")
#: 这些取值太短/太通用，逐字节扫会误报（如 "0"、"true"、host 名）。
MIN_LEN = 8
SKIP_VALUES = {
    "postgres", "localhost", "127.0.0.1", "disable", "require", "flashagent",
    "postgresql", "present", "warn", "true", "false", "none", "admin",
}
PAIR_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")
#: 这些变量不是口令（用户名/库名/主机/端口/账号标识），逐字节扫只会误报。
NON_SECRET_NAME_RE = re.compile(
    r"(USER|USERNAME|_DB|DATABASE|HOST|PORT|NAME|EMAIL|ORIGIN|_URL|ACCOUNT|TENANT)$",
    re.IGNORECASE,
)


def secret_values() -> list[tuple[str, bytes]]:
    values: dict[str, str] = {}
    for env_file in sorted(SECRET_DIR.glob("*.env")):
        for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            match = PAIR_RE.match(line)
            if not match or line.lstrip().startswith("#"):
                continue
            name, raw = match.group(1), match.group(2)
            value = raw.strip().strip('"').strip("'")
            if NON_SECRET_NAME_RE.search(name):
                continue
            if len(value) < MIN_LEN or value.lower() in SKIP_VALUES:
                continue
            # URL / PEM / 说明性文本不是「一个口令」，跳过（它们本身含多处结构）。
            if value.startswith(("http://", "https://", "ssh-", "-----", "/", "wss://")):
                continue
            values.setdefault(value, f"{env_file.name}:{name}")
    return [(origin, value.encode()) for value, origin in values.items()]


def iter_files(targets: list[str]) -> list[Path]:
    files: list[Path] = []
    for target in targets:
        path = Path(target)
        if path.is_dir():
            files.extend(p for p in path.rglob("*") if p.is_file())
        elif path.is_file():
            files.append(path)
    return files


def main(argv: list[str]) -> int:
    targets = argv[1:]
    if not targets:
        print("用法: leak_check.py <file-or-dir> [...]", file=sys.stderr)
        return 2
    secrets = secret_values()
    files = iter_files(targets)
    hits = 0
    scanned = 0
    for path in files:
        try:
            blob = path.read_bytes()
        except OSError as exc:
            print(f"SKIP {path}: {exc}")
            continue
        scanned += len(blob)
        for origin, value in secrets:
            if value in blob:
                hits += 1
                print(f"HIT {path} <- {origin} (value {value[:4].decode(errors='replace')}…"
                      f" len={len(value)})")
    print(f"scanned: {len(files)} files / {scanned} bytes; secrets checked: {len(secrets)}; "
          f"hits: {hits}")
    return 1 if hits else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
