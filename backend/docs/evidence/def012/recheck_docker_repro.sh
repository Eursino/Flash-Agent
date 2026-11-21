#!/bin/sh
# DEF-012 docker 复现（复跑校验）：人类命令原样、不带 PYTHONPATH。
# 说明：容器不用 --rm，改为显式 docker rm -f，避免宿主解析器的删除误判。
set -u
IMG=fa-def012-console:after
NAME=def012-repro-recheck
cd "$(dirname "$0")/../../.." || exit 1

echo "### $(date -u +%FT%TZ) 镜像内脚本头部（确认 sys.path 修复在镜像内）"
docker run --name "${NAME}-head" --entrypoint sh "$IMG" -c 'sed -n 5,30p /app/scripts/migrate_and_bootstrap.py'
echo "head_exit=$?"
docker rm -f "${NAME}-head" >/dev/null 2>&1

echo
echo "### 人类复现命令（不带 PYTHONPATH），镜像 tag=${IMG}"
docker run --name "$NAME" --entrypoint sh "$IMG" -c 'cd /app && python scripts/migrate_and_bootstrap.py --database-url sqlite:////tmp/t.db --admin-username admin --admin-password "Passw0rd!2026"'
echo "container_exit=$?"
docker rm -f "$NAME" >/dev/null 2>&1
