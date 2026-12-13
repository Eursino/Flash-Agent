#!/usr/bin/env python3
"""R1 verification for build-mirror MINOR-1/2/3 and INFO-2/3.

Runs without Docker: parses Dockerfile/compose, compares safety-critical
instructions with fb75352, and executes the real pip RUN body against a stub pip
for domestic, international, and self-hosted HTTP scenarios.
"""
from __future__ import annotations

import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
DEPLOY = ROOT / "deploy"
EVIDENCE = Path(__file__).resolve().parent
BASELINE = "fb75352"

EXPECTED_BASE = "dockerproxy.net/library/python:3.13-slim"
EXPECTED_PIP = "https://mirrors.aliyun.com/pypi/simple"
EXPECTED_TRUSTED = "mirrors.aliyun.com"
EXPECTED_PG_IMAGE = "dockerproxy.net/pgvector/pgvector:pg16"
DOCKERFILES = ("Dockerfile.console", "Dockerfile.runtime", "Dockerfile.node")

SCENARIOS = {
    "domestic": {
        "PIP_INDEX": EXPECTED_PIP,
        "PIP_TRUSTED_HOST": EXPECTED_TRUSTED,
    },
    "international": {
        "PIP_INDEX": "https://pypi.org/simple",
        "PIP_TRUSTED_HOST": EXPECTED_TRUSTED,
    },
    "self_hosted_http": {
        "PIP_INDEX": "http://pypi.internal.example/simple",
        "PIP_TRUSTED_HOST": "pypi.internal.example",
    },
}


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


def baseline_text(path: str) -> str:
    return subprocess.run(
        ["git", "show", f"{BASELINE}:{path}"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def safety_snapshot(text: str) -> list[str]:
    selected: list[str] = []
    for instruction in logical_instructions(text):
        keyword = instruction.split(None, 1)[0].upper()
        if keyword in {"USER", "HEALTHCHECK", "EXPOSE", "CMD"}:
            selected.append(instruction)
        elif "PG_MAJOR" in instruction or "entrypoint-console.sh" in instruction:
            selected.append(instruction)
    return selected


def check_dockerfile(name: str) -> str:
    path = DEPLOY / name
    text = path.read_text(encoding="utf-8")
    instructions = logical_instructions(text)
    joined = "\n".join(instructions)
    assert f"ARG BASE_IMAGE={EXPECTED_BASE}" in joined, f"{name}: BASE_IMAGE default"
    assert "FROM ${BASE_IMAGE} AS base" in joined, f"{name}: FROM consumes BASE_IMAGE"
    assert f"ARG PIP_INDEX={EXPECTED_PIP}" in joined, f"{name}: PIP_INDEX default"
    assert f"ARG PIP_TRUSTED_HOST={EXPECTED_TRUSTED}" in joined, f"{name}: trusted-host default"
    expected_pip = (
        'RUN pip install --no-cache-dir -i "${PIP_INDEX}" '
        '--trusted-host "${PIP_TRUSTED_HOST}" -r requirements.txt'
    )
    assert expected_pip in joined, f"{name}: pip trusted-host is not parameterized"
    assert "--trusted-host mirrors.aliyun.com" not in joined, f"{name}: hardcoded trusted-host remains"
    assert safety_snapshot(text) == safety_snapshot(baseline_text(f"deploy/{name}")), (
        f"{name}: safety-critical instructions changed"
    )
    pip_line = next(item for item in instructions if item.startswith("RUN pip install"))
    print(f"PASS {name}: ARG defaults + pip parameterization + safety snapshot unchanged")
    return pip_line


def resolve_interpolation(value: str, env: dict[str, str]) -> str:
    pattern = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*):-([^}]*)\}")

    def replace(match: re.Match[str]) -> str:
        name, default = match.groups()
        return env.get(name) or default

    return pattern.sub(replace, value)


def check_compose() -> dict[str, str]:
    text = (DEPLOY / "docker-compose.yml").read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    build_args = data["x-build-args"]
    console_args = data["x-console-build"]["args"]
    assert build_args["BASE_IMAGE"] == "${FA_BASE_IMAGE:-" + EXPECTED_BASE + "}"
    assert build_args["PIP_INDEX"] == "${FA_PIP_INDEX:-" + EXPECTED_PIP + "}"
    assert build_args["PIP_TRUSTED_HOST"] == "${FA_PIP_TRUSTED_HOST:-" + EXPECTED_TRUSTED + "}"
    assert console_args["PIP_TRUSTED_HOST"] == build_args["PIP_TRUSTED_HOST"]
    assert data["services"]["postgres"]["image"] == "${FA_PG_IMAGE:-" + EXPECTED_PG_IMAGE + "}"
    for service in ("console", "mock-llm", "mock-mcp"):
        assert data["services"][service]["build"] == data["x-console-build"]
    for service in ("runtime", "node"):
        assert data["services"][service]["build"]["args"] == build_args

    assert resolve_interpolation(build_args["PIP_INDEX"], {}) == EXPECTED_PIP
    assert resolve_interpolation(build_args["PIP_TRUSTED_HOST"], {}) == EXPECTED_TRUSTED
    for label, values in SCENARIOS.items():
        compose_env = {
            "FA_PIP_INDEX": values["PIP_INDEX"],
            "FA_PIP_TRUSTED_HOST": values["PIP_TRUSTED_HOST"],
        }
        assert resolve_interpolation(build_args["PIP_INDEX"], compose_env) == values["PIP_INDEX"]
        assert resolve_interpolation(build_args["PIP_TRUSTED_HOST"], compose_env) == values[
            "PIP_TRUSTED_HOST"
        ]
        print(
            f"PASS compose {label}: PIP_INDEX={values['PIP_INDEX']} "
            f"PIP_TRUSTED_HOST={values['PIP_TRUSTED_HOST']}"
        )
    print("PASS docker-compose.yml: YAML/anchors/defaults/FA_* interpolation")
    return build_args


