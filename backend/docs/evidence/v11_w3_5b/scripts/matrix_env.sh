#!/usr/bin/env bash
# v1.1 W3-5c：双矩阵运行环境（被 run_matrix.sh source；也可 source 后手跑 pytest）。
#
# 用法：
#   WT=/opt/data/projects/flash-agent/.worktrees/t_d3a1286d \
#   SECRET=/opt/data/projects/flash-agent/secret \
#   source docs/evidence/v11_w3_5b/scripts/matrix_env.sh
#
# 说明：
# - PG 凭据只从 secret/pg.env 读入环境变量，本脚本不打印口令，也不写日志。
# - FA_PG_DUMP_BIN/FA_PG_RESTORE_BIN 指向 W3-4 证据里的 ssh→docker exec 转发 shim
#   （本机无 PG 客户端）；shim 丢掉 --host/--port 走容器 unix socket，口令不出本机。
set -eu

WT="${WT:-/opt/data/projects/flash-agent/.worktrees/t_d3a1286d}"
SECRET="${SECRET:-/opt/data/projects/flash-agent/secret}"
PY="${PY:-/opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python}"

set -a
# shellcheck disable=SC1090
. "$SECRET/pg.env"
set +a

export FA_TEST_PG_URL="postgresql+psycopg://${PG_OWNER_USER}:${PG_OWNER_PASSWORD}@${PG_HOST}:${PG_PORT}/${PG_DATABASE}?sslmode=disable"
export FA_PG_DUMP_BIN="$WT/docs/evidence/v11_w3_4/scripts/shim/pg_dump"
export FA_PG_RESTORE_BIN="$WT/docs/evidence/v11_w3_4/scripts/shim/pg_restore"
export PYTHONPATH="$WT"
export PYTHONUNBUFFERED=1
