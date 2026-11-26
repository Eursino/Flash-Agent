# 证据包 — v1.1 W4-3c（W4-3b R1 四 MINOR 加固）

- 任务：`t_ce2db686`；分支 `v1.1/w4-3c`；基线 `main@aa84b5c`
- 对照基线树：`/opt/data/profiles/backend_dev/cache/scratch/w4-3c-base`（detached `aa84b5c`）
- 本卡树：`/opt/data/profiles/backend_dev/cache/scratch/w4-3c`（`v1.1/w4-3c`）
- 所有结论都是**布尔断言 / 计数**；探针对 URL 与口令只做布尔判断，不输出原文。

## 1. 文件

| 文件 | 内容 |
|---|---|
| `w43c_evidence.json` | A-1/A-2/A-3 的基线 vs 本卡前后对照（机器可读，含 stdout/stderr 尾部） |
| `w43c_probe_evidence.log` | 同上探针的摘要输出 |
| `lock_and_escape_tests.log` | 定向用例：`tests/test_alembic_url_escape.py` + `tests/test_migrate_bootstrap_lock.py` → **18 passed** |
| `postgres_matrix.log` / `postgres_matrix.xml` | PG 全量矩阵（`-m "not sqlite_only"`）：**1431 passed / 8 skipped / 0 failed / 0 errors**（1439 collected，850.78s；8 skip 全为环境产物：6× 无 pg_dump/restore、1× worktree 外契约副本、1× 平台符号位） |
| `credentials_scan.log` | 凭据扫描（3 个真实口令逐字节 + DSN/异常签名）→ 0 命中 |
| `scripts/w43c_probe_evidence.py` | A/B 探针主程序（建隔离 schema、持锁、spawn 迁移子进程） |
| `scripts/w43c_runner.py` | 在指定代码树里跑 drill / harness 的「含 % 的 DSN」迁移，输出布尔 JSON |
| `scripts/w43c_scan_secrets.py` | 凭据扫描器 |

## 2. A-3（security）：`%` 插值 → 口令回显（两个旁路入口）

探针用「含 `%` 的 DSN」（`options=-csearch_path%3D<schema>`，与生产里授权 schema 的写法同源）：

| 入口 | 基线 `aa84b5c` | 本卡 |
|---|---|---|
| `scripts/backup_restore_drill.py::alembic_upgrade` | `ValueError`，`error_is_interpolation=true`，**`error_contains_password=true`** | `ok=true`，36 张 `fa_` 表 |
| `tests/e2e/harness.py::ConsoleHarness.migrate` | `ValueError`，`error_is_interpolation=true`，**`error_contains_password=true`** | `ok=true`，36 张 `fa_` 表 |

「口令含 `%`」的真角色端到端（复刻 R1 §A.5 口径）见 `tests/test_alembic_url_escape.py::test_percent_password_role_end_to_end`：
新建 `LOGIN` 角色，口令 `W43c%12%cd-…`（URL 内编码为 `%25`）→ `migrate_and_bootstrap.py` **exit 0**、
36 张表、输出无口令 / 无编码口令 / 无整条 URL / 无 `invalid interpolation syntax`。

## 3. A-1 / A-2：释放日志真实性与等锁上限

| 场景 | 观测 | 基线 `aa84b5c` | 本卡 |
|---|---|---|---|
| A-2 持锁者不释放，等待 5s | 5s 内零输出且进程仍存活 = 静默 hang | `silent_hang=true` | `has_wait_log=true`，`silent_hang=false` |
| A-1 取锁被 `statement_timeout=500` 打断 | 未持锁却打印「已释放迁移锁」 | `claims_release=true` | `claims_release=false`，`claims_acquire=false` |
| A-2 等锁超时（`FA_MIGRATION_LOCK_TIMEOUT_SECONDS=2`） | `test_lock_wait_timeout_is_bounded_and_logged` | —（无该能力） | exit 2、stderr 含「等待迁移锁超时（2s，当前持有者 pid=<真实 pid>）」、0 张表落库 |
| A-2 非法上限 env | `test_invalid_lock_timeout_env_fails_closed` | — | exit 2、不猜等待策略 |
| M-3 中途失败释放 | `test_lock_released_when_migration_fails_midway` | 无自动化守护 | 「已取得」→「已释放」顺序断言 + 事后 `pg_try_advisory_lock=true` |

## 4. 复现

```bash
S=/opt/data/profiles/backend_dev/cache/scratch
export FA_TEST_PG_URL=...            # secret/pg.env：postgresql+psycopg://$PG_OWNER_USER:...@$PG_HOST:$PG_PORT/$PG_DATABASE?sslmode=disable
export FA_ALLOW_INSECURE_PG=1

# 定向用例（本卡树）
cd $S/w4-3c && FA_TEST_DB_DIALECT=postgres PYTHONPATH=$PWD \
  /opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python -m pytest -o addopts="" \
  tests/test_alembic_url_escape.py tests/test_migrate_bootstrap_lock.py

# A/B 探针（基线树 vs 本卡树）
/opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python \
  $S/w4-3c/docs/evidence/v11_w4_3c/scripts/w43c_probe_evidence.py \
  $S/w4-3c $S/w4-3c-base $S/w43c_evidence.json

# 凭据扫描
/opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python \
  $S/w4-3c/docs/evidence/v11_w4_3c/scripts/w43c_scan_secrets.py \
  $S/w43c_evidence.json $S/w4-3c/docs/fix_log_backend_v11_w4_3c_20261126.md
```