def check_docs() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert EXPECTED_PG_IMAGE in readme and "FA_PG_IMAGE" in readme
    env_example = (DEPLOY / ".env.example").read_text(encoding="utf-8")
    assert f"# FA_PG_IMAGE={EXPECTED_PG_IMAGE}" in env_example
    assert "# FA_PG_IMAGE=pgvector/pgvector:pg16" not in env_example
    required = (
        "FA_BASE_IMAGE",
        "FA_PIP_INDEX",
        "FA_PIP_TRUSTED_HOST",
        "FA_APT_MIRROR",
        "FA_PGDG_MIRROR",
        "FA_PGDG_KEY_URL",
        "FA_PG_MAJOR",
    )
    for name in required:
        assert f"# {name}=" in env_example, f".env.example missing {name}"
    prerequisites = (ROOT / "docs/deployment/01_prerequisites.md").read_text(encoding="utf-8")
    assert "与 `dockerproxy.net/pgvector/pgvector:pg16` 里的" in prerequisites
    assert "PIP_TRUSTED_HOST` / `FA_PIP_TRUSTED_HOST" in prerequisites
    daocloud = (ROOT / "docs/evidence/v14_build_mirrors/daocloud_probe.tsv").read_text(
        encoding="utf-8"
    )
    assert daocloud.count("X-Amz-*=<redacted>") == 2
    for marker in ("X-Amz-" + "Signature=", "X-Amz-" + "Credential=", "X-Amz-" + "Date=", "X-Amz-" + "Expires="):
        assert marker not in daocloud, f"daocloud evidence still contains {marker}"
    print("PASS docs: README/.env.example defaults + 7 override entries + INFO-2/3")


def dry_run(pip_lines: dict[str, str]) -> int:
    runs = 0
    with tempfile.TemporaryDirectory() as tmp:
        stub = Path(tmp) / "pip"
        stub.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n', encoding="utf-8")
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
                    ["sh", "-c", command],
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
                    values["PIP_TRUSTED_HOST"],
                    "-r",
                    "requirements.txt",
                ]
                assert argv == expected, f"{name} {label}: argv={argv}"
                runs += 1
                print(
                    f"PASS dryrun {name} {label}: exit=0 "
                    f"-i {values['PIP_INDEX']} --trusted-host {values['PIP_TRUSTED_HOST']}"
                )
    return runs


def check_scope() -> None:
    changed = subprocess.run(
        ["git", "diff", "--name-only", BASELINE, "--", "."],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.splitlines()
    allowed = (
        "README.md",
        "deploy/.env.example",
        "deploy/Dockerfile.",
        "deploy/docker-compose.yml",
        "docs/deployment/01_prerequisites.md",
        "docs/evidence/v14_build_mirrors/daocloud_probe.tsv",
        "docs/evidence/v14_build_mirrors_fix_r1/",
    )
    outside = [name for name in changed if not name.startswith(allowed)]
    assert not outside, f"out-of-scope changed files: {outside}"
    for forbidden in ("tests/", "console/", "runtime/", "shared/", "node/", "scripts/", "docs/contracts/"):
        assert not any(name.startswith(forbidden) for name in changed), f"forbidden path: {forbidden}"
    print(f"PASS scope: {len(changed)} changed paths confined to review-fix surface")


def main() -> int:
    pip_lines = {name: check_dockerfile(name) for name in DOCKERFILES}
    console = (DEPLOY / "Dockerfile.console").read_text(encoding="utf-8")
    assert "ARG APT_MIRROR=https://mirrors.aliyun.com" in console
    assert "ARG PGDG_MIRROR=https://mirrors.cloud.tencent.com/postgresql/repos/apt" in console
    assert "ARG PGDG_KEY_URL=https://mirrors.cloud.tencent.com/postgresql/repos/apt/ACCC4CF8.asc" in console
    assert "ARG PG_MAJOR=16" in console
    check_compose()
    check_docs()
    runs = dry_run(pip_lines)
    check_scope()
    print(f"DRY_RUNS: {runs}/{len(DOCKERFILES) * len(SCENARIOS)} exit 0")
    print("RESULT: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
