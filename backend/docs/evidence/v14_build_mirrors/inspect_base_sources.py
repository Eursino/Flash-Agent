#!/usr/bin/env python3
"""Inspect apt source files in the selected Python base image without Docker."""
from __future__ import annotations

import json
import tarfile
import urllib.request

REGISTRY = "https://dockerproxy.net"
REPOSITORY = "library/python"
TAG = "3.13-slim"
ACCEPT = ", ".join([
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
])
TARGETS = {
    "etc/apt/sources.list",
    "etc/apt/sources.list.d/debian.sources",
}


def fetch_json(url: str) -> dict:
    request = urllib.request.Request(url, headers={"Accept": ACCEPT})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


manifest = fetch_json(f"{REGISTRY}/v2/{REPOSITORY}/manifests/{TAG}")
if "manifests" in manifest:
    selected = next(
        item for item in manifest["manifests"]
        if item.get("platform", {}).get("os") == "linux"
        and item.get("platform", {}).get("architecture") == "amd64"
    )
    manifest = fetch_json(f"{REGISTRY}/v2/{REPOSITORY}/manifests/{selected['digest']}")

found = 0
for layer in manifest["layers"]:
    url = f"{REGISTRY}/v2/{REPOSITORY}/blobs/{layer['digest']}"
    with urllib.request.urlopen(url, timeout=60) as response:
        with tarfile.open(fileobj=response, mode="r|*") as archive:
            for member in archive:
                name = member.name.lstrip("./")
                if name in TARGETS and member.isfile():
                    extracted = archive.extractfile(member)
                    if extracted is None:
                        continue
                    content = extracted.read().decode("utf-8")
                    print(f"=== layer={layer['digest']} size={layer['size']} file={name} ===")
                    print(content, end="" if content.endswith("\n") else "\n")
                    found += 1
    if found == len(TARGETS):
        break

print(f"found_files={found}")
raise SystemExit(0 if found else 1)
