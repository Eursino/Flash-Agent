"""本卡证据零泄漏自检（v1.1.1 FIX-D9）。

用 ``secret/*.env`` 与项目 ``.env`` 里的**真实取值**扫描本卡全部产物（改动源码/测试/
契约/工程日志/证据日志/JUnit/scratch 日志），只打印命中的 ``文件:行号``，绝不打印
命中片段或口令本身。``verdict=NONE`` = 零泄漏。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]          # 仓库根（在隔离 worktree 里运行同样成立）
#: 项目根：优先按「存在 secret/ 目录」的祖先推断（标准 checkout），否则回落到固定路径
#: （本卡在 cache/scratch 的 worktree 里运行，祖先链上没有项目根）。
PROJECT = next(
    (parent for parent in ROOT.parents if (parent / "secret").is_dir()),
    Path("/opt/data/projects/flash-agent"),
)
EVIDENCE = ROOT / "docs" / "evidence" / "v1.1.1_fix_d9"
SCRATCH = Path("/opt/data/profiles/backend_dev/cache/scratch")
SECRET_DIR = PROJECT / "secret"

#: 太短/占位符形态的值不作为口令（否则会误报满屏）
_MIN_LEN = 8
_IGNORE = {"true", "false", "none", "null", "changeme", "development"}

CHANGED = [
    ROOT / "runtime" / "channels" / "wecom.py",
    ROOT / "shared" / "protocols" / "channel_schema.py",
    ROOT / "console" / "api" / "routes" / "resources.py",
    ROOT / "console" / "services" / "resource_service.py",
    ROOT / "docs" / "contracts" / "openapi.json",
    ROOT / "docs" / "fix_log_backend_v1.1.1_fix_d9_20261127.md",
    ROOT / "tests" / "test_fix_d9_open_whitelist.py",
    ROOT / "tests" / "test_wecom_channel.py",
    ROOT / "tests" / "test_wecom_runtime_wiring.py",
    ROOT / "tests" / "test_aud004_005_review_r1_fixes.py",
    ROOT / "tests" / "test_audit_aud004_005.py",
    PROJECT / "docs" / "contracts" / "openapi.json",
    PROJECT / "docs" / "requirements_coverage_audit.md",
]

#: 本卡 scratch 日志（矩阵/定点复跑/基线树）也在扫描面内：那里最容易残留真口令
SCRATCH_GLOBS = ("d9_*.log", "t_base.log", "t1.log", "t2.log", "t3.log")


def load_secret_values() -> list[tuple[str, str]]:
    """返回 ``[(来源文件名, 取值)]``；来源只用于报错定位，不参与匹配输出。"""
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
            if "***" in value or value.startswith("<") or value.endswith("..."):
                continue
            values.append((path.name, value))
    deduped: dict[str, str] = {}
    for source, value in values:
        deduped.setdefault(value, source)
    return [(source, value) for value, source in deduped.items()]


def iter_files() -> list[Path]:
    paths: list[Path] = []
    if EVIDENCE.exists():
        paths.extend(path for path in EVIDENCE.rglob("*") if path.is_file())
    paths.extend(path for path in CHANGED if path.is_file())
    for pattern in SCRATCH_GLOBS:
        paths.extend(path for path in SCRATCH.glob(pattern) if path.is_file())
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
                    hits.append(f"{path}:{line_no}")
                    break
    print(f"scanned_files={scanned} secret_values={len(secrets)} hits={len(hits)}")
    for hit in sorted(set(hits)):
        print("HIT", hit)
    print("verdict=" + ("NONE" if not hits else "LEAK"))
    return 0 if not hits else 1


if __name__ == "__main__":
    sys.exit(main())
