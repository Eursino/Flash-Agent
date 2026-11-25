#!/bin/sh
# Console 容器入口：先迁移 + 引导，再启动 API。
# 迁移幂等（alembic upgrade head），重复启动安全。
set -eu

# INFO-01（DEF-012 快审）：脚本内的 `python -m console.*` 依赖 cwd 在 sys.path 上。
# 镜像 WORKDIR 是 /app，但 `docker run -w /` 或从别处 `sh /app/deploy/entrypoint-console.sh`
# 时 `-m` 会 ModuleNotFoundError（与 DEF-012 同类）。显式切到仓库根后，任何启动方式都成立。
APP_DIR=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$APP_DIR"

# ---------------------------------------------------------------------------
# v1.1 W3-7：入口只做「URL 方言合法性」这一道闸，不再跑 fsguard。
#
# - D1=A：PostgreSQL 是唯一发布目标；SQLite 仅是过渡期历史库的导入源。
# - fsguard（本地盘守卫）只对 SQLite 热库有意义，**只由历史导入/迁移工具**
#   （`scripts/migrate_and_bootstrap.py`，在 alembic 写库之前就拦）调用；入口再调
#   一次属于重复劳动，而且会把「非 SQLite 一律跳过」的旧判定留在 shell 里
#   （R3 m-6/m-7：空串/非法 scheme 曾因此落到 SQLAlchemy traceback，shell 分支
#   又没有 CI 守护）。
# - 空串 / 未设置 / 非法 scheme：这里 fail-closed，明确中文文案 + exit 2，
#   且绝不回显 URL 内容（可能含口令）。覆盖：`tests/test_entrypoint_shell.py`。
# ---------------------------------------------------------------------------
DB_URL=${FA_DATABASE_URL:-}
# 去掉首尾空白；只影响传给后续工具的值，不改变 URL 语义。
DB_URL=$(printf '%s' "$DB_URL" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')
DB_URL_LC=$(printf '%s' "$DB_URL" | tr 'ABCDEFGHIJKLMNOPQRSTUVWXYZ' 'abcdefghijklmnopqrstuvwxyz')

case "$DB_URL_LC" in
  "")
    echo "[entrypoint] ERROR FA_DATABASE_URL 为空（未设置、空串或只有空白）：拒绝启动（fail-closed）" >&2
    echo "[entrypoint] 合法取值：postgresql+psycopg://…（唯一发布目标）或 sqlite:///…（过渡期历史库导入）" >&2
    exit 2
    ;;
  sqlite*|postgresql*)
    ;;
  *)
    # 只回显净化后的 scheme（允许 a-z0-9+.-，截断 20 字符）；没有 ":" 的输入
    # （可能根本不是 URL）一律显示 <none>。其余内容（host/userinfo/口令）不落输出。
    case "$DB_URL_LC" in
      *:*)
        DB_SCHEME=$(printf '%s' "$DB_URL_LC" | sed 's/:.*//' | tr -cd 'a-z0-9+.-' | cut -c1-20)
        ;;
      *)
        DB_SCHEME=""
        ;;
    esac
    echo "[entrypoint] ERROR FA_DATABASE_URL 的方言不受支持（scheme=${DB_SCHEME:-<none>}）：拒绝启动（fail-closed）" >&2
    echo "[entrypoint] 仅支持 postgresql（v1.1 唯一发布目标）或 sqlite（过渡期历史库导入）；URL 内容不回显" >&2
    exit 2
    ;;
esac

echo "[entrypoint] 执行数据库迁移（方言预检：SQLite=本地盘守卫，PG=连通性/版本/扩展/TLS，由迁移脚本与启动期 profile 承担）..."
python scripts/migrate_and_bootstrap.py \
  --database-url "$DB_URL" \
  --admin-username "${FA_BOOTSTRAP_ADMIN_USERNAME:-}" \
  --admin-password "${FA_BOOTSTRAP_ADMIN_PASSWORD:-}"

echo "[entrypoint] 启动 Console API..."
exec uvicorn console.main:app --host 0.0.0.0 --port 8000 --proxy-headers
