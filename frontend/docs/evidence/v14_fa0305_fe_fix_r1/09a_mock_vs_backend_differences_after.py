"""R1 修复后复跑：后端 _execution_differences flags/differs vs MSW mock buildExecutionProfileResult。

与审查员脚本 docs/evidence/v14_fa0305_fe_review_r1/09a_mock_vs_backend_differences.py
同一套用例（A/B/C/D）与同一比较口径（flags 全等 + mode.differs 相等），仅把 mock 侧
打包源指向修复后的 worktree（.worktrees/v14-fe），产物写入本目录。
"""
import json
import os
import subprocess
import sys

BACKEND = "/opt/data/projects/flash-agent/backend/flash-agent-backend"
WORKTREE = "/opt/data/projects/flash-agent/frontend/flash-agent-frontend/.worktrees/v14-fe"
SCR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BACKEND)

from types import SimpleNamespace  # noqa: E402
from runtime.test_executor import _execution_differences  # noqa: E402

CASES = [
    # (label, requested_mode, requested_tools, visible_tools, effective_mode)
    ("A_mode_requested_differs", "direct", [], ["company_query_list"], "fast_tool"),
    ("B_mode_omitted", None, [], ["company_query_list"], "fast_tool"),
    ("C_tools_requested_same", "fast_tool", ["a"], ["a"], "fast_tool"),
    ("D_zero_tools", "direct", [], [], "direct"),
]

backend_rows = {}
for label, req_mode, req_tools, vis_tools, eff_mode in CASES:
    request = {
        "mode": req_mode,
        "tools": [{"name": t} for t in req_tools],
        "profile_id": None,
    }
    run_request = SimpleNamespace(mode=SimpleNamespace(value=eff_mode))
    diff = _execution_differences(
        request, run_request,
        visible_tools=vis_tools,
        effective_budget={"max_model_calls": 3, "max_tool_rounds": 2, "max_recovery_calls": 1},
    )
    backend_rows[label] = {
        "mode": diff["mode"],
        "tools": diff["tools"],
        "flags": diff["flags"],
    }

# --- mock 侧：用 esbuild 打包真实 TS 模块（不改仓库），跑同一组用例 ---
harness = os.path.join(SCR, "mockdiff_entry.ts")
open(harness, "w", encoding="utf-8").write(
    "import { buildExecutionProfileResult } from '@/mocks/testContract'\n"
    "const cases = JSON.parse(process.argv[2])\n"
    "const out: any[] = []\n"
    "for (const c of cases) {\n"
    "  const r = buildExecutionProfileResult({\n"
    "    profile: 'runtime_equivalent', modelSource: 'runtime',\n"
    "    requestedTools: c.req_tools, requestedMode: c.req_mode,\n"
    "    requestedProfileId: null, visibleTools: c.vis_tools,\n"
    "    effectiveMode: c.eff_mode,\n"
    "    effectiveBudget: { max_model_calls: 3, max_tool_rounds: 2, max_recovery_calls: 1 },\n"
    "  })\n"
    "  const d = (r.differences || {}) as any\n"
    "  out.push({ mode: d.mode, tools: d.tools, flags: d.flags })\n"
    "}\n"
    "console.log(JSON.stringify(out))\n"
)
bundle = os.path.join(SCR, "mockdiff.cjs")
esbuild = os.path.join(
    "/opt/data/projects/flash-agent/frontend/flash-agent-frontend/node_modules/.bin/esbuild"
)
build = subprocess.run(
    [esbuild, harness, "--bundle", "--format=cjs", "--platform=node",
     "--alias:@=" + os.path.join(WORKTREE, "src"),
     "--define:import.meta.env={\"PROD\":false,\"DEV\":true,\"MODE\":\"test\"}",
     "--outfile=" + bundle],
    capture_output=True, text=True)
print("esbuild rc=", build.returncode, build.stdout[-400:], build.stderr[-800:])
payload = [
    {"req_mode": c[1], "req_tools": c[2], "vis_tools": c[3], "eff_mode": c[4]} for c in CASES
]
run = subprocess.run(["node", bundle, json.dumps(payload)], capture_output=True, text=True)
print("node rc=", run.returncode, run.stderr[-600:])
mock_rows = json.loads(run.stdout)

report = []
for (label, *_rest), mock_row in zip(CASES, mock_rows):
    be = backend_rows[label]
    report.append({
        "case": label,
        "backend": be,
        "mock": mock_row,
        "mode_differs_equal": be["mode"]["differs"] == mock_row["mode"]["differs"],
        "flags_equal": be["flags"] == mock_row["flags"],
    })
consistent = sum(1 for r in report if r["flags_equal"] and r["mode_differs_equal"])
print(json.dumps(report, ensure_ascii=False, indent=1))
print("CONSISTENT %d/%d" % (consistent, len(report)))
open(os.path.join(SCR, "09_mock_vs_backend_differences_after.json"), "w", encoding="utf-8").write(
    json.dumps({"consistent": consistent, "total": len(report), "rows": report},
               ensure_ascii=False, indent=1))
sys.exit(0 if consistent == len(report) else 1)
