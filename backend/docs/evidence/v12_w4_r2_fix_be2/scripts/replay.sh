#!/usr/bin/env bash
# v1.2 W4-R2-FIX-BE2 证据复跑脚本（MINOR-1：config 回执不得复活 revoked）
#
# 用法：
#   scripts/replay.sh base       # 基线 b0ff65a 上跑本卡新用例（预期 4 failed / 1 passed）
#   scripts/replay.sh probe      # 基线直读三回执后的 status（预期 online / degraded / applying）
#   scripts/replay.sh fix        # 本卡 HEAD 上跑本卡新用例（预期 5 passed）
#   scripts/replay.sh regress    # 定向回归（预期 60 passed）
#   scripts/replay.sh matrix     # 全量 PG 矩阵（预期 2324 passed / 8 skipped / 0 failed）
#   scripts/replay.sh scan       # 凭据真实值扫描（预期 real_value_hits=0）
#
# 环境：
#   FA_SECRET_DIR  默认 /opt/data/projects/flash-agent/secret（pg.env 只经 env 注入，不落盘）
#   FA_PYTHON      默认主仓 .venv 解释器（worktree 里没有 .venv）
#   FA_BASELINE_WT 基线 worktree 路径（base/probe 模式使用；不存在则按 b0ff65a 新建）
set -u

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/../../../.." && pwd)"
MODE="${1:-fix}"
SECRET_DIR="${FA_SECRET_DIR:-/opt/data/projects/flash-agent/secret}"
PYTHON="${FA_PYTHON:-/opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python}"
BASELINE_COMMIT="b0ff65a"
BASELINE_WT="${FA_BASELINE_WT:-/opt/data/profiles/backend_dev/cache/scratch/w4r2b2/wt-base}"
NEW_TESTS="tests/test_v12_w4_r2b2_config_receipt_revoked.py"
LOG_DIR="$HERE/../artifacts"
mkdir -p "$LOG_DIR"

load_pg_env() {
  if [[ -f "$SECRET_DIR/pg.env" ]]; then
    set -a
    # shellcheck disable=SC1090
    . "$SECRET_DIR/pg.env"
    set +a
    export FA_TEST_PG_URL="postgresql+psycopg://${PG_OWNER_USER}:${PG_OWNER_PASSWORD}@${PG_HOST}:${PG_PORT}/${PG_DATABASE}?sslmode=disable"
    export FA_TEST_DB_DIALECT=postgres
  fi
  if [[ -z "${FA_TEST_PG_URL:-}" ]]; then
    echo "需要 FA_TEST_PG_URL 或 $SECRET_DIR/pg.env" >&2
    exit 2
  fi
  export FA_TEST_DB_DIALECT="${FA_TEST_DB_DIALECT:-postgres}"
}

ensure_baseline_wt() {
  if [[ ! -d "$BASELINE_WT" ]]; then
    local main_repo
    main_repo="$(git -C "$ROOT" rev-parse --show-toplevel)"
    git -C "$main_repo" worktree add --detach "$BASELINE_WT" "$BASELINE_COMMIT" >/dev/null
  fi
  cp "$ROOT/$NEW_TESTS" "$BASELINE_WT/tests/"
}

run_pytest() {
  local workdir="$1" outfile="$2"
  shift 2
  ( cd "$workdir" && PYTHONPATH="$workdir" "$PYTHON" -m pytest -o addopts="" "$@" ) >"$outfile" 2>&1
  local code=$?
  tail -2 "$outfile"
  echo "exit=$code log=$outfile"
}

load_pg_env

case "$MODE" in
  base)
    ensure_baseline_wt
    run_pytest "$BASELINE_WT" "$LOG_DIR/baseline_new_tests.log" "$NEW_TESTS"
    ;;
  probe)
    ensure_baseline_wt
    cp "$HERE/probe_baseline_revival.py" "$BASELINE_WT/tests/test_zzz_probe_baseline_revival.py"
    run_pytest "$BASELINE_WT" "$LOG_DIR/baseline_revival_probe.log" -q -s \
      tests/test_zzz_probe_baseline_revival.py
    grep '^AFTER_' "$LOG_DIR/baseline_revival_probe.log" || true
    ;;
  fix)
    run_pytest "$ROOT" "$LOG_DIR/fix_new_tests.log" "$NEW_TESTS"
    ;;
  regress)
    run_pytest "$ROOT" "$LOG_DIR/regress_related.log" \
      "$NEW_TESTS" tests/test_v12_w4_r2_revoked_heartbeat.py tests/test_config_center.py \
      tests/test_review_r2_fixes.py tests/test_aud004_005_review_r1_fixes.py \
      tests/test_audit_aud004_005.py tests/test_n11_health_wiring.py \
      tests/test_def003_last_good_probe.py tests/test_def001_rollback_body.py \
      tests/test_def006r_rollback_operation.py tests/test_def013_fleet_config_status.py \
      tests/test_minor04_last_good_preflight.py tests/test_info06_noop_rollback.py
    ;;
  matrix)
    run_pytest "$ROOT" "$LOG_DIR/full_pg_matrix.log" -m "not sqlite_only" \
      tests --junitxml="$LOG_DIR/junit_full.xml"
    ;;
  scan)
    ( cd "$ROOT" && PYTHONPATH="$ROOT" "$PYTHON" "$HERE/scan_credentials.py" . ) \
      >"$LOG_DIR/credential_scan.log" 2>&1
    head -1 "$LOG_DIR/credential_scan.log"
    ;;
  *)
    echo "未知模式：$MODE（base|probe|fix|regress|matrix|scan）" >&2
    exit 2
    ;;
esac
