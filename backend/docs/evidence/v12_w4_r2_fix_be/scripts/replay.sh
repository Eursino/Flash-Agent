#!/usr/bin/env bash
# v1.2 W4-R2-FIX-BE 证据复跑脚本
#
# 用法：
#   scripts/replay.sh base       # 基线 45eb61d 上跑本卡新用例（预期 3 failed / 2 passed）
#   scripts/replay.sh fix        # 本卡 HEAD 上跑本卡新用例（预期 5 passed）
#   scripts/replay.sh regress    # 定向回归（预期 177 passed / 1 skipped）
#   scripts/replay.sh matrix     # 全量 PG 矩阵（预期 2319 passed / 8 skipped / 0 failed）
#   scripts/replay.sh scan       # 凭据真实值扫描（预期 real_value_hits=0）
#
# 环境：
#   FA_SECRET_DIR  默认 /opt/data/projects/flash-agent/secret（pg.env 只经 env 注入，不落盘）
#   FA_PYTHON      默认主仓 .venv 解释器（worktree 里没有 .venv）
#   FA_BASELINE_WT 基线 worktree 路径（base 模式使用；不存在则按 45eb61d 新建）
set -u

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/../../../.." && pwd)"
MODE="${1:-fix}"
SECRET_DIR="${FA_SECRET_DIR:-/opt/data/projects/flash-agent/secret}"
PYTHON="${FA_PYTHON:-/opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python}"
BASELINE_COMMIT="45eb61d"
BASELINE_WT="${FA_BASELINE_WT:-/opt/data/profiles/backend_dev/cache/scratch/w4r2/wt-base}"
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
    if [[ ! -d "$BASELINE_WT" ]]; then
      git -C "$ROOT" worktree add --detach "$BASELINE_WT" "$BASELINE_COMMIT" >/dev/null
    fi
    cp "$ROOT/tests/test_v12_w4_r2_revoked_heartbeat.py" "$BASELINE_WT/tests/"
    run_pytest "$BASELINE_WT" "$LOG_DIR/baseline_new_tests.log" \
      tests/test_v12_w4_r2_revoked_heartbeat.py
    ;;
  fix)
    run_pytest "$ROOT" "$LOG_DIR/fix_new_tests.log" \
      tests/test_v12_w4_r2_revoked_heartbeat.py
    ;;
  regress)
    run_pytest "$ROOT" "$LOG_DIR/regress_related.log" \
      tests/test_control_protocol.py tests/test_governance_api.py \
      tests/test_v12_w26_deprovision_purge.py tests/test_v12_w24_runtime_registry.py \
      tests/test_v111_d1b_list_excludes_revoked.py tests/test_sec005_audit_before_after.py \
      tests/test_openapi_contract_sync.py tests/test_v12_w27_protocol_payload.py \
      tests/test_n11_health_wiring.py tests/test_v12_n1_node_docker_tls.py
    ;;
  matrix)
    run_pytest "$ROOT" "$LOG_DIR/full_pg_matrix.log" \
      tests --junitxml="$LOG_DIR/junit_full.xml"
    ;;
  scan)
    ( cd "$ROOT" && PYTHONPATH="$ROOT" "$PYTHON" "$HERE/scan_credentials.py" . ) \
      >"$LOG_DIR/credential_scan.log" 2>&1
    head -1 "$LOG_DIR/credential_scan.log"
    ;;
  *)
    echo "未知模式：$MODE（base|fix|regress|matrix|scan）" >&2
    exit 2
    ;;
esac
