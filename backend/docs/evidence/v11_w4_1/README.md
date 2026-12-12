# v1.1 W4-1 —— SQLite→PG 存量数据迁移工具（真机演练证据）

- 卡：`t_e051428c` `[v1.1][W4-1] SQLite→PG 数据迁移工具`
- 分支：`v1.1/w4`（隔离 worktree），基线 `main@f0fccb8`
- 设计依据：`docs/design/v1.1/01_postgresql_migration.md` §7（迁移工具/校验清单/幂等与断点）、§11 DoD 第 4 条；`04_rollout_and_tasks.md` W4-1
- 目标 PG：`192.168.112.55:5432`，PostgreSQL **16.16**（`sslmode=disable`，测试服务器口令只经 `secret/pg.env` 注入，日志/报告里全部 `redact_url`）

## 交付物

| 文件 | 作用 |
|---|---|
| `scripts/migrate_sqlite_to_pg.py` | 迁移工具：`--source/--target/--dry-run/--resume/--fresh/--rollback/--verify-only` |
| `scripts/migrate_sqlite_to_pg_drill.py` | 一次性临时 PG 库上的 9 场景演练器（本目录报告的产出者） |
| `tests/test_migrate_sqlite_to_pg.py` | 8 个真实 PG 用例（`pg_only`，每用例一个隔离 schema） |
| `docs/evidence/v11_w4_1/drill_report.json` | 本目录证据主件（27 个断言全绿，含每个场景的工具原始报告） |
| `docs/evidence/v11_w4_1/drill.log` | 演练 stdout/stderr 全文 |
| `docs/evidence/v11_w4_1/pytest_migrate.log` + `migrate_tests.xml` | 8 个用例的 JUnit 证据 |
| `docs/evidence/v11_w4_1/audit_after.json` | 迁移耦合审计（`product_blocking` 与基线持平） |

## 工具实现要点（对照设计 §7）

| 设计条目 | 实现 |
|---|---|
| §7.1-0 preflight | 源库以 `file:<path>?mode=ro&immutable=1&uri=true` **只读**打开（不加锁、不写 WAL）；`integrity_check`/`foreign_key_check` 复用 W3-7 的方言实现 `console/db/dialect/sqlite_backup.verify_backup`；输出表数/行数/JSON 空串与非法值计数/BLOB 字节数/Alembic head |
| §7.1-1 schema | 目标库为 0 张表时跑 `alembic upgrade head`（`-x db_url` 优先，URL 的 `%` 转义）；非空且 head 不匹配 → fail-closed |
| §7.1-2 copy | 按 `inspect()` 得到的外键图做**拓扑排序**逐表搬运；**单表一个顶层事务**（数据 + `_migrate_run` 元数据同事务提交，绝不留半截表）；批大小 `--batch-size`（默认 1000），大表流式读取 |
| §7.1-3 sequences | `setval(pg_get_serial_sequence(...), max(id))`；回读 `last_value/is_called` 报 `nextval` |
| §7.1-4 verify | 7 项（见下），任一红灯退出码 1 |
| §7.3 幂等 | 元数据表 `_migrate_run(table_name PK, rows, sha256, done_at)`；`--resume` 按「行数一致」跳过；`--fresh` 要求空库；`--rollback` 清数据 + 删元数据表、保留 schema |
| §5.4 JSON | 16+ JSON 列按 ORM 元数据判定；空串默认 **fail-closed**（R3），`--allow-empty-json` 时按列形状兜底（数组列 `[]`、对象列 `{}`）并计入 preflight 报告；指纹对两侧采用同一兜底口径，避免「兜底映射」被误判为内容漂移 |
| §5.5 密文 | `fa_secrets.encrypted_value/nonce` 以 `bytea` 直传（**不经 base64、不解密、不读主密钥**，工具不 import 任何加解密模块）；校验只比密文 sha256 |

### 7 项校验（`VERIFY_CHECKS`，缺一不可）

1. `row_counts` —— 逐表行数相等；
2. `content_fingerprint` —— 每表「按主键排序的逐行规范化 JSON」sha256 一致 + 抽样 200 行逐字段比对（`fa_secrets` 只比密文 sha）；
3. `pk_set_hash` —— 主键集合哈希一致；
4. `secret_ciphertext` —— `encrypted_value‖nonce‖key_version‖algorithm` 逐行 sha256 无损；
5. `alembic_head` —— 源 = 目标 = 代码 head（`0014_backup_metadata`）；
6. `foreign_keys` —— 源 `foreign_key_check` 无违规 + 目标库全部 FK 孤儿计数为 0；
7. `business_invariants` —— `runtimes.applied_version_id` 可解析、`profile_artifacts.sha256 == sha256(body)`、`config_versions` 每模板 `version_no` 连续、`audit_events` 条数与最早/最晚时间一致、`metric_samples` 序列 `nextval > max(id)`、`config_assignments.runtime_id` 全覆盖。

