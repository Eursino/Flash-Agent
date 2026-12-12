#!/usr/bin/env bash
# 复跑本卡证据（t_8a4359a1 / v1.2 W1-1）。
#
# 前置：`REPO` 指向 backend/flash-agent-backend；解释器用主仓 venv（worktree 里没有 .venv）。
#
# 用法：
#   bash docs/evidence/v12_w1_1/scripts/replay.sh green      # 新用例绿（175 passed）
#   bash docs/evidence/v12_w1_1/scripts/replay.sh baseline   # 基线 b1a0828：2 collection errors
#   bash docs/evidence/v12_w1_1/scripts/replay.sh mut1       # 删 10.0.0.0/8 网段 → 5 failed
#   bash docs/evidence/v12_w1_1/scripts/replay.sh mut2       # follow_redirects=True → 6 failed
#   bash docs/evidence/v12_w1_1/scripts/replay.sh mut3       # 去截断 → 1 failed
#
# 每个变异都在独立 worktree 里跑，跑完 `git checkout -- runtime/` 回滚（不留残留）。
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../../.." && pwd)"
DEFAULT_PY=/opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python
PY="${PY:-$DEFAULT_PY}"
BASE="${BASE:-b1a0828}"
CODE="${CODE:-b403321}"
SCRATCH="${SCRATCH:-$(mktemp -d)}"
TESTS="tests/test_v12_w11_http_policy.py tests/test_v12_w11_http_tool.py"

run() { PYTHONPATH="$1" "$PY" -m pytest -o addopts="" -p no:cacheprovider $TESTS; }

case "${1:-green}" in
  green)
    cd "$REPO" && run "$REPO" ;;
  baseline)
    cd "$REPO"
    git worktree add --detach --force "$SCRATCH/wt-base" "$BASE" >/dev/null
    cp $TESTS "$SCRATCH/wt-base/tests/"
    cd "$SCRATCH/wt-base" && { run "$PWD" || echo "(预期红：runtime/http_policy 在基线不存在 → collection errors)"; }
    ;;
  mut1)
    cd "$REPO" && git worktree add --detach --force "$SCRATCH/wt-mut1" "$CODE" >/dev/null
    cd "$SCRATCH/wt-mut1"
    sed -i '0,/    ipaddress.ip_network("10.0.0.0\/8"),/{/    ipaddress.ip_network("10.0.0.0\/8"),/d}' runtime/http_policy.py
    run "$PWD" || echo "(预期红：5 failed)"
    git checkout -- runtime/
    ;;
  mut2)
    cd "$REPO" && git worktree add --detach --force "$SCRATCH/wt-mut2" "$CODE" >/dev/null
    cd "$SCRATCH/wt-mut2"
    sed -i 's/follow_redirects=False,/follow_redirects=True,/' runtime/http_tool.py
    run "$PWD" || echo "(预期红：6 failed)"
    git checkout -- runtime/
    ;;
  mut3)
    cd "$REPO" && git worktree add --detach --force "$SCRATCH/wt-mut3" "$CODE" >/dev/null
    cd "$SCRATCH/wt-mut3"
    sed -i 's/remaining = max_bytes - len(body)/remaining = max_bytes/' runtime/http_tool.py
    run "$PWD" || echo "(预期红：1 failed)"
    git checkout -- runtime/
    ;;
  *)
    echo "用法: $0 [green|baseline|mut1|mut2|mut3]" >&2
    exit 2
    ;;
esac
