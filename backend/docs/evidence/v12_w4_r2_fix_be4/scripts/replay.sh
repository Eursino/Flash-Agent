#!/usr/bin/env bash
# v1.2 W4-R2-FIX-BE4 证据复跑脚本（统一锁序 R→V 消死锁环 + 补用例覆盖）
#
# 用法：
#   scripts/replay.sh base      # BE3 基线 0e4e485 上跑本卡用例（预期 8 passed / 1 failed：锁序探针 40P01）
#   scripts/replay.sh fix       # 本卡 HEAD 上跑本卡全部用例（预期 9 passed）
#   scripts/replay.sh regress   # 定向回归（预期 0 failed）
#   scripts/replay.sh matrix    # 全量 PG 矩阵（预期 0 failed）
#   scripts/replay.sh mutate    # 5 组变异（全部必须转红，跑完自动还原）
#   scripts/replay.sh scan      # 凭据真实值扫描（预期 real_value_hits=0）
#   scripts/replay.sh diff      # 契约路径 diff（预期 0 行）+ diff stat
#   scripts/replay.sh pgver     # 测试库 PostgreSQL 版本
#
# 环境：
#   FA_SECRET_DIR  默认 /opt/data/projects/flash-agent/secret（pg.env 只经 env 注入，不落盘）
#   FA_PYTHON      默认主仓 .venv 解释器（worktree 里没有 .venv）
#   FA_BASELINE_WT 基线 worktree 路径（base 模式使用；不存在则按 0e4e485 新建）
set -u

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/../../../.." && pwd)"
MODE="${1:-fix}"
SECRET_DIR="${FA_SECRET_DIR:-/opt/data/projects/flash-agent/secret}"
PYTHON="${FA_PYTHON:-/opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python}"
BASELINE_COMMIT="0e4e485"
BASELINE_WT="${FA_BASELINE_WT:-/opt/data/profiles/backend_dev/cache/scratch/w4r2b4/wt-base}"
NEW_TESTS="tests/test_v12_w4_r2b3_toctou_atomic.py"
LOG_DIR="$HERE/../artifacts"
mkdir -p "$LOG_DIR"

load_pg_env() {
  if [[ -f "$SECRET_DIR/pg.env" ]]; then
    set -a
    # shellcheck disable=SC1090
    . "$SECRET_DIR/pg.env"
    set +a
    export FA_TEST_PG_URL="postgresql+psycopg://${PG_OWNER_USER}:${PG_OWNER_PASSWORD}@${PG_HOST}:${PG_PORT}/${PG_DATABASE}?sslmode=disable"
  fi
  if [[ -z "${FA_TEST_PG_URL:-}" ]]; then
    echo "需要 FA_TEST_PG_URL 或 $SECRET_DIR/pg.env" >&2
    exit 2
  fi
  export FA_TEST_DB_DIALECT=postgres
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
  ( cd "$workdir" && PYTHONPATH="$workdir" "$PYTHON" -m pytest -o addopts="" -rs "$@" ) >"$outfile" 2>&1
  local code=$?
  grep -E "^(FAILED|ERROR)|passed|failed" "$outfile" | tail -4
  echo "exit=$code log=$outfile"
}

load_pg_env

case "$MODE" in
  base)
    ensure_baseline_wt
    # 基线（BE3 0e4e485）：HELLO×2 / populate_existing 用例已绿（BE3 已接线），
    # 锁序用例必红（回执 R→V × 回滚 V→R 成环 → 40P01）。
    run_pytest "$BASELINE_WT" "$LOG_DIR/baseline_lockorder_tests.log" "$NEW_TESTS"
    ;;
  fix)
    run_pytest "$ROOT" "$LOG_DIR/fix_tests.log" "$NEW_TESTS"
    ;;
  regress)
    run_pytest "$ROOT" "$LOG_DIR/regress_related.log" \
      "$NEW_TESTS" tests/test_v12_w4_r2b2_config_receipt_revoked.py \
      tests/test_v12_w4_r2_revoked_heartbeat.py tests/test_v12_w4_fix_be.py \
      tests/test_v12_w24_runtime_registry.py tests/test_v12_w27_protocol_payload.py \
      tests/test_v12_w25_console_provision.py tests/test_v12_w26_deprovision_purge.py \
      tests/test_v12_node_provisioner.py tests/test_v12_n1_node_docker_tls.py \
      tests/test_control_protocol.py tests/test_pg_only_runtime.py \
      tests/test_openapi_contract_sync.py tests/test_cfg008_canary_rollout.py \
      tests/test_def001_rollback_body.py tests/test_def006r_rollback_operation.py \
      tests/test_info06_noop_rollback.py tests/test_sec005_audit_before_after.py \
      tests/test_bug_r4_002_rejection_receipt.py tests/test_v111_d1b_list_excludes_revoked.py \
      tests/test_rt001_sec005_r1_majors.py
    ;;
  matrix)
    run_pytest "$ROOT" "$LOG_DIR/full_pg_matrix.log" tests -m "not sqlite_only" \
      --junitxml="$LOG_DIR/junit_full.xml"
    ;;
  mutate)
    ( cd "$ROOT" && PYTHONPATH="$ROOT" "$PYTHON" "$HERE/mutate_probe.py" ) \
      >"$LOG_DIR/mutation.log" 2>&1
    cat "$LOG_DIR/mutation.log"
    ;;
  scan)
    ( cd "$ROOT" && PYTHONPATH="$ROOT" "$PYTHON" "$HERE/scan_credentials.py" . ) \
      >"$LOG_DIR/credential_scan.log" 2>&1
    head -1 "$LOG_DIR/credential_scan.log"
    ;;
  diff)
    ( cd "$ROOT" && {
        echo "# 契约路径 diff（$BASELINE_COMMIT .. HEAD）：migrations/ console/api/ shared/protocols/"
        git diff --stat "$BASELINE_COMMIT"..HEAD -- migrations/ console/api/ shared/protocols/
        echo "diff_lines=$(git diff "$BASELINE_COMMIT"..HEAD -- migrations/ console/api/ shared/protocols/ | wc -l)"
        echo
        echo "# 本卡全部 diff stat"
        git diff --stat "$BASELINE_COMMIT"..HEAD
      } ) >"$LOG_DIR/diff_stat.log" 2>&1
    cat "$LOG_DIR/diff_stat.log"
    ;;
  pgver)
    ( cd "$ROOT" && PYTHONPATH="$ROOT" "$PYTHON" "$HERE/pg_version.py" ) \
      >"$LOG_DIR/pg_server_version.log" 2>&1
    cat "$LOG_DIR/pg_server_version.log"
    ;;
  *)
    echo "未知模式：$MODE（base|fix|regress|matrix|mutate|scan|diff|pgver）" >&2
    exit 2
    ;;
esac
