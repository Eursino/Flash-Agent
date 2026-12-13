# FA-01 baseline evidence

- Baseline: backend `main` at `f0f220a` (v1.3.5)
- Branch: `v1.4/fa01-baseline`
- Method: real Runtime/FlashRunner/Provider/MCP code with loopback in-process HTTP doubles
- External services: none; Docker containers: none

## Measured results

| Command | Result |
|---|---|
| `tests/baseline_v14/ -v` | **19 passed**, 1 third-party Starlette/httpx deprecation warning |
| `tests/test_runtime_runner.py tests/test_context_budget.py -v` | **36 passed**, same warning |
| Actual pg.env secret-value scan | **12 files**, 3 PASSWORD values, **0 matches** |

Eight redacted per-round JSON snapshots (items 6–8 reflect the post-FA-04 behavior):

1. `l4_complex_without_tools`: `[0]`, 1 model / 0 tool batches, old `passed=true`
2. `l4_complex_explicit_tools`: `[2,2,2]`, 3 / 2, dynamic contract answer, `passed=true`
3. `wecom_fast_tool_partial`: `[2,0]`, second round `tool_choice=none`, 2 / 1, only C42, completed
4. `wecom_complex_complete`: `[2,2,2]`, 3 / 2, dynamic contract answer, completed, two initialize + tools/list discoveries
5. `direct_api_messages_only`: `[0]`, actual mode fast_tool, 1 / 0
6. `zero_budget_honored`: explicit 0 keeps actual tool-round limit 0, no tool batches execute
7. `stream_length_incomplete`: non-empty `finish_reason=length` is incomplete / `output_truncated`
8. `stream_eof_incomplete`: non-empty SSE, no finish reason and no `[DONE]`, provider EOF `null`, incomplete / `stream_incomplete`

FA-04 已翻转 6–8（zero_budget_honored / stream_length_incomplete / stream_eof_incomplete），见 docs/evidence/v14_fa04_termination/

Other characterization assertions: 65 alphabetically earlier tools exclude both ERP targets with
`over_max_tools` at the default limit 16; seeded contract numbers are reproducible and unseeded
numbers are random; wrong-ID/no-contract/ambiguous-customer fixtures are independently usable by FA-05.

`pytest.log` and `regression.log` are the actual verbose command outputs.
`secret_scan.json` is the real secret-value scan report (read-only evidence scan, including
the report itself). Dynamic contract values are normalized to `PO-<DYNAMIC>` in snapshots;
`answer_matches_receipt` is computed from the live random value before redaction, so a guessed
constant cannot satisfy the assertions. Result model/tool counts and the reasoning-byte values
come from actual execution/response data rather than constants.
