#!/usr/bin/env python3
"""Compare FA-03 T02/T03 probe dumps, excluding only volatile prompt hashes."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

_VOLATILE_LEAVES = {
    ("t02", "profile", "wecom", "sha256"),
    ("t02", "profile", "equivalent", "prompt_hash"),
}


def _normalize(value: Any, path: tuple[str, ...] = ()) -> Any:
    if isinstance(value, dict):
        return {
            key: _normalize(item, (*path, key))
            for key, item in value.items()
            if (*path, key) not in _VOLATILE_LEAVES
        }
    if isinstance(value, list):
        return [_normalize(item, path) for item in value]
    return value


def canonical_bytes(value: Any) -> bytes:
    """Return stable UTF-8 JSON bytes after removing the two documented leaves."""
    return json.dumps(
        _normalize(value), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("before", type=Path)
    parser.add_argument("after", type=Path)
    args = parser.parse_args()
    before = canonical_bytes(json.loads(args.before.read_text(encoding="utf-8")))
    after = canonical_bytes(json.loads(args.after.read_text(encoding="utf-8")))
    equal = before == after
    print(json.dumps({
        "equal": equal,
        "before_sha256": hashlib.sha256(before).hexdigest(),
        "after_sha256": hashlib.sha256(after).hexdigest(),
    }, sort_keys=True))
    return 0 if equal else 1


if __name__ == "__main__":
    raise SystemExit(main())
