#!/usr/bin/env bash
# 复跑本卡证据（t_3d0db955 / v1.2 W1-2）。
#
# 前置：`REPO` 指向 backend/flash-agent-backend；解释器用**主仓 venv**（worktree 里没有 .venv，
# 用 PYTHONPATH 指向当前 worktree）。PG 全量需要 `FA_TEST_PG_URL`（脚本从 secret/pg.env 读）。
#
# 用法：
#   bash docs/evidence/v12_w1_2/scripts/replay.sh green       # 新用例绿（39 passed）
#   bash docs/evidence/v12_w1_2/scripts/replay.sh baseline    # 基线 8582e81：1 collection error
#   bash docs/evidence/v12_w1_2/scripts/replay.sh mut1        # 写工具风险级降只读 → 2 failed
#   bash docs/evidence/v12_w1_2/scripts/replay.sh mut2        # 去 allow_write 门控 → 6 failed
#   bash docs/evidence/v12_w1_2/scripts/replay.sh mut3        # 预算失效 → 4 failed
#   bash docs/evidence/v12_w1_2/scripts/replay.sh mut4        # 写工具不发 body → 3 failed
#   bash docs/evidence/v12_w1_2/scripts/replay.sh mut5        # 重定向不降级 → 1 failed
#   bash docs/evidence/v12_w1_2/scripts/replay.sh contract    # 契约 + SEC-005 门禁（PG）
#   bash docs/evidence/v12_w1_2/scripts/replay.sh matrix      # PG 全量（需 FA_TEST_PG_URL/pg.env）
#   bash docs/evidence/v12_w1_2/scripts/replay.sh leak        # 凭据扫描
#
# 每个变异都在独立 worktree 里跑，跑完 `git checkout -- runtime/` 回滚（不留残留）。
set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../../.." && pwd)"
DEFAULT_PY=/opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python
PY="${PY:-$DEFAULT_PY}"
BASE="${BASE:-8582e81}"
CODE="${CODE:-1a7deb2}"
SECRET_DIR="${FA_SECRET_DIR:-/opt/data/projects/flash-agent/secret}"
SCRATCH="${SCRATCH:-$(mktemp -d)}"
TESTS=tests/test_v12_w12_http_write_budget.py
EV="$SCRATCH/evidence"
mkdir -p "$EV"

run() { PYTHONPATH="$1" "$PY" -m pytest -o addopts="" -p no:cacheprovider "$@"; }

case "${1:-green}" in
  green)
    cd "$REPO" && run "$REPO" $TESTS -q ;;
  baseline)
    cd "$REPO"
    git worktree add --detach --force "$SCRATCH/wt-base" "$BASE" >/dev/null
    cp $TESTS "$SCRATCH/wt-base/tests/"
    cd "$SCRATCH/wt-base" && { run "$PWD" $TESTS -q || echo "(预期红：基线没有 write 工具/门控/预算 → ImportError)"; }
    ;;
  mut1)
    cd "$REPO" && git worktree add --detach --force "$SCRATCH/wt-mut1" "$CODE" >/dev/null
    cd "$SCRATCH/wt-mut1"
    "$PY" - <<'PY'
from pathlib import Path
p = Path("runtime/http_tool.py"); s = p.read_text(encoding="utf-8")
old = "        parameters=WRITE_PARAMETERS,\n        read_only=False,\n        risk_level=RISK_PRIVILEGED,"
new = "        parameters=WRITE_PARAMETERS,\n        read_only=True,\n        risk_level=\"read_only\","
assert old in s; p.write_text(s.replace(old, new), encoding="utf-8")
PY
    run "$PWD" $TESTS -q -k "not dry_run" || echo "(预期红：2 failed)"
    git checkout -- runtime/
    ;;
  mut2)
    cd "$REPO" && git worktree add --detach --force "$SCRATCH/wt-mut2" "$CODE" >/dev/null
    cd "$SCRATCH/wt-mut2"
    sed -i 's/return http_request_enabled(config) and http_allow_write(config)/return http_request_enabled(config)/' runtime/http_tool.py
    run "$PWD" $TESTS -q || echo "(预期红：6 failed)"
    git checkout -- runtime/
    ;;
  mut3)
    cd "$REPO" && git worktree add --detach --force "$SCRATCH/wt-mut3" "$CODE" >/dev/null
    cd "$SCRATCH/wt-mut3"
    "$PY" - <<'PY'
from pathlib import Path
p = Path("runtime/http_tool.py"); s = p.read_text(encoding="utf-8")
old = "        if self.used >= effective:\n            return None\n        self.used += 1\n        return self.used"
new = "        self.used += 1\n        return self.used"
assert old in s; p.write_text(s.replace(old, new), encoding="utf-8")
PY
    run "$PWD" $TESTS -q || echo "(预期红：4 failed)"
    git checkout -- runtime/
    ;;
  mut4)
    cd "$REPO" && git worktree add --detach --force "$SCRATCH/wt-mut4" "$CODE" >/dev/null
    cd "$SCRATCH/wt-mut4"
    sed -i 's/            content=body_bytes,/            content=None,/' runtime/http_tool.py
    run "$PWD" $TESTS -q || echo "(预期红：3 failed)"
    git checkout -- runtime/
    ;;
  mut5)
    cd "$REPO" && git worktree add --detach --force "$SCRATCH/wt-mut5" "$CODE" >/dev/null
    cd "$SCRATCH/wt-mut5"
    sed -i 's/            method, body_bytes = _redirect_followup(method, body_bytes, outcome.status)/            pass/' runtime/http_tool.py
    run "$PWD" $TESTS -q || echo "(预期红：1 failed)"
    git checkout -- runtime/
    ;;
  contract)
    cd "$REPO"
    FA_SECRET_DIR="$SECRET_DIR" JUNIT_DIR="$EV" PYTHON="$PY" PYTHONPATH="$REPO" \
      scripts/test_matrix.sh postgres tests/test_openapi_contract_sync.py \
      tests/test_sec005_audit_before_after.py tests/test_minor11_openapi_alignment.py -q
    ;;
  matrix)
    cd "$REPO"
    FA_SECRET_DIR="$SECRET_DIR" JUNIT_DIR="$EV" PYTHON="$PY" PYTHONPATH="$REPO" \
      scripts/test_matrix.sh postgres
    ;;
  leak)
    cd "$REPO" && "$PY" docs/evidence/v12_w1_2/scripts/leak_check.py ;;
  *)
    echo "用法: $0 [green|baseline|mut1|mut2|mut3|mut4|mut5|contract|matrix|leak]" >&2
    exit 2
    ;;
esac
