#!/usr/bin/env python3
"""Read-only scan of FA-02 evidence against actual pg.env PASSWORD values."""
from __future__ import annotations

import json
import sys
from pathlib import Path

EVIDENCE = Path(__file__).resolve().parent
SECRET_ENV = Path(sys.argv[1]) if len(sys.argv) > 1 else Path('/opt/data/projects/flash-agent/secret/pg.env')


def scan_evidence() -> dict:
    values = set()
    for raw in SECRET_ENV.read_text(encoding='utf-8').splitlines():
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        value = value.strip().strip("'\"")
        if key.strip().endswith('PASSWORD') and len(value) >= 4:
            values.add(value)
    if not values:
        raise SystemExit('No PASSWORD values found; scan refused')
    files = sorted(path for path in EVIDENCE.rglob('*') if path.is_file())
    matches = []
    for path in files:
        text = path.read_text(encoding='utf-8')
        for value in values:
            if value in text:
                matches.append({'file': path.name, 'variable_value_redacted': True})
    return {'files_scanned': len(files), 'secret_values_checked': len(values),
            'matches': matches, 'match_count': len(matches),
            'result': 'PASS' if not matches else 'FAIL'}


if __name__ == '__main__':
    report = scan_evidence()
    print(json.dumps(report, ensure_ascii=False))
    raise SystemExit(1 if report['match_count'] else 0)