## 演练结果（`drill_report.json`）

样本库：Alembic 建表到 head + 造数 **36 张表 / 1542 行 / 21 张非空**，含 users/roles/nodes/runtimes/config_templates/config_versions/config_assignments/secrets/provider_presets/profiles/profile_artifacts/channels/skills(6 表)/metric_samples(1200 行)/audit_events(300 行)；刻意包含 1 处空串 JSON、unicode、嵌套 JSON、3 份 BLOB 密文、多版本配置、自增 ID。

| 场景 | 期望 | 实测 |
|---|---|---|
| S1 `--dry-run` | 0，且目标库仍为空 | exit=0，1.77s，计划 36 表/1542 行，目标库 0 表 |
| S2 严格模式遇空串 JSON | 1（R3 fail-closed） | exit=1，红项 `source_json_valid`（`fa_runtimes.applied_config_json` empty_string=1） |
| S3 正式迁移 `--allow-empty-json --fresh` | 0 且 **7/7** | exit=0，3.67s，copy 36 表/1542 行，verify **7/7**，`sequences` max_id=1200 → nextval=1201 |
| S4 Secret 密文独立复核 | 与源库逐字节相同 | 3/3 行 sha256 相同（不经工具，另开 psycopg 连接读 bytea） |
| S5 `--verify-only` | 0 且 7/7 | exit=0，3.06s，7/7 |
| S6 **故意改源库 1 行** | 1 且红项是内容指纹 | exit=1，`content_fingerprint=False`，命中表 `fa_channels`（行数/主键/外键/head 均绿 → 只有内容指纹红） |
| S6' 还原后 | 0 且 7/7 | exit=0，7/7 |
| S7 `--rollback` | 0，逐表 0 行、元数据表消失、schema 保留 | exit=0，清空 36 表，`remaining_rows={}`，`metadata_table_present=False`，head=`0014_backup_metadata` |
| S8 `--fail-after 5`（故障注入） | 3，仅 5 表落库且行数完整 | exit=3，已提交 5 表行数与源库一致，其余 31 表 0 行 |
| S8' `--resume` | 0，跳过 5 表、**不重复不丢** | exit=0，`skipped_resumed=5`，copy 31 表，逐表行数 == 源库，7/7 |
| S9 再 `--resume` | 0，全部跳过、行数不变 | exit=0，copy=0、skipped=36，行数不变，7/7 |

合计 **27 个断言全绿**（`ok=true, failed=0`）。临时库 `fa_w4_drill_<tag>` 在演练结束即 `DROP ... WITH (FORCE)`（报告中 `dropped_databases` 可核）。

> 演练期间发现并修掉一个**真实缺陷**：psycopg3 在「已有隐式事务」时 `connection.transaction()` 只开 SAVEPOINT，
> 导致「单表事务」实际不落盘、进程被杀后 `--resume` 依赖的元数据全部丢失。改为 `unit_of_work()`
> （先显式 `commit()` 再进顶层事务）后，S8/S8' 才真正证明「中断不重复、不丢」。

## 测试证据

```
FA_TEST_DB_DIALECT=postgres FA_TEST_PG_URL=<secret/pg.env 派生> \
  python -m pytest -o addopts="" tests/test_migrate_sqlite_to_pg.py -q
→ 8 passed（11.93s）       # 证据：pytest_migrate.log / migrate_tests.xml
```

用例：dry-run 不写库、严格模式 fail-closed、7 项全绿 + 密文无损 + 序列对齐、改 1 行被 verify 抓出（且只有内容指纹红）、rollback 后可再次迁移、中断 + resume 幂等（含第二次全跳过）、`--fresh` 拒覆盖、工具源码不出现任何加解密/主密钥符号、URL/方言校验不回显口令。

## 双矩阵（设计 §9.1 / G7：发布基线以 PG 全量为准）

| 矩阵 | 命令 | 结果 | 证据 |
|---|---|---|---|
| **PostgreSQL 16.16 全量（发布基线）** | `scripts/test_matrix.sh postgres`（`FA_TEST_DB_DIALECT=postgres`、每用例独立 schema、`FA_PG_DUMP_BIN/FA_PG_RESTORE_BIN` 指向 `docs/evidence/v11_w3_4/scripts/shim/` 的容器内 pg_dump/pg_restore 转发，口令不出本机） | **1334 passed / 1 skipped / 185 deselected / 0 failed**（819.05s） | `postgres_matrix.log` / `postgres_matrix.xml` |
| SQLite 过渡期回归 | `scripts/test_matrix.sh sqlite`（`-m "not pg_only"`） | **1465 passed / 3 skipped / 52 deselected / 0 failed**（533.30s） | `sqlite_matrix.log` / `sqlite_matrix.xml` |

