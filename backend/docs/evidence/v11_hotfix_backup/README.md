# 证据包 — v1.1 HOTFIX-BACKUP（PG 备份/恢复口令脱敏发布缺陷）

- 任务：`t_f2375141`；分支 `v1.1/hotfix-backup`；基线 `main@36d4899`（本卡 HEAD 未 push、未改 main）
- 对照基线树：`/opt/data/profiles/backend_dev/cache/scratch/wt-base`（detached `36d4899`）
- 真实 PG：测试服务器 `192.168.112.55:5432`（`secret/pg.env`，`flashagent_owner` 具备 CREATEDB/SUPERUSER）
- `pg_dump`/`pg_restore`：本机无客户端二进制，经
  `FA_PG_DUMP_BIN="docker exec -i -e PGPASSWORD fa-hotfix-pgcli pg_dump"` /
  `FA_PG_RESTORE_BIN="… pg_restore"`（`pgvector/pgvector:pg16` 容器内 **PostgreSQL 16.16**，
  与服务器同版本）。口令仍只经 `PGPASSWORD` 环境变量传递：`-e PGPASSWORD`（无值）把 docker CLI
  的 env 透传进容器，**不进 argv**。
- 所有结论都是**布尔断言 / 计数**；探针只做布尔判断，不输出任何口令原文。

## 1. 缺陷与修复

`console/db/backup.py::_as_pg_url(target: Engine | URL | str)` 旧实现：

```python
if isinstance(target, Engine):
    return make_url(str(target.url))      # ← str(URL) 默认 hide_password=True → 口令变成 ***
```

`_pg_connection_args()` 再把 `url.password` 放进子进程 env → `PGPASSWORD=***` →
`pg_dump`/`pg_restore` 一律 `FATAL: password authentication failed`。
影响面：`POST /api/v1/backups`（`console/api/routes/ops.py` → `backup_service` → `profile.export_backup`
→ `create_postgres_backup`）与 `scripts/backup_restore_drill.py`（含恢复演练）全不可用。

修复（commit `29d1c88`）：

| 文件 | 改动 |
|---|---|
| `console/db/backup.py` | `Engine` 分支直接用 `target.url`（URL 对象自带真口令，不再 `str()` 重解析）；`str` 分支改 `make_url(target)`；`URL` 分支原样复用。docstring 写明「禁止 `str(URL)` 重解析」及其后果 |
| `console/db/dialect/postgres.py` | 同类审计：`verify_startup` 的 `make_url(str(engine.url))` → `engine.url`（该处只用 host/sslmode，但属同一脱敏陷阱，一并消除） |

### 同类审计（全仓）

`grep -rn "make_url(\|str(.*\.url" --include=*.py console runtime shared scripts node` + AST 扫描
（`scripts/hb_scan_secrets.py`，「真实调用」判定，注释/文档里的反面教材不计）：

- **把 URL 喂给外部进程的只有一个咽喉点**：`console/db/backup.py`（`pg_dump`/`pg_restore` + `PGPASSWORD`）。
  `grep -rn "pg_dump\|PGPASSWORD" --include=*.py console runtime scripts shared node` 除 `backup.py`
  外只剩 docstring/注释。
- 其余 `make_url(...)` 调用点（`console/config.py`、`console/db/dialect/__init__.py`、`fsguard.py`、
  `scripts/*`、`migrations/env.py`）拿的都是**配置里的原始 DSN 字符串**，没有 `str(URL)` 脱敏回环。
- 显式 `render_as_string(hide_password=True)` 的两处（`skill_backfill_service.py` 快照、`_url_without_secret`）
  只用于**写日志/快照**，且再经 `redact_url`，属正确用法。
- AST 扫描结果：`masked_url_reparse_sites=0`。

## 2. A/B（基线红 → 修复绿）

同一份用例 / 同一份脚本，在两个代码树上各跑一遍：

| 入口 | 基线 `36d4899` | 本卡 | 证据文件 |
|---|---|---|---|
| 新增回归用例（`tests/test_pg_backup.py`） | **2 failed / 1 passed**（`_as_pg_url` 返回 `***`；真实 PG drill 认证失败） | **17 passed**（整文件） | `baseline_new_tests.log` / `fixed_backup_unit_tests.log` |
| `POST /api/v1/backups`（`test_console_api.py::test_backup_endpoints`，真实 HTTP 端点） | **1 failed**：`{"code":"BACKUP_FAILED", … "FATAL:  password authentication failed for user \"flashagent_owner\""}` | **通过**（201 + `status=succeeded` + `/verify` `integrity=ok`） | `baseline_api_backups.log` / `fixed_api_backups.log` |
| `scripts/backup_restore_drill.py`（口令含特殊字符的真角色） | **rc=1**，`error=BackupError: pg_dump 失败（退出码 1）… password authentication failed`，4 PASS / 1 FAIL | **rc=0，13/13 PASS** | `baseline_drill.log`+`baseline_drill_report.json` / `fixed_drill.log`+`fixed_drill_report.json` |

「口令含特殊字符」的真角色（`scripts/hb_probe_drill_special.py`）：`CREATE ROLE … LOGIN CREATEDB
PASSWORD '<含 % : @ / ? # & + ! = ~ 空格 $ 的 23 字符口令>'`（用 `psycopg.sql.Literal` 转义，不拼串），
DSN 经**环境变量**传入（不进 argv）。修复后演练报告：

