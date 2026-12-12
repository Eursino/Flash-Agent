# 工程日志 · v1.1 W4-1 SQLite→PG 存量数据迁移工具（2026-11-25）

- 卡：`t_e051428c`；分支 `v1.1/w4`（隔离 worktree），基线 `main@f0fccb8`；**未 push、未改 main**
- 设计依据：`docs/design/v1.1/01_postgresql_migration.md` §7 / §11 DoD-4；`04_rollout_and_tasks.md` W4-1
- 证据目录：`docs/evidence/v11_w4_1/`（演练报告 27 断言、pytest JUnit、审计 JSON）

## 1. 交付内容

| 文件 | 行数 | 说明 |
|---|---:|---|
| `scripts/migrate_sqlite_to_pg.py` | ~1830 | 迁移工具（preflight→schema→copy→sequences→verify，含 `--dry-run/--resume/--fresh/--rollback/--verify-only`，故障注入 `--fail-after` 仅供幂等演练） |
| `scripts/migrate_sqlite_to_pg_drill.py` | ~1050 | 演练器：临时 PG 库 + 样本 SQLite 库 + 9 场景 → JSON 报告 |
| `tests/test_migrate_sqlite_to_pg.py` | ~450 | 8 个 `pg_only` 用例（真实 PG16、每用例独立 schema） |

## 2. 关键设计决定（含为什么）

1. **源库只读、且不持有 SQLite 专有语句**：连接串 `sqlite:///file:<path>?mode=ro&immutable=1&uri=true`（设计 §7.1 的只读要求，且不写 WAL/不改 mtime）；结构内省用 SQLAlchemy `inspect()`（表/列/主键/外键），`integrity_check`/`foreign_key_check` 复用 W3-7 已收敛的 `console/db/dialect/sqlite_backup.verify_backup`。结果：新增文件的 `product_blocking` 命中 = **0**，耦合审计 `product_blocking` 与基线持平（166）。
2. **目标库用 psycopg3 直连而非 ORM**：迁移是「按列搬运」，不需要业务语义；用 `information_schema` 判定目标列类型（`jsonb`/`bytea`/数值），逐列转换显式可见——JSON 文本转 `Jsonb`、BLOB 直传 `bytes`、时间戳仍是 TEXT（R7）。
3. **单表一个顶层事务**：数据 + `_migrate_run` 元数据同事务提交，这是 `--resume` 精确续传的前提（也是 S8 能证明「中断不重复不丢」的原因）。
4. **指纹口径统一**：`sha256(按主键排序的逐行规范化 JSON)`；`jsonb` 会规范化空白/键序，因此两侧都走 `json.dumps(sort_keys, separators)`；`fa_secrets` 只比密文 sha256，绝不回显值。
5. **空串 JSON 默认 fail-closed（R3）**：SQLite 侧有 `json_valid` CHECK 的列本来写不进空串，真正会命中的是无 CHECK 的 `fa_runtimes.applied_config_json`（历史写法的 `''`）。`--allow-empty-json` 按列形状兜底（数组列 `[]`/对象列 `{}`，从 ORM `server_default='[]'` 推导），且**指纹使用同一兜底口径**，否则「兜底映射」会被自己的 verify 判成内容漂移。
6. **`--rollback` 不受 JSON 严格闸门阻挡**：回退是逃生通道，不能被与回退无关的历史脏值挡住（工具内已按此分支处理并有注释）。
7. **不自动升级源库 schema**：源库不在 head 时 preflight 直接失败并提示先跑 `scripts/migrate_and_bootstrap.py`；避免工具同时改两端 schema。

## 3. 演练中发现并修掉的真实缺陷

| # | 缺陷 | 现象 | 修复 |
|---|---|---|---|
| D1 | psycopg3 `connection.transaction()` 在**已有隐式事务**时只开 SAVEPOINT | 内省的 `COUNT(*)` 已隐式开事务 → 「单表事务」退出只释放保存点；`--fail-after` 退出 3 后目标库**一行都没有**，`_migrate_run` 也空，`--resume` 退化成全量重跑 | 新增 `PgTarget.unit_of_work()`：先显式 `commit()` 再进顶层事务；S8/S8' 复验 5 表完整 + resume 跳过 5 表 |
| D2 | 严格模式样本无法构造（`permissions_json` 有 `json_valid` CHECK） | 造数阶段就 `IntegrityError` | 空串样本改放无 CHECK 的 `applied_config_json`；同时确认「有 CHECK 的 JSON 列不可能出现空串」这一事实写进证据 |
| D3 | 演练断言把「非空表数量 = 5」当作中断证据 | 拓扑序前 5 张表恰好都是空表 | 改为断言「已提交表清单 = 5 且这些表行数与源库相等，其余 0 行」 |
| D4 | `--fail-after` 中断时报告里 `copy` 为空 | 异常发生在 `copy_tables` 返回之前 | `copy_tables(progress=report["copy"])` 原地更新，中断也能看到已提交表 |
| D5 | alembic `Config.set_main_option` 的 `%` 插值 | 隔离 schema 的 URL 含 `options=-csearch_path%3D...`，直接设 URL 会被 configparser 吃掉 | 与生产入口同口径：`Config(..., cmd_opts=x=["db_url=..."])` + URL 内 `%`→`%%` |

