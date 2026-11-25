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
# v1.1 方言分流（W3-ep M-2）：fsguard 只对 SQLite 热库有意义。PG 是唯一发布目标，
# 其连通性/版本/扩展/TLS/迁移 head 预检由 PG profile 的 verify_startup 在 uvicorn
# lifespan 启动期 fail-closed 承担。旧实现无条件跑 fsguard：PG DSN 会被判成
# 「非 SQLite 方言」直接 exit 1 → Console 容器永远起不来（fsguard 本体 SQLite 语义不变）。
DB_DIALECT=$(printf '%s' "${FA_DATABASE_URL}" | tr '[:upper:]' '[:lower:]')
case "$DB_DIALECT" in
  sqlite*)
    python -m console.db.fsguard --database-url "${FA_DATABASE_URL}"
    ;;
  *)
    echo "[entrypoint] 方言非 SQLite：跳过 fsguard（存储类型守卫仅对 SQLite 热库生效），PG 预检由启动期 verify_startup 承担"
    ;;
esac

echo "[entrypoint] 执行数据库迁移..."
python scripts/migrate_and_bootstrap.py \
  --database-url "${FA_DATABASE_URL}" \
  --admin-username "${FA_BOOTSTRAP_ADMIN_USERNAME:-}" \
  --admin-password "${FA_BOOTSTRAP_ADMIN_PASSWORD:-}"

echo "[entrypoint] 启动 Console API..."
exec uvicorn console.main:app --host 0.0.0.0 --port 8000 --proxy-headers