```
backup:  size_bytes=106909, server_version="16.16 (Debian 16.16-1.pgdg12+1)"
restore: table_count=36, alembic_head=0014_backup_metadata, integrity=ok
checks:  13/13 PASS（含 pg_restore --list 校验、逐表行数一致、head 一致、恢复库不含备份后新增数据）
```

新增/补充的用例（`tests/test_pg_backup.py`）：

1. `test_as_pg_url_keeps_real_password_for_subprocess` — `Engine → URL` 不得丢口令；
   `_pg_connection_args()` 的 `PGPASSWORD` 必须是真口令，且口令不进 argv（基线红：`assert '***' == 'Pa$$ …'`）。
2. `test_pg_backup_restore_drill_with_special_char_password` — 真实 PG、特殊字符口令角色端到端
   `pg_dump -Fc → pg_restore --list → pg_restore 到全新空库 → 逐表行数比对`（基线红：认证失败）。
3. `test_pg_dump_failure_message_redacts_special_password` — 失败路径同样只经 `PGPASSWORD`，
   异常文本里口令被 `***` 替换（凭据安全回归，两棵树都绿）。

## 3. PG 全量矩阵

`FA_TEST_DB_DIALECT=postgres FA_TEST_PG_URL=… FA_PG_DUMP_BIN=… FA_PG_RESTORE_BIN=…`
`.venv/bin/python -m pytest -o addopts=""`（本卡树，HEAD `29d1c88`）：

```
1468 collected → 1467 passed / 1 skipped / 0 failed / 0 errors，880.65s
skip 唯一原因（环境产物，非本卡引入）：tests/test_fs_guard.py::test_f_type_read_is_unsigned
        —— 64 位平台上 c_long/c_ulong 读数一致，无法复现符号位问题
```

矩阵用 `FA_PG_*_BIN` 注入 docker 内客户端后，上一卡 8 个「无 pg_dump/pg_restore」跳过项
**全部实跑通过**（含 `test_console_api.py::test_backup_endpoints`、`test_pg_backup.py` 真实 PG 组、
`tests/test_c04_upgrade.py` 的备份链路）。证据：`postgres_matrix.log` / `postgres_matrix.xml`。

## 4. 凭据扫描（0 命中）

`python scripts/hb_scan_secrets.py`：

```
files_scanned=1166（git ls-files + 本证据包全部文件）
secret_variants=9（secret/pg.env 的 3 个真实口令 × {原文, URL 全编码, quote_plus}）
secret_hits=0
masked_url_reparse_sites=0
SCAN_OK=True
```

另：修复不改变脱敏口径——`_redact()`（口令字面量 + `redact_url`）覆盖 `pg_dump`/`pg_restore` 的
stderr 尾部；`render_as_string(hide_password=False)` **只**用于构造子进程 DSN / 测试期望值，不落日志。

## 5. 文件

| 文件 | 内容 |
|---|---|
| `baseline_new_tests.log` | 基线树上新增 3 条用例：2 failed / 1 passed（含 `***` 断言失败与 `password authentication failed` 原文） |
| `baseline_api_backups.log` | 基线树上 `POST /api/v1/backups` 非 201 的业务错误体（`BACKUP_FAILED` + `password authentication failed` 原因） |
| `baseline_drill.log` / `baseline_drill_report.json` | 基线树 `scripts/backup_restore_drill.py`（特殊字符口令角色）rc=1 与报告 |
| `fixed_backup_unit_tests.log` | 本卡树 `tests/test_pg_backup.py` 全文件 17 passed |
| `fixed_backup_and_alembic_tests.log` | `tests/test_pg_backup.py` + `tests/test_alembic_url_escape.py` 23 passed |
| `fixed_api_backups.log` | 本卡树 `test_backup_endpoints` + `test_sec005_audit_before_after.py` 5 passed |
| `fixed_drill.log` / `fixed_drill_report.json` | 本卡树演练 13/13 PASS（106909 B / 36 表 / head 0014） |
| `postgres_matrix.log` / `postgres_matrix.xml` | PG 全量矩阵 1467 passed / 1 skipped / 0 failed |
| `credentials_scan.log` | 凭据 + 同根写法扫描 0 命中 |
| `scripts/hb_probe_drill_special.py` | 特殊字符口令角色 + 演练脚本 A/B 探针（DSN 走 env） |
| `scripts/hb_scan_secrets.py` | 凭据扫描 + AST 同根写法扫描 |
| `scripts/hb_make_pg_env.py` | 由 `secret/pg.env` 生成测试环境变量文件（0600） |
| `scripts/hb_junit_summary.py` | junit 汇总（计数 + skip/fail 用例名） |

## 6. 复跑

```bash
cd backend/flash-agent-backend
python <scratch>/hb_make_pg_env.py && set -a && . <scratch>/pg_test_env.sh && set +a
docker run -d --name fa-hotfix-pgcli pgvector/pgvector:pg16 sleep infinity   # 提供 pg_dump/pg_restore
.venv/bin/python -m pytest -o addopts="" tests/test_pg_backup.py -k "special or keeps_real_password"
.venv/bin/python -m pytest -o addopts="" --junitxml=<out>.xml          # 全量矩阵
.venv/bin/python docs/evidence/v11_hotfix_backup/scripts/hb_probe_drill_special.py [<代码树>]
.venv/bin/python docs/evidence/v11_hotfix_backup/scripts/hb_scan_secrets.py
```
