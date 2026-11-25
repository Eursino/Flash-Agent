#!/usr/bin/env bash
# v1.1 W3-5c：跑一条矩阵（sqlite|postgres），日志/JUnit 落 docs/evidence/v11_w3_5b/。
#
# 用法：docs/evidence/v11_w3_5b/scripts/run_matrix.sh postgres [pytest 额外参数...]
#       LOG_TAG=_fix1 ... run_matrix.sh postgres tests/xxx.py   # 定点复跑，不覆盖全量日志
# 退出码 = pytest 退出码（0 = 全绿）。
#
# 说明：日志名 <job>_matrix<tag>.log / <job>_matrix<tag>.xml，全量运行不带 tag。
set -uo pipefail

WT="${WT:-/opt/data/projects/flash-agent/.worktrees/t_d3a1286d}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
JOB="${1:-sqlite}"
shift || true
TAG="${LOG_TAG:-}"

export WT
# shellcheck disable=SC1091
. "$HERE/scripts/matrix_env.sh"

cd "$WT"
set +e
case "$JOB" in
  sqlite)
    "$PY" -m pytest -o addopts="" -m "not pg_only" \
      --junitxml="$HERE/sqlite_matrix${TAG}.xml" "$@" \
      > "$HERE/sqlite_matrix${TAG}.log" 2>&1
    ;;
  postgres)
    FA_TEST_DB_DIALECT=postgres "$PY" -m pytest -o addopts="" -m "not sqlite_only" \
      --junitxml="$HERE/postgres_matrix${TAG}.xml" "$@" \
      > "$HERE/postgres_matrix${TAG}.log" 2>&1
    ;;
  *)
    echo "用法: $0 {sqlite|postgres} [pytest 额外参数...]" >&2
    exit 2
    ;;
esac
rc=$?
echo "job=$JOB exit=$rc log=$HERE/${JOB}_matrix${TAG}.log"
exit $rc
