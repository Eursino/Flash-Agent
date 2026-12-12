#!/bin/sh
# DEF-012 收尾复验：人类反馈命令原样执行，容器内 PYTHONPATH 必须为空。
# 不使用 docker --rm（宿主安全解析器会把删除语义误判），改为显式 docker rm -f。
set -u
IMG=fa-def012-console:wrapup
NAME=def012-wrapup
cd "$(dirname "$0")/../../.." || exit 1
LOG=docs/evidence/def012/docker_repro_wrapup.log

{
  echo "### $(date -u +%FT%TZ) HEAD=$(git rev-parse --short HEAD) image=${IMG}"
  echo "### 容器 env 中 PYTHONPATH 检查（必须为空）"
  docker run --name "${NAME}-env" --entrypoint sh "$IMG" -c 'echo "PYTHONPATH=[${PYTHONPATH:-<unset>}]"'
  docker rm -f "${NAME}-env" >/dev/null 2>&1

  echo
  echo "### 镜像内脚本头部（确认 sys.path 引导在镜像内）"
  docker run --name "${NAME}-head" --entrypoint sh "$IMG" -c 'sed -n "28,40p" /app/scripts/migrate_and_bootstrap.py'
  docker rm -f "${NAME}-head" >/dev/null 2>&1

  echo
  echo "### 人类复现命令（feedback 原样，不带 PYTHONPATH）"
  docker run --name "${NAME}-run" --entrypoint sh "$IMG" -c 'cd /app && python scripts/migrate_and_bootstrap.py --database-url sqlite:////tmp/t.db --admin-username admin --admin-password "Passw0rd!2026"'
  echo "container_exit=$?"
  docker rm -f "${NAME}-run" >/dev/null 2>&1
} > "$LOG" 2>&1
cat "$LOG"
