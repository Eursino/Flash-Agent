#!/usr/bin/env bash
# v1.2 W4-R2-FIX-BE3 证据复跑脚本（TOCTOU 原子收口：行锁 / 条件 UPDATE）
#
# 用法：
#   scripts/replay.sh base      # 基线 bf2c2db 上跑本卡 TOCTOU 探针（预期 3 failed / 1 passed）
#   scripts/replay.sh fix       # 本卡 HEAD 上跑本卡全部用例（预期 4 passed）
#   scripts/replay.sh regress   # 定向回归（预期 204 passed）
#   scripts/replay.sh matrix    # 全量 PG 矩阵（预期 0 failed）
#   scripts/replay.sh scan      # 凭据真实值扫描（预期 real_value_hits=0）
#   scripts/replay.sh pgver     # 测试库 PostgreSQL 版本
#
# 环境：
#   FA_SECRET_DIR  默认 /opt/data/projects/flash-agent/secret（pg.env 只经 env 注入，不落盘）
#   FA_PYTHON      默认主仓 .venv 解释器（worktree 里没有 .venv）
#   FA_BASELINE_WT 基线 worktree 路径（base 模式使用；不存在则按 bf2c2db 新建）
set -u

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/../../../.." && pwd)"
MODE="${1:-fix}"
SECRET_DIR="${FA_SECRET_DIR:-/opt/data/projects/flash-agent/secret}"
PYTHON="${FA_PYTHON:-/opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python}"
BASELINE_COMMIT="bf2c2db"
BASELINE_WT="${FA_BASELINE_WT:-/opt/data/profiles/backend_dev/cache/scratch/w4r2b3/wt-base}"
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
  ( cd "$workdir" && PYTHONPATH="$workdir" "$PYTHON" -m pytest -o addopts="" "$@" ) >"$outfile" 2>&1
  local code=$?
  tail -2 "$outfile"
  echo "exit=$code log=$outfile"
}

load_pg_env

case "$MODE" in
  base)
    ensure_baseline_wt
    # rowcount 用例依赖本卡新增的 revocation_guard 模块（基线没有），base 模式跳过它。
    run_pytest "$BASELINE_WT" "$LOG_DIR/baseline_toctou_tests.log" "$NEW_TESTS" -k "not rowcount"
    ;;
  fix)
    run_pytest "$ROOT" "$LOG_DIR/fix_toctou_tests.log" "$NEW_TESTS"
    ;;
  regress)
    run_pytest "$ROOT" "$LOG_DIR/regress_related.log" \
      "$NEW_TESTS" tests/test_v12_w4_r2b2_config_receipt_revoked.py \
      tests/test_v12_w4_r2_revoked_heartbeat.py tests/test_control_protocol.py \
      tests/test_minor04_last_good_preflight.py tests/test_n11_health_wiring.py \
      tests/test_node_backend_telemetry.py tests/test_v12_n1_node_docker_tls.py \
      tests/test_v12_w13_http_config_gate.py tests/test_v12_w27_protocol_payload.py \
      tests/test_v12_w4_fix_be.py
    ;;
  matrix)
    run_pytest "$ROOT" "$LOG_DIR/full_pg_matrix.log" tests \
      --junitxml="$LOG_DIR/junit_full.xml"
    ;;
  scan)
    ( cd "$ROOT" && PYTHONPATH="$ROOT" "$PYTHON" "$HERE/scan_credentials.py" . ) \
      >"$LOG_DIR/credential_scan.log" 2>&1
    head -1 "$LOG_DIR/credential_scan.log"
    ;;
  pgver)
    ( cd "$ROOT" && PYTHONPATH="$ROOT" "$PYTHON" "$HERE/pg_version.py" ) \
      >"$LOG_DIR/pg_server_version.log" 2>&1
    cat "$LOG_DIR/pg_server_version.log"
    ;;
  *)
    echo "未知模式：$MODE（base|fix|regress|matrix|scan|pgver）" >&2
    exit 2
    ;;
esac
