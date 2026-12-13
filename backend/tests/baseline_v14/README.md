# FA-01 v1.4.0 M0 baseline

This directory captures **v1.3.5 behavior at `f0f220a`**. FA-04 has since flipped
the zero-budget / length / EOF cases to require safe termination; other known
defects remain baseline assertions owned by FA-02/05/09/11.

## Re-run

From the backend repository root, with its development virtualenv:

```bash
PYTHONPATH="$PWD" .venv/bin/python -m pytest tests/baseline_v14/ -v
FA01_RECORD_EVIDENCE=1 PYTHONPATH="$PWD" .venv/bin/python -m pytest tests/baseline_v14/ -v
```

The harness starts two loopback-only in-process HTTP servers: an OpenAI-compatible
provider double and a read-only MCP ERP double. It never connects to a real model,
WeCom, ERP, Console, or other external service. No Docker container is used.
`make_erp_app(seed=N)` makes the dynamic `PO-xxxxxxxx` reproducible; the default
uses `secrets.randbelow` per session. The provider derives its actions from actual
visible tools and prior tool receipts, not a hard-coded contract answer.

## Method and boundaries

The fixture sets `FA_ALLOW_INSECURE_INTERNAL=1` only inside the pytest process so
`POST /v1/execute` can be exercised in-process. Without it, internal authentication
fails closed. Consequently the direct API group does **not** cover internal auth;
the flag must not be inherited by production or treated as an auth test. FA-03/FA-07
reusing this harness need their own authenticated/internal-auth regression coverage.

## Cases

| File | Coverage |
|---|---|
| `test_baseline.py` | L4 no tools / L4 explicit tools / WeCom fast_tool / WeCom complex / direct API messages-only |
| `test_characterization.py` | zero-budget honored, length/EOF incomplete, alphabetical truncation, MCP double discovery, seeded/random fixtures, FA-05 variants |

`wrong_id`, `no_contract`, and `ambiguous` ERP variants are independent fixtures for
FA-05. Local execution and HTTP tools are disabled; only the two ERP read-only tools
are authorized.

## Evidence

`docs/evidence/v14_fa01_baseline/*.json` contains one redacted per-round snapshot for
each end-to-end case: tools count/choice, roles, response tool calls/arguments,
tool receipts, finish reason, measured reasoning bytes, effective budget, Profile marker,
vendor reasoning-patch and reasoning-effort presence, receipt-match verdict, ERP calls,
and outcome. Dynamic PO numbers are normalized to `PO-<DYNAMIC>` after computing
`answer_matches_receipt` from the real values; timings/credentials are excluded.
The provider's true `finish_reason` is recorded, including the EOF case's `null`.

Before committing evidence, scan **all files** with real secret values parsed from
`secret/pg.env` (not just variable names):

```bash
python3 tests/baseline_v14/scripts/scan_fa01_evidence.py
```

The scan is read-only for evidence: it checks all evidence files, including
`secret_scan.json`, and exits nonzero on a hit without redacting or rewriting evidence.
Only `secret_scan.json` itself is written. Credential material means the three
`PASSWORD` values in `secret/pg.env`; database/user/TLS settings are not secrets.
Current baseline: **12 files / 3 credential values / 0 hits**.
Evidence is regenerated only with `FA01_RECORD_EVIDENCE=1`;
ordinary pytest runs do not modify the repository.
