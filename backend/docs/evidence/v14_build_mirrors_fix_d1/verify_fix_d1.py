#!/usr/bin/env python3
"""D1 verification for MINOR-N1 and INFO-N2/N3.

Runs without Docker: checks the documentation copy against deploy/.env.example,
proves Dockerfile/compose instructions did not regress from 72958b9, and executes
the real pip RUN bodies with a trust-aware stub for the three required scenarios
plus the explicit-empty build-arg boundary.
"""
from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
DEPLOY = ROOT / "deploy"
BASE = "72958b9"
EXPECTED_BASE = "dockerproxy.net/library/python:3.13-slim"
EXPECTED_PIP = "https://mirrors.aliyun.com/pypi/simple"
EXPECTED_TRUSTED = "mirrors.aliyun.com"
EXPECTED_PG_IMAGE = "dockerproxy.net/pgvector/pgvector:pg16"
DOCKERFILES = ("Dockerfile.console", "Dockerfile.runtime", "Dockerfile.node")
OVERRIDES = (
    "FA_BASE_IMAGE",
    "FA_PIP_INDEX",
    "FA_PIP_TRUSTED_HOST",
    "FA_APT_MIRROR",
    "FA_PGDG_MIRROR",
    "FA_PGDG_KEY_URL",
    "FA_PG_MAJOR",
)
PIP_LINE = (
    'RUN pip install --no-cache-dir -i "${PIP_INDEX}" '
    '--trusted-host "${PIP_TRUSTED_HOST:-mirrors.aliyun.com}" -r requirements.txt'
)
SCENARIOS = {
    "domestic": {
        "PIP_INDEX": EXPECTED_PIP,
        "PIP_TRUSTED_HOST": EXPECTED_TRUSTED,
        "expected_trusted": EXPECTED_TRUSTED,
    },
    "international": {
        "PIP_INDEX": "https://pypi.org/simple",
        "PIP_TRUSTED_HOST": EXPECTED_TRUSTED,
        "expected_trusted": EXPECTED_TRUSTED,
    },
    "self_hosted_http": {
        "PIP_INDEX": "http://pypi.internal.example/simple",
        "PIP_TRUSTED_HOST": "pypi.internal.example",
        "expected_trusted": "pypi.internal.example",
    },
    "explicit_empty_build_arg": {
        "PIP_INDEX": EXPECTED_PIP,
        "PIP_TRUSTED_HOST": "",
        "expected_trusted": EXPECTED_TRUSTED,
    },
}


