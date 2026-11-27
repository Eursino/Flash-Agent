#!/usr/bin/env bash
# 复跑本卡证据（t_10f69fa5 / v1.1.2 FIX-BUG002 终态计数固化）。
#
# 前置：`REPO` 指向本 worktree（脚本按自身位置推导）；解释器用**主仓 venv**
# （worktree 里没有 .venv），`PYTHONPATH` 指向当前 worktree。PG 连接从
# `${FA_SECRET_DIR:-/opt/data/projects/flash-agent/secret}/pg.env` 读取。
#
# 用法：
#   bash docs/evidence/v112_fix_bug002/scripts/replay.sh green        # 新证伪用例绿（5 passed）
#   bash docs/evidence/v112_fix_bug002/scripts/replay.sh baseline     # 基线 d13db76 原样拷入用例（4 failed / 1 passed）
#   bash docs/evidence/v112_fix_bug002/scripts/replay.sh related      # 相关回归套件（canary/契约/SEC-005）
#   bash docs/evidence/v112_fix_bug002/scripts/replay.sh mut1..mut5   # 5 组变异（各自独立 worktree，跑完丢弃）
#   bash docs/evidence/v112_fix_bug002/scripts/replay.sh contract     # OpenAPI 契约 + SEC-005 门禁
#   bash docs/evidence/v112_fix_bug002/scripts/replay.sh matrix       # PG 全量矩阵
#   bash docs/evidence/v112_fix_bug002/scripts/replay.sh leak         # 凭据扫描
set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../../.." && pwd)"
DEFAULT_PY=/opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python
PY="${PY:-$DEFAULT_PY}"
BASE="${BASE:-d13db76}"
CODE="${CODE:-$(git -C "$REPO" rev-parse HEAD)}"
SECRET_DIR="${FA_SECRET_DIR:-/opt/data/projects/flash-agent/secret}"
SCRATCH="${SCRATCH:-$(mktemp -d)}"
TESTS=tests/test_v112_fix_bug002_canary_counts.py
EV="$SCRATCH/evidence"
mkdir -p "$EV"

load_pg() {
  if [[ -z "${FA_TEST_PG_URL:-}" && -f "$SECRET_DIR/pg.env" ]]; then
    set -a; . "$SECRET_DIR/pg.env"; set +a
    FA_TEST_PG_URL="postgresql+psycopg://${PG_OWNER_USER}:${PG_OWNER_PASSWORD}@${PG_HOST}:${PG_PORT}/${PG_DATABASE}?sslmode=disable"
  fi
  [[ -n "${FA_TEST_PG_URL:-}" ]] || { echo "需要 FA_TEST_PG_URL 或 $SECRET_DIR/pg.env" >&2; exit 2; }
  export FA_TEST_PG_URL
}

run() { PYTHONPATH="$1" "$PY" -m pytest -o addopts="" -p no:cacheprovider "${@:2}"; }

fresh_wt() {
  local wt="$SCRATCH/$1"
  git -C "$REPO" worktree add --detach --force "$wt" "${2:-$CODE}" >/dev/null
  echo "$wt"
}

mutate() {  # mutate <worktree> <path> <old> <new>
  "$PY" - "$1" "$2" "$3" "$4" <<'PY'
import sys
from pathlib import Path

root, path, old, new = sys.argv[1:5]
target = Path(root) / path
text = target.read_text(encoding="utf-8")
assert old in text, f"变异锚点不存在: {path}: {old!r}"
target.write_text(text.replace(old, new, 1), encoding="utf-8")
PY
}

load_pg

case "${1:-green}" in
  green)    cd "$REPO" && run "$REPO" "$TESTS" -q ;;
  baseline)
    wt=$(fresh_wt wt-base "$BASE"); cp "$REPO/$TESTS" "$wt/tests/"
    cd "$wt" && { run "$wt" "$TESTS" -q --tb=line || echo "(预期红：基线没有终态快照)"; } ;;
  related)
    cd "$REPO" && run "$REPO" tests/test_cfg008_canary_rollout.py \
      tests/test_v112_config_publish.py tests/test_groups_canary.py \
      tests/test_openapi_contract_sync.py tests/test_sec005_audit_before_after.py -q ;;
  mut1)
    wt=$(fresh_wt wt-mut1); mutate "$wt" console/services/canary_service.py \
      "    if terminal:" "    if False:  # MUTATION-M1"
    cd "$wt" && { run "$wt" "$TESTS" -q --tb=no || echo "(预期红：终态仍实时回算)"; } ;;
  mut2)
    wt=$(fresh_wt wt-mut2); mutate "$wt" console/services/canary_service.py \
      '        if status == "applied":' '        if status == "desired_set":  # MUTATION-M2'
    cd "$wt" && { run "$wt" "$TESTS" -q --tb=no || echo "(预期红：快照读错状态源)"; } ;;
  mut3)
    wt=$(fresh_wt wt-mut3); mutate "$wt" console/services/canary_service.py \
      '"complete": (canary.status == "succeeded") if terminal' '"complete": False if terminal  # MUTATION-M3'
    cd "$wt" && { run "$wt" "$TESTS" -q --tb=no || echo "(预期红：succeeded 的 complete 不为 true)"; } ;;
  mut4)
    wt=$(fresh_wt wt-mut4); mutate "$wt" console/services/canary_service.py \
      "        counts = _member_counts(db, canary, version)" \
      "        counts = _snapshot_counts(canary)  # MUTATION-M4"
    cd "$wt" && { run "$wt" "$TESTS" -q --tb=no || echo "(预期红：非终态被冻结)"; } ;;
  mut5)
    wt=$(fresh_wt wt-mut5); mutate "$wt" console/services/canary_service.py \
      "        _settle_applied_results(db, canary, version, members_list)" \
      "        pass  # MUTATION-M5"
    cd "$wt" && { run "$wt" "$TESTS" -q --tb=no || echo "(预期红：succeeded 快照短斤少两)"; } ;;
  contract)
    cd "$REPO" && run "$REPO" tests/test_openapi_contract_sync.py \
      tests/test_sec005_audit_before_after.py -q ;;
  matrix)
    cd "$REPO"
    FA_SECRET_DIR="$SECRET_DIR" JUNIT_DIR="$EV" PYTHON="$PY" PYTHONPATH="$REPO" \
      bash scripts/test_matrix.sh postgres ;;
  leak)
    cd "$REPO" && "$PY" docs/evidence/v112_fix_bug002/scripts/leak_check.py ;;
  *)
    echo "用法: $0 [green|baseline|related|mut1..mut5|contract|matrix|leak]" >&2
    exit 2 ;;
esac
