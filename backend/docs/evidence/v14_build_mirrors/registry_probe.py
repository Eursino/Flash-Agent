#!/usr/bin/env python3
"""Read-only Docker Registry v2 reachability probe (manifest + config blob)."""
from __future__ import annotations

import argparse
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

ACCEPT = ", ".join(
    [
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ]
)


def get(url: str, headers: dict[str, str] | None = None) -> tuple[int, float, bytes, dict[str, str], str]:
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    started = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=25) as response:
            body = response.read()
            return response.status, time.monotonic() - started, body, dict(response.headers), response.url
    except urllib.error.HTTPError as exc:
        body = exc.read()
        return exc.code, time.monotonic() - started, body, dict(exc.headers), exc.url


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("registry")
    parser.add_argument("repository")
    parser.add_argument("tag")
    args = parser.parse_args()

    base = f"https://{args.registry}"
    manifest_url = f"{base}/v2/{args.repository}/manifests/{args.tag}"
    auth_headers: dict[str, str] = {}
    status, elapsed, body, headers, effective = get(manifest_url, {"Accept": ACCEPT})
    print(f"manifest_initial\t{status}\t{elapsed:.6f}\t{len(body)}\t{effective}")
    if status == 401:
        challenge = next(
            (value for key, value in headers.items() if key.lower() == "www-authenticate"),
            "",
        )
        match = re.search(r'Bearer realm="([^"]+)",service="([^"]+)",scope="([^"]+)"', challenge)
        if not match:
            raise SystemExit(f"unsupported challenge: {challenge}")
        realm, service, scope = match.groups()
        query = urllib.parse.urlencode({"service": service, "scope": scope})
        token_status, token_elapsed, token_body, _, token_effective = get(f"{realm}?{query}")
        print(f"token\t{token_status}\t{token_elapsed:.6f}\t{len(token_body)}\t{token_effective}")
        token_data = json.loads(token_body)
        token = token_data.get("token") or token_data.get("access_token")
        if not token:
            raise SystemExit("token response has no token/access_token")
        auth_headers["Authorization"] = f"Bearer {token}"
        status, elapsed, body, headers, effective = get(
            manifest_url, {"Accept": ACCEPT, **auth_headers}
        )
        print(f"manifest_authorized\t{status}\t{elapsed:.6f}\t{len(body)}\t{effective}")
    if status != 200:
        raise SystemExit(f"manifest failed: HTTP {status}: {body[:200]!r}")

    manifest = json.loads(body)
    selected = manifest
    if "manifests" in manifest:
        candidates = [
            item for item in manifest["manifests"]
            if item.get("platform", {}).get("os") == "linux"
            and item.get("platform", {}).get("architecture") == "amd64"
        ]
        if not candidates:
            raise SystemExit("no linux/amd64 manifest in index")
        selected = candidates[0]
        digest = selected["digest"]
        status, elapsed, body, _, effective = get(
            f"{base}/v2/{args.repository}/manifests/{digest}",
            {"Accept": ACCEPT, **auth_headers},
        )
        print(f"manifest_amd64\t{status}\t{elapsed:.6f}\t{len(body)}\t{effective}")
        if status != 200:
            raise SystemExit(f"amd64 manifest failed: HTTP {status}")
        selected = json.loads(body)

    config_digest = selected["config"]["digest"]
    status, elapsed, body, _, effective = get(
        f"{base}/v2/{args.repository}/blobs/{config_digest}", auth_headers
    )
    print(f"config_blob\t{status}\t{elapsed:.6f}\t{len(body)}\t{effective}")
    if status != 200:
        raise SystemExit(f"config blob failed: HTTP {status}")
    config = json.loads(body)
    print(f"config_os_arch\t{config.get('os')}/{config.get('architecture')}\t{config_digest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