def git_show(path: str) -> str:
    return subprocess.run(
        ["git", "show", f"{BASE}:{path}"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def logical_instructions(text: str) -> list[str]:
    instructions: list[str] = []
    buffer = ""
    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        buffer += line[:-1] + " " if line.endswith("\\") else line
        if not line.endswith("\\"):
            instructions.append(buffer.strip())
            buffer = ""
    if buffer:
        raise AssertionError("dangling Dockerfile continuation")
    return instructions


def normalized_instructions(text: str) -> list[str]:
    return [
        "RUN <PIP_INSTALL>" if item.startswith("RUN pip install ") else item
        for item in logical_instructions(text)
    ]


def check_docs() -> None:
    env_example = (DEPLOY / ".env.example").read_text(encoding="utf-8")
    lines = env_example.splitlines()
    start_marker = "# ---- 构建源覆盖（留空即使用 compose/Dockerfile 国内默认；国际回退/自建 HTTP 源按需取消注释）----"
    start = lines.index(start_marker)
    end = lines.index("# FA_PG_MAJOR=", start) + 1
    block = "\n".join(lines[start:end]) + "\n"
    for name in OVERRIDES:
        assert block.count(f"# {name}=") == 1, f"env block missing/duplicate {name}"

    config = (ROOT / "docs/deployment/07_config_secrets.md").read_text(encoding="utf-8")
    assert block in config, "07_config_secrets.md §7.1 is not byte-identical to env build-source block"
    assert "## 7. `.env.example` 节选" in config
    assert "## 7. 完整 `.env.example`" not in config
    assert "以下 §7.1 为 compose 层模板的**节选**" in config
    assert "`FA_ALLOWED_ORIGINS`" in config
    assert "完整可用项以仓库 `deploy/.env.example` 为准" in config

    troubleshooting = (ROOT / "docs/deployment/09_troubleshooting.md").read_text(encoding="utf-8")
    match = re.search(r"### 5\.2 .*?(?=### 5\.3 )", troubleshooting, re.S)
    assert match, "09_troubleshooting.md §5.2 missing"
    section = match.group(0)
    assert "`PIP_TRUSTED_HOST` / `FA_PIP_TRUSTED_HOST`" in section
    print("PASS docs: §7.1 build-source block byte-identical (7/7 entries), excerpt labelled")
    print("PASS docs: troubleshooting §5.2 includes PIP_TRUSTED_HOST / FA_PIP_TRUSTED_HOST")


def check_compose() -> None:
    path = "deploy/docker-compose.yml"
    text = (DEPLOY / "docker-compose.yml").read_text(encoding="utf-8")
    assert text == git_show(path), "docker-compose.yml changed from 72958b9"
    data = yaml.safe_load(text)
    build_args = data["x-build-args"]
    console_args = data["x-console-build"]["args"]
    assert build_args["BASE_IMAGE"] == "${FA_BASE_IMAGE:-" + EXPECTED_BASE + "}"
    assert build_args["PIP_INDEX"] == "${FA_PIP_INDEX:-" + EXPECTED_PIP + "}"
    assert build_args["PIP_TRUSTED_HOST"] == "${FA_PIP_TRUSTED_HOST:-" + EXPECTED_TRUSTED + "}"
    assert console_args["APT_MIRROR"] == "${FA_APT_MIRROR:-https://mirrors.aliyun.com}"
    assert console_args["PGDG_MIRROR"] == "${FA_PGDG_MIRROR:-https://mirrors.cloud.tencent.com/postgresql/repos/apt}"
    assert console_args["PGDG_KEY_URL"] == "${FA_PGDG_KEY_URL:-https://mirrors.cloud.tencent.com/postgresql/repos/apt/ACCC4CF8.asc}"
    assert console_args["PG_MAJOR"] == "${FA_PG_MAJOR:-16}"
    assert data["services"]["postgres"]["image"] == "${FA_PG_IMAGE:-" + EXPECTED_PG_IMAGE + "}"
    for service in ("console", "mock-llm", "mock-mcp"):
        assert data["services"][service]["build"] == data["x-console-build"]
    for service in ("runtime", "node"):
        assert data["services"][service]["build"]["args"] == build_args
    print("PASS compose: byte-identical to 72958b9; YAML/anchors/7 FA_* overrides intact")


def check_dockerfiles() -> dict[str, str]:
    pip_lines: dict[str, str] = {}
    for name in DOCKERFILES:
        text = (DEPLOY / name).read_text(encoding="utf-8")
        instructions = logical_instructions(text)
        joined = "\n".join(instructions)
        assert PIP_LINE in instructions, f"{name}: missing empty-safe trusted-host fallback"
        assert f"ARG BASE_IMAGE={EXPECTED_BASE}" in joined
        assert "FROM ${BASE_IMAGE} AS base" in joined
        assert f"ARG PIP_INDEX={EXPECTED_PIP}" in joined
        assert f"ARG PIP_TRUSTED_HOST={EXPECTED_TRUSTED}" in joined
        assert normalized_instructions(text) == normalized_instructions(git_show(f"deploy/{name}")), (
            f"{name}: non-pip Dockerfile instructions changed from 72958b9"
        )
        pip_lines[name] = PIP_LINE
        print(f"PASS {name}: empty-safe fallback; all non-pip instructions unchanged")
    console = "\n".join(logical_instructions((DEPLOY / "Dockerfile.console").read_text(encoding="utf-8")))
    for expected in (
        "ARG APT_MIRROR=https://mirrors.aliyun.com",
        "ARG PGDG_MIRROR=https://mirrors.cloud.tencent.com/postgresql/repos/apt",
        "ARG PGDG_KEY_URL=https://mirrors.cloud.tencent.com/postgresql/repos/apt/ACCC4CF8.asc",
        "ARG PG_MAJOR=16",
    ):
        assert expected in console
    print("PASS six-source parameterization: defaults and override consumers intact")
    return pip_lines


def dry_run(pip_lines: dict[str, str]) -> int:
    shell = shutil.which("dash") or shutil.which("sh")
    assert shell, "no POSIX shell available"
    runs = 0
    with tempfile.TemporaryDirectory() as tmp:
        stub = Path(tmp) / "pip"
        stub.write_text(
            "#!/usr/bin/env python3\n"
            "import sys\n"
            "from urllib.parse import urlsplit\n"
            "args = sys.argv[1:]\n"
            "print('\\n'.join(args))\n"
            "expected = ['install', '--no-cache-dir', '-i', None, '--trusted-host', None, '-r', 'requirements.txt']\n"
            "if len(args) != len(expected) or args[:3] != expected[:3] or args[4] != '--trusted-host' or args[6:] != expected[6:]:\n"
            "    sys.exit(2)\n"
            "index, trusted = args[3], args[5]\n"
            "if not trusted or (index.startswith('http://') and trusted != urlsplit(index).hostname):\n"
            "    sys.exit(1)\n",
            encoding="utf-8",
        )
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
        for name, instruction in pip_lines.items():
            command = instruction.removeprefix("RUN ")
            for label, values in SCENARIOS.items():
                env = dict(
                    os.environ,
                    PIP_INDEX=values["PIP_INDEX"],
                    PIP_TRUSTED_HOST=values["PIP_TRUSTED_HOST"],
                    PATH=f"{tmp}:{os.environ['PATH']}",
                )
                result = subprocess.run(
                    [shell, "-c", command],
                    cwd=tmp,
                    env=env,
                    capture_output=True,
                    text=True,
                )
                assert result.returncode == 0, (
                    f"{name} {label}: exit={result.returncode} stderr={result.stderr}"
                )
                argv = result.stdout.splitlines()
                expected = [
                    "install",
                    "--no-cache-dir",
                    "-i",
                    values["PIP_INDEX"],
                    "--trusted-host",
                    values["expected_trusted"],
                    "-r",
                    "requirements.txt",
                ]
                assert argv == expected, f"{name} {label}: argv={argv}"
                runs += 1
                print(
                    f"PASS dryrun {name} {label}: exit=0 "
                    f"-i {values['PIP_INDEX']} --trusted-host {values['expected_trusted']}"
                )
    print(f"DRY_RUNS: {runs}/{len(DOCKERFILES) * len(SCENARIOS)} exit 0 (shell={shell})")
    return runs


def check_scope() -> None:
    changed = subprocess.run(
        ["git", "diff", "--name-only", BASE, "--", "."],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.splitlines()
    allowed = (
        "deploy/Dockerfile.console",
        "deploy/Dockerfile.runtime",
        "deploy/Dockerfile.node",
        "docs/deployment/07_config_secrets.md",
        "docs/deployment/09_troubleshooting.md",
        "docs/evidence/v14_build_mirrors_fix_d1/",
    )
    outside = [name for name in changed if not name.startswith(allowed)]
    assert not outside, f"out-of-scope changed files: {outside}"
    for forbidden in ("tests/", "console/", "runtime/", "shared/", "node/", "scripts/", "docs/contracts/"):
        assert not any(name.startswith(forbidden) for name in changed), f"forbidden path: {forbidden}"
    print(f"PASS scope: {len(changed)} tracked changed paths confined to D1 surface")


def main() -> int:
    check_docs()
    check_compose()
    pip_lines = check_dockerfiles()
    dry_run(pip_lines)
    check_scope()
    print("RESULT: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