- PG 矩阵内 `tests/test_migrate_sqlite_to_pg.py` **8 个 `pg_only` 用例全部实跑通过**（走真实 PG16 + 隔离 schema）。
- PG 唯一 skip 是 `test_openapi_contract_sync` 的**仓外副本参数**（`/opt/data/profiles/backend_dev/cache/docs/contracts/openapi.json` 不存在；仓内 `docs/contracts/openapi.json` 副本用例实跑通过）。
- SQLite 3 条 skip 的实测原因（取自 JUnit `skipped message`）：① 64 位平台 `c_long`/`c_ulong` 读数一致，`test_f_type_read_is_unsigned` 无法复现符号位问题；② `FA_TEST_PG_URL` 未设置，`test_pg_fresh_install_roundtrip` 跳真实 PG 往返（该用例在 PG 矩阵内实跑）；③ 同上的仓外副本参数路径不存在。
- 对照（非基线）：不注入 pg 客户端 shim 时同口径跑 **1328 passed / 7 skipped / 185 deselected / 0 failed**（789.35s，`postgres_matrix_no_shim.log/.xml`）；多出的 6 条 skip 全部是 `pg_dump/pg_restore` 客户端缺失类（c04 升级链路、console 备份端点、operation 幂等升级、`test_pg_backup` 两条、sec005 审计哈希），仅用于说明 skip 来源，不改变基线结论。
- **零泄漏核验**：4 个矩阵日志/JUnit 内 `PG_OWNER_PASSWORD` 命中数 **0**（`grep -c -F`），URL 一律 `redact_url` 输出。

## 迁移耦合审计（`audit_after.json`）

| 指标 | 基线 `main@f0fccb8` | 本卡 |
|---|---:|---:|
| `product_blocking` | 166 | **166** |
| `product_adapter_business` | 0 | **0** |
| 本卡新增文件的 blocking 命中 | — | **0**（工具 4 处 `sqlite_url`/`sqlite_file_binding` 均为 adapter 级；演练器 5 处 adapter） |

工具刻意不持有 SQLite 专有语句：连接走 `sqlite:///file:...?mode=ro&immutable=1&uri=true`，结构内省走 SQLAlchemy `inspect()`，
`integrity_check`/`foreign_key_check` 复用 `console/db/dialect/sqlite_backup.verify_backup`——即 W4-6 退役时唯一需要登记的
SQLite 依赖面就是「导入源读取」这一处 adapter。

## 复现命令

```bash
# 1) 演练（需要 createdb 权限；口令只从 secret/pg.env 读取，不落日志）
set -a && . /opt/data/projects/flash-agent/secret/pg.env && set +a
FA_TEST_PG_URL="postgresql+psycopg://${PG_OWNER_USER}:${PG_OWNER_PASSWORD}@${PG_HOST}:${PG_PORT}/${PG_DATABASE}?sslmode=disable" \
  python scripts/migrate_sqlite_to_pg_drill.py --report docs/evidence/v11_w4_1/drill_report.json

# 2) 真实数据演练（生产同构快照，先把源库升到 head）
python scripts/migrate_and_bootstrap.py --database-url "sqlite:////data/flash_agent_console.db"
python scripts/migrate_sqlite_to_pg.py --source "sqlite:////data/flash_agent_console.db" \
  --target "$FA_TARGET" --dry-run --report /tmp/dryrun.json
python scripts/migrate_sqlite_to_pg.py --source ... --target ... --resume --report /tmp/migrate.json
python scripts/migrate_sqlite_to_pg.py --source ... --target ... --verify-only
python scripts/migrate_sqlite_to_pg.py --source ... --target ... --rollback   # 回退逃生
```

退出码：`0` 全绿 / `1` 校验红或迁移失败 / `2` 参数环境错误 / `3` 故障注入模拟中断。

## 边界与遗留（交 W4-2 / W4-6）

1. 本卡只证明**工具正确性**（真机 PG16 + 隔离库）；生产同构规模计时、两次演练与回退 10 分钟 `/ready` 属 W4-2。
2. 迁移窗口的「Console 只读冻结」由部署层（API 只读开关 / 停写）承担，工具只做 preflight 一致性与「读取行数≠preflight 计数」检测（会 fail-closed）。
3. 源库必须已在 Alembic head（否则 preflight 直接失败）。**v1.1 W4-6 R1 更新**：源库升级不再经
   `migrate_and_bootstrap.py`（运行期入口已 PG-only fail-closed），改用
   `python scripts/migrate_sqlite_to_pg.py --source <源库> --upgrade-source`——
   沿冻结链 0001→0014 升级**源库副本**（原库只读、sha256 不变），再用 `--source` 指向副本迁移。
   不在正式迁移里自动升级源库（避免同时改两端 schema）的边界不变。
4. `--allow-empty-json` 的兜底映射需在 `--verify-only` 时带同一开关（报告会记录 preflight policy）；该约束已写进工具 docstring。
