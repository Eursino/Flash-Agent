"""本卡证据零泄漏自检（FIX-J3-P1）。

用本地 ``secret/*.env`` 与项目 ``.env`` 里的**真实取值**扫描本卡全部产物（代码/测试/文档/
证据/日志），只打印命中的 ``文件:行号``，绝不打印命中片段或口令本身。
``verdict=NONE`` = 零泄漏。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]          # backend/flash-agent-backend
PROJECT = ROOT.parents[1]                          # projects/flash-agent
EVIDENCE = ROOT / "docs" / "evidence" / "v11_fix_j3_p1"
SECRET_DIR = PROJECT / "secret"

#: 太短/占位符形态的值不作为口令（否则会误报满屏）
_MIN_LEN = 8
_IGNORE = {"true", "false", "none", "null", "changeme", "development"}

CHANGED = [
    ROOT / "runtime" / "channels" / "manager.py",
    ROOT / "runtime" / "service.py",
    ROOT / "console" / "main.py",
    ROOT / "node" / "service.py",
    ROOT / "shared" / "logging_setup.py",
    ROOT / "deploy" / "Dockerfile.runtime",
    ROOT / "deploy" / "Dockerfile.console",
    ROOT / "deploy" / "Dockerfile.node",
    ROOT / "deploy" / "docker-compose.yml",
    ROOT / "tests" / "test_fix_j3_p1_channel_hot_reload.py",
    ROOT / "docs" / "fix_log_backend_v11_j3p1_20261126.md",
]


def load_secret_values() -> list[tuple[str, str]]:
    """返回 ``[(来源文件名, 取值)]``；来源只用于报错定位，不参与匹配输出。

    只取**看起来是凭据**的键（PASSWORD/SECRET/TOKEN/KEY/PASS），否则 PG_HOST、
    PG_DATABASE=flashagent 这类普通配置会造成满屏误报。
    """
    secret_markers = ("PASSWORD", "SECRET", "TOKEN", "KEY", "PASS")
    values: list[tuple[str, str]] = []
    candidates = [SECRET_DIR / name for name in
                  ("pg.env", "ssh.env", "wecom.env", "real-llm.env", "test.env")]
    candidates.append(PROJECT / ".env")
    for path in candidates:
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            name, _, value = line.partition("=")
            if not any(marker in name.upper() for marker in secret_markers):
                continue
            value = value.strip().strip('"').strip("'")
            if len(value) < _MIN_LEN or value.lower() in _IGNORE:
                continue
            # 脱敏占位（***、<...>）不是真值
            if "***" in value or value.startswith("<") or value.endswith("..."):
                continue
            values.append((path.name, value))
    # 同样的值可能出现在多个 env 文件里，去重但保留首个来源
    deduped: dict[str, str] = {}
    for source, value in values:
        deduped.setdefault(value, source)
    return [(source, value) for value, source in deduped.items()]


def iter_files() -> list[Path]:
    paths: list[Path] = []
    if EVIDENCE.exists():
        paths.extend(path for path in EVIDENCE.rglob("*") if path.is_file())
    paths.extend(path for path in CHANGED if path.is_file())
    return paths


def main() -> int:
    secrets = load_secret_values()
    hits: list[str] = []
    scanned = 0
    for path in iter_files():
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        scanned += 1
        for line_no, line in enumerate(text.splitlines(), start=1):
            for _, value in secrets:
                if value in line:
                    hits.append(f"{path.relative_to(ROOT)}:{line_no}")
                    break
    print(f"scanned_files={scanned} secret_values={len(secrets)} hits={len(hits)}")
    for hit in sorted(set(hits)):
        print("HIT", hit)
    print("verdict=" + ("NONE" if not hits else "LEAK"))
    return 0 if not hits else 1


if __name__ == "__main__":
    sys.exit(main())
