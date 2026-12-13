#!/usr/bin/env python3
"""Static verification for v1.4 build-mirror parameterization."""
from __future__ import annotations

import re
import subprocess
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
EVIDENCE = Path(__file__).resolve().parent
DEPLOY = ROOT / "deploy"

EXPECTED_BASE = "dockerproxy.net/library/python:3.13-slim"
EXPECTED_PIP = "https://mirrors.aliyun.com/pypi/simple"
EXPECTED_APT = "https://mirrors.aliyun.com"
EXPECTED_PGDG = "https://mirrors.cloud.tencent.com/postgresql/repos/apt"
EXPECTED_PGDG_KEY = f"{EXPECTED_PGDG}/ACCC4CF8.asc"
EXPECTED_PG_IMAGE = "dockerproxy.net/pgvector/pgvector:pg16"

VALID_INSTRUCTIONS = {
    "ADD", "ARG", "CMD", "COPY", "ENTRYPOINT", "ENV", "EXPOSE", "FROM", "HEALTHCHECK",
    "LABEL", "MAINTAINER", "ONBUILD", "RUN", "SHELL", "STOPSIGNAL", "USER", "VOLUME", "WORKDIR",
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


def check_dockerfile(name: str) -> None:
    text = (DEPLOY / name).read_text(encoding="utf-8")
    instructions = logical_instructions(text)
    for instruction in instructions:
        keyword = instruction.split(None, 1)[0].upper()
        assert keyword in VALID_INSTRUCTIONS, f"{name}: invalid instruction {keyword}"
    joined = "\n".join(instructions)
    assert f"ARG BASE_IMAGE={EXPECTED_BASE}" in joined, f"{name}: BASE_IMAGE default"
    assert "FROM ${BASE_IMAGE} AS base" in joined, f"{name}: FROM does not consume BASE_IMAGE"
    assert f"ARG PIP_INDEX={EXPECTED_PIP}" in joined, f"{name}: PIP_INDEX default"
    assert 'RUN pip install --no-cache-dir -i "${PIP_INDEX}" --trusted-host mirrors.aliyun.com -r requirements.txt' in joined, f"{name}: pip install is not parameterized"
    assert "FROM python:3.13-slim" not in joined, f"{name}: direct Docker Hub base remains"
    print(f"PASS {name}: {len(instructions)} logical instructions; BASE_IMAGE/PIP_INDEX parameterized")


def resolve_interpolation(value: str, env: dict[str, str]) -> str:
    pattern = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*):-([^}]*)\}")

    def replace(match: re.Match[str]) -> str:
        name, default = match.groups()
        return env.get(name) or default

    return pattern.sub(replace, value)


def check_compose() -> None:
    text = (DEPLOY / "docker-compose.yml").read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    build_args = data["x-build-args"]
    console_args = data["x-console-build"]["args"]
    assert build_args["BASE_IMAGE"] == "${FA_BASE_IMAGE:-" + EXPECTED_BASE + "}"
    assert build_args["PIP_INDEX"] == "${FA_PIP_INDEX:-" + EXPECTED_PIP + "}"
    assert console_args["APT_MIRROR"] == "${FA_APT_MIRROR:-" + EXPECTED_APT + "}"
    assert console_args["PGDG_MIRROR"] == "${FA_PGDG_MIRROR:-" + EXPECTED_PGDG + "}"
    assert console_args["PGDG_KEY_URL"] == "${FA_PGDG_KEY_URL:-" + EXPECTED_PGDG_KEY + "}"
    assert console_args["PG_MAJOR"] == "${FA_PG_MAJOR:-16}"
    assert data["services"]["postgres"]["image"] == "${FA_PG_IMAGE:-" + EXPECTED_PG_IMAGE + "}"
    for service in ("console", "mock-llm", "mock-mcp"):
        assert data["services"][service]["build"] == data["x-console-build"]
    for service in ("runtime", "node"):
        assert data["services"][service]["build"]["args"] == build_args

    international = {
        "FA_BASE_IMAGE": "python:3.13-slim",
        "FA_PIP_INDEX": "https://pypi.org/simple",
        "FA_APT_MIRROR": "https://deb.debian.org",
        "FA_PGDG_MIRROR": "https://apt.postgresql.org/pub/repos/apt",
        "FA_PGDG_KEY_URL": "https://www.postgresql.org/media/keys/ACCC4CF8.asc",
        "FA_PG_IMAGE": "pgvector/pgvector:pg16",
    }
    assert resolve_interpolation(build_args["BASE_IMAGE"], international) == international["FA_BASE_IMAGE"]
    assert resolve_interpolation(build_args["PIP_INDEX"], international) == international["FA_PIP_INDEX"]
    assert resolve_interpolation(console_args["APT_MIRROR"], international) == international["FA_APT_MIRROR"]
    assert resolve_interpolation(console_args["PGDG_MIRROR"], international) == international["FA_PGDG_MIRROR"]
    assert resolve_interpolation(console_args["PGDG_KEY_URL"], international) == international["FA_PGDG_KEY_URL"]
    assert resolve_interpolation(data["services"]["postgres"]["image"], international) == international["FA_PG_IMAGE"]
    print("PASS docker-compose.yml: YAML parsed; defaults/anchors/FA_* overrides verified")


def check_apt_rewrite() -> None:
    source = (EVIDENCE / "base_sources.deb822").read_text(encoding="utf-8")
    for mirror, expected_debian, expected_security in (
        (EXPECTED_APT, f"{EXPECTED_APT}/debian", f"{EXPECTED_APT}/debian-security"),
        ("https://deb.debian.org", "https://deb.debian.org/debian", "https://deb.debian.org/debian-security"),
    ):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "debian.sources"
            path.write_text(source, encoding="utf-8")
            subprocess.run(
                [
                    "sed", "-i",
                    "-e", f"s|https\\?://deb.debian.org/debian|{mirror}/debian|g",
                    "-e", f"s|https\\?://security.debian.org/debian-security|{mirror}/debian-security|g",
                    str(path),
                ],
                check=True,
            )
            rewritten = path.read_text(encoding="utf-8")
            assert f"URIs: {expected_debian}\n" in rewritten
            assert f"URIs: {expected_security}\n" in rewritten
            if mirror == EXPECTED_APT:
                assert "deb.debian.org" not in rewritten
            print(f"PASS apt rewrite: {mirror}")


def main() -> int:
    for name in ("Dockerfile.console", "Dockerfile.runtime", "Dockerfile.node"):
        check_dockerfile(name)
    console = (DEPLOY / "Dockerfile.console").read_text(encoding="utf-8")
    assert f"ARG APT_MIRROR={EXPECTED_APT}" in console
    assert f"ARG PGDG_MIRROR={EXPECTED_PGDG}" in console
    assert f"ARG PGDG_KEY_URL={EXPECTED_PGDG_KEY}" in console
    assert "ARG PG_MAJOR=16" in console
    assert "http://apt.postgresql.org/pub/repos/apt" not in console
    assert "https://www.postgresql.org/media/keys/ACCC4CF8.asc" not in console
    print("PASS Dockerfile.console: APT/PGDG/PG_MAJOR parameterized; no direct international defaults")
    check_compose()
    check_apt_rewrite()
    print("RESULT: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