## 4. 验证证据（全部真机）

- **演练**：`docs/evidence/v11_w4_1/drill_report.json` —— 36 表 / 1542 行 / 21 非空表；S1~S9 **27 个断言全绿**；`ok=true, failed=0`；临时库演练后 DROP。
  - S3 迁移 3.67s、verify 7/7；`sequences` max_id=1200 → nextval=1201；密文 3/3 逐字节相同。
  - S6 改源库 1 行 → `content_fingerprint=False` 且命中 `fa_channels`，其余 6 项保持绿（证明灵敏度且定位准确）。
  - S8/S8' 中断 → `--resume` 跳过 5 表、31 表续传、逐表行数与一次跑完全等；S9 再 resume 全跳过（第二次幂等）。
- **测试**：`tests/test_migrate_sqlite_to_pg.py` → **8 passed**（PG 矩阵，隔离 schema；日志 `pytest_migrate.log`、`migrate_tests.xml`）。
- **耦合审计**：`product_blocking` 166 → **166**（持平），`product_adapter_business` 保持 0。
- **PostgreSQL 16.16 全量矩阵（G7 发布基线）**：`scripts/test_matrix.sh postgres`（`FA_TEST_DB_DIALECT=postgres`，每用例独立 schema，`FA_PG_DUMP_BIN/FA_PG_RESTORE_BIN` 走 `docs/evidence/v11_w3_4/scripts/shim/` 的容器内 pg_dump/pg_restore 转发、口令不出本机）→ **1334 passed / 1 skipped / 185 deselected / 0 failed**（819.05s，`postgres_matrix.log` + `postgres_matrix.xml`）。本卡 8 个 `pg_only` 用例在矩阵内实跑通过；唯一 skip 是 openapi 仓外副本参数。对照（不注入 pg 客户端 shim）：1328 passed / 7 skipped / 0 failed（789.35s，`postgres_matrix_no_shim.*`，多出的 6 条 skip 全为 pg 客户端缺失类）。
- **SQLite 过渡期矩阵**（本卡只新增 scripts/tests，未改产品代码）：`-m "not pg_only"` 全量 **1465 passed / 3 skipped / 52 deselected / 0 failed**（533.30s，`sqlite_matrix.log` + `sqlite_matrix.xml`）。3 条 skip 的**实测原因**（逐一取自 JUnit `skipped message`，非「缺 pg_dump/pg_restore 客户端」）：
  1. `tests/test_fs_guard.py::test_f_type_read_is_unsigned` —— 64 位平台上 `c_long`/`c_ulong` 读数一致，无法复现符号位问题（环境性跳过）；
  2. `tests/test_migration_dialects.py::test_pg_fresh_install_roundtrip` —— `FA_TEST_PG_URL` 未设置，跳过真实 PG 迁移往返（该用例在 PG 矩阵里实跑）；
  3. `tests/test_openapi_contract_sync.py::test_contract_matches_live_app_spec[/opt/data/profiles/backend_dev/cache/docs/contracts/openapi.json]` —— 参数化传入的**仓外副本路径**不存在（仓内 `docs/contracts/openapi.json` 副本用例已实跑通过）。

## 5. 安全纪律

- 口令零泄漏：目标/源 URL 一律经 `shared.protocols.urls.redact_url(s)` 输出；演练器与测试的 stdout/stderr 尾巴也过 `redact_urls` 后才进报告；证据文件内不含 `PG_OWNER_PASSWORD` 明文。
- 密文零明文：`fa_secrets` 只比 sha256，报告里不出现任何密文/长度；工具不 import 加解密模块、不读主密钥（有静态用例守护）。
- 生产库零触碰：演练只在 `fa_w4_drill_<tag>` 一次性库上建表/写数/回退/DROP；`--target` 指向的库只做内省。

## 6. 遗留与交下游

1. **W4-2**：生产同构规模（metric_samples/audit_events 真实量级）计时、连续两次演练、回退 10 分钟内 `/ready` 200。
2. **W4-6**：SQLite 退役时唯一需要登记的「导入源读取」依赖面就是本工具的 `sqlite:///file:...mode=ro` 一处（adapter 级）；`--rollback` 语义是「清空 PG 数据」，与设计 §9.4 的文件级快照回退互补。
3. 迁移窗口的写入冻结仍由部署层开关负责；工具只做「读取行数 ≠ preflight 计数」一致性检测（fail-closed）。
4. `--verify-only` 必须带与迁移时相同的 `--allow-empty-json`（否则兜底映射会被判为内容漂移）——已在 docstring 与 README 标注。
