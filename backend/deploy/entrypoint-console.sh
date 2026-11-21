#!/bin/sh
# Console 容器入口：先迁移 + 引导，再启动 API。
# 迁移幂等（alembic upgrade head），重复启动安全。
set -eu

# INFO-01（DEF-012 快审）：脚本内的 `python -m console.*` 依赖 cwd 在 sys.path 上。
# 镜像 WORKDIR 是 /app，但 `docker run -w /` 或从别处 `sh /app/deploy/entrypoint-console.sh`
# 时 `-m` 会 ModuleNotFoundError（与 DEF-012 同类）。显式切到仓库根后，任何启动方式都成立。
APP_DIR=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$APP_DIR"

echo "[entrypoint] 检查热库存储类型（本地盘硬约束）..."
# fail-closed：NFS/SMB/FUSE 等网络盘上拒绝启动，且必须在迁移写库之前拦住。
python -m console.db.fsguard --database-url "${FA_DATABASE_URL}"

echo "[entrypoint] 执行数据库迁移..."
python scripts/migrate_and_bootstrap.py \
  --database-url "${FA_DATABASE_URL}" \
  --admin-username "${FA_BOOTSTRAP_ADMIN_USERNAME:-}" \
  --admin-password "${FA_BOOTSTRAP_ADMIN_PASSWORD:-}"

echo "[entrypoint] 启动 Console API..."
exec uvicorn console.main:app --host 0.0.0.0 --port 8000 --proxy-headers
