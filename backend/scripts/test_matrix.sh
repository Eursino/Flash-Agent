#!/usr/bin/env bash
# v1.1 方言矩阵（设计 §9.1）：SQLite 过渡期回归 + PostgreSQL 全量（发布基线）。
#
# 用法：
#   scripts/test_matrix.sh sqlite                    # 过渡期回归（默认，无需 PG）
#   scripts/test_matrix.sh postgres                  # PG 全量（需 FA_TEST_PG_URL）
#   scripts/test_matrix.sh both                      # 两条都跑
#   PYTHON=/path/to/.venv/bin/python scripts/test_matrix.sh both
#
# 环境变量：
#   FA_TEST_PG_URL   形如 postgresql+psycopg://user:pass@host:5432/flashagent?sslmode=disable
#                    未显式设置时，脚本会尝试从 ${FA_SECRET_DIR:-../../secret}/pg.env 读取
#                    PG_OWNER_USER / PG_OWNER_PASSWORD / PG_HOST / PG_PORT / PG_DATABASE。
#   JUNIT_DIR        JUnit XML 输出目录（默认 var/test-evidence）
#   PYTHON           解释器（默认 python3；CI 建议显式指向后端 venv）
#
# 门禁（G7）：两条 job 都 0 failed；**发布基线以 PG 全量为准**——PG 出现任何 failed 即阻断发布。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="${PYTHON:-python3}"
JUNIT_DIR="${JUNIT_DIR:-$ROOT/var/test-evidence}"
SECRET_DIR="${FA_SECRET_DIR:-$ROOT/../../secret}"

mkdir -p "$JUNIT_DIR"

load_pg_env() {
  if [[ -z "${FA_TEST_PG_URL:-}" && -f "$SECRET_DIR/pg.env" ]]; then
    set -a
    # shellcheck disable=SC1090
    . "$SECRET_DIR/pg.env"
    set +a
    FA_TEST_PG_URL="postgresql+psycopg://${PG_OWNER_USER}:${PG_OWNER_PASSWORD}@${PG_HOST}:${PG_PORT}/${PG_DATABASE}?sslmode=disable"
  fi
  if [[ -z "${FA_TEST_PG_URL:-}" ]]; then
    echo "postgres 矩阵需要 FA_TEST_PG_URL（或 $SECRET_DIR/pg.env）" >&2
    exit 2
  fi
  export FA_TEST_PG_URL
}

run_sqlite() {
  echo "== SQLite 过渡期回归（-m 'not pg_only'）"
  ( cd "$ROOT" && "$PYTHON" -m pytest -o addopts="" -m "not pg_only" \
      --junitxml="$JUNIT_DIR/sqlite_matrix.xml" "$@" )
}

run_postgres() {
  load_pg_env
  echo "== PostgreSQL 全量（-m 'not sqlite_only'，每用例独立 schema）"
  # FA_ALLOW_INSECURE_PG 由 tests/conftest.py 在 PG 矩阵下自动设置（测试服务器明文连接逃生阀）
  ( cd "$ROOT" && FA_TEST_DB_DIALECT=postgres "$PYTHON" -m pytest -o addopts="" -m "not sqlite_only" \
      --junitxml="$JUNIT_DIR/postgres_matrix.xml" "$@" )
}

case "${1:-sqlite}" in
  sqlite)   run_sqlite "${@:2}" ;;
  postgres) run_postgres "${@:2}" ;;
  both)     run_sqlite "${@:2}"; run_postgres "${@:2}" ;;
  *) echo "用法: $0 {sqlite|postgres|both} [pytest 额外参数...]" >&2; exit 2 ;;
esac
