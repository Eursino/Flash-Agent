# 工程日志 · v1.1 W4-1h · 迁移工具运维护栏加固（R1 六 MINOR + W4-6 R3 三 MINOR）

- **卡片**：`t_e8a2f36f`（`[v1.1][W4-1h] 迁移工具运维护栏加固`）
- **基线**：`main` @ `564a14b`（W4-6 WAL 闸门已合入），本卡分支 `v1.1/w4-1h`
- **审查输入**：`docs/code_review_report_v11_w4_1_r1.md` §2（MINOR-1…6）+
  `docs/code_review_report_v11_w4_6_r3.md` §6（MINOR-1…3）
- **改动面**：`scripts/migrate_sqlite_to_pg.py`、`scripts/migrate_sqlite_to_pg_drill.py`、
  `tests/test_migrate_sqlite_to_pg.py`；`docs/`（本日志 + `docs/evidence/v11_w4_1h/`）。
  `console/`、`runtime/`、`deploy/` **零改动**；未 push、未改 `main`
- **结论**：九项全部修复（无一登记豁免），每条都有对应用例；8 条新用例在
  `564a14b` 上 **8/8 红**、本卡分支 **8/8 绿**；PG 全量矩阵 **0 failed**；凭据 0。

---

## 1. 九项问题 → 修复清单

| # | 项（来源） | 修复前（实测） | 修复后 | 落点 |
|---|---|---|---|---|
| 1 | **W4-1 MINOR-1 / W4-6 R3 MINOR-3** `verify` 排序口径依赖库默认排序 → 混合大小写/非 ASCII 主键假红 | 主键加 `U-3/a-3/Z-3/_3` 后迁移：`exit 1`，`content_fingerprint` + `pk_set_hash` 红，数据实际一致 | `exit 0`、7/7 绿；两侧统一**逐字节序** | `SqliteSource.order_by_sql`（`COLLATE BINARY`）、`PgTarget.iter_rows`（文本列 `COLLATE "C"`） |
| 2 | **MINOR-2** preflight 的 integrity 绕开 `immutable=1`（建 `-wal/-shm`，只读目录直接失败） | `verify_sqlite_source` 用 `mode=ro`：WAL 模式库被体检后留下 `-shm`；0500 目录下 `attempt to write a readonly database` | `mode=ro&immutable=1`：不建边车、0500 目录可体检；报告登记 `read_mode` | `verify_sqlite_source` |
| 3 | **MINOR-3** `--rollback` 无护栏（无二次确认、不校验目标身份） | `--rollback` 一条命令清 36 表，`exit 0`；无 `_migrate_run` 的库同样被清 | 必须 `--yes`（否则 exit 2，且**一行未动**）；`_migrate_run` 非空 + head==代码 head 才放行；`--force-rollback` 显式越过并在报告登记 `forced` | `rollback_guards` / `main()` 参数校验 |
| 4 | **MINOR-4** 追加式表整表替换 → 撞 append-only 触发器，裸驱动异常 | 删 `fa_audit_events` 元数据行后 `--resume`：`RaiseException: audit events are append-only` | 明确文案（点名表 + `--rollback --yes` 可执行路径），零数据丢失；preflight 报告列出 append-only 表 | `copy_tables`、`PgTarget.append_only_tables`、`APPEND_ONLY_TABLES` |
| 5 | **MINOR-5** `--resume` 只比行数，源库改 1 行仍跳过 | 改 `fa_channels.name`（行数不变）后 `--resume`：36 表全跳过、`exit 1`（表现为「校验失败」） | 重算源侧内容指纹与 `_migrate_run.sha256` 比对 → 该表重迁（`resume_rejected` 记录原因），`exit 0` 7/7，目标库拿到新值 | `source_fingerprint`、`copy_tables`、`metadata_tables`（补 `source_head`） |
| 6 | **MINOR-6** `--rollback` 只清「源库 ∩ 目标」计划内表，计划外残留仍报 ok | 目标库造 `fa_review_extra`+1 行 → `--rollback`：`exit 0`、`ok=true`、该行仍在 | 清空目标库**全部** `fa_` 表（计划外一并清并登记 `unplanned_fa_tables`）；非 `fa_` 表仍有数据 → `ok=false`、`exit 1`（`other_tables_with_rows`） | `run_rollback` |
| 7 | **W4-6 R3 MINOR-1** `--rollback` 被 WAL 闸门挡住（逃生通道不可用） | live-WAL（12,392 B）时 `--rollback`：`exit 1`（旧码 `52ec3c0` 是 `exit 0`） | `--rollback` 走独立路径：**不读源库数据**、只登记 WAL 状态；迁移/体检仍 fail-closed | `_run_rollback`、`_run` 分支 |
| 8 | **W4-6 R3 MINOR-2** `-wal` stat 失败按「0 字节」放行（fail-open 边界） | `-wal` 是同名目录/悬空符号链接时 `wal_bytes=0` → 闸门放行 | `_sidecar_bytes`：`EACCES`/悬空 symlink/非普通文件 → `MigrationError`（确认不了就停） | `_sidecar_bytes`、`wal_files` |
| 9 | **MINOR-1/2/5 配套**：不可变读 + 排序口径 + resume 的文档口径 | 文档/文案仍写 `mode=ro`、`resume 只比行数`、`--rollback` 无 `--yes` | 模块 docstring、`--help`、`scripts/sqlite_upgrade` 之外无文档漂移；`--rollback` 与「drop schema 重建」的边界写进 `run_rollback` docstring + 模块用法 | 模块 docstring / parser help |

### 1.1 为什么排序改「显式 collation」而不是「排序无关的集合哈希」

审查建议给了两条路（`COLLATE "C"` / 排序无关多重集哈希）。选前者：

- verify 除了「哈希相等」还要给出**逐行差异**（主键 + 列名，不回显值），zip 对齐必须真的逐行对齐；
  集合哈希只能回答「整体不等」，还得再扫一遍才能定位，报告质量反而降级；
- 内存：`audit_events` / `metric_samples` 在生产上可达百万行，排序无关哈希需要把所有行
  digest 收进内存再排序；显式 collation 仍是服务端游标流式读。
- 口径：SQLite `BINARY` = memcmp；PG `COLLATE "C"` = 编码内逐字节比较（UTF-8 下等价）。
  非文本列（`bigint`/`uuid`/时间）两库原生序一致，**不加** collation（PG 对不可排序类型加
  `COLLATE` 直接报错，加之前按 `information_schema.columns.udt_name` 判定）。

### 1.2 `--rollback` 为什么改成「不读源库」而不是「参数化放行 WAL」

审查的建议是「给 `assert_wal_checkpointed` 加 `mode != "rollback"` 例外，`SqliteSource`
构造处的闸门也同步放行」。实现时进一步收敛为**回滚完全不构造 `SqliteSource`**：

- 回滚不搬任何源数据，计划内/计划外的分类改用**代码计划 schema**（`PlannedSchema`），
  不再依赖源库结构；这样即使源库损坏/不可读，回滚仍然可用（逃生通道的应有语义）；
- 少一个放行开关：WAL 闸门对「所有会读到数据的路径」保持 fail-closed，不需要记
  「rollback 例外」这条例外规则；`--source` 只做存在性检查并登记 WAL 状态供运维判断。
- 副作用（正面）：`--rollback` 不再受 JSON 严格/形状闸门、源库 head 不匹配、schema gap
  等与「清空」无关的判定影响。

### 1.3 `--resume` 加 sha256 的代价

已完成表在 `--resume` 时要**完整扫一遍源库**算指纹（与 copy 阶段同口径 `RowHasher`）。
这是审查建议的显式代价：正确性优先于「跳过即零成本」。指纹不一致时该表按普通表重迁
（`DELETE` + 重灌，单表事务）；若该表是 append-only 表，则按 §4 的文案引导 `--rollback --yes`。

---

## 2. 用例（每条 MINOR 至少一条）

`tests/test_migrate_sqlite_to_pg.py`（24 例，16 旧 + 8 新）：

| 用例 | 覆盖 |
|---|---|
| `test_verify_is_green_with_collation_sensitive_pks` | 1（MINOR-1 / W4-6 MINOR-3）：数据 7/7 绿 + 两侧逐字节序断言 |
| `test_preflight_integrity_is_immutable` | 2（MINOR-2）：不建 `-wal/-shm`；0500 目录可体检；**证伪**旧 `mode=ro` 在同一目录下必然失败 |
| `test_rollback_requires_yes_and_migration_metadata` | 3（MINOR-3）：无 `--yes` → exit 2 且一行未动；无元数据 → exit 1 且数据在；`--force-rollback` → 清空并登记 |
| `test_rollback_clears_unplanned_fa_leftovers` | 6（MINOR-6）：计划外 `fa_` 表被清 + 登记；非 `fa_` 残留 → `ok=false` |
| `test_resume_recopies_table_whose_source_content_changed` | 5（MINOR-5）：源改 1 行 → 该表重迁、其余 35 跳过、7/7、目标值已更新 |
| `test_resume_on_append_only_table_points_to_rollback` | 4（MINOR-4）：可操作文案（含 `--rollback --yes`）、零数据丢失、恢复路径 7/7 |
| `test_rollback_works_while_source_wal_is_live` | 7（W4-6 MINOR-1）：live-WAL 回滚 exit 0 且清空；同一源库迁移仍 fail-closed |
| `test_wal_gate_fails_closed_when_sidecar_state_is_unknown` | 8（W4-6 MINOR-2）：同名目录/悬空 symlink → `MigrationError`；不存在 → 0 字节不误报 |

前红后绿：同一份测试文件在 `564a14b`（baseline worktree）上 **8 failed**，在本卡分支 **8 passed**；
其中两项在 baseline 上因 `--yes` 未实现而 `SystemExit(2)`，行为层面的旧态另用一次性探针取证
（`docs/evidence/v11_w4_1h/probe_old_rollback.py`：`ok=True` + `extra_rows=1`；live-WAL rollback `exit 1`）。

---

## 3. 门禁与数字

| 项 | 结果 |
|---|---|
| `tests/test_migrate_sqlite_to_pg.py` | **24 passed**（31.28s） |
| 8 条新用例 @ `564a14b` | **8 failed / 16 deselected**（前红；同文件在本卡分支 8 passed） |
| PG 全量矩阵（带 pg_dump/restore shim） | **1419 passed / 1 skipped / 0 failed / 0 errors**（1420 collected，850.02s，`MATRIX_EXIT=0`；JUnit `tests=1420 failures=0 errors=0 skipped=1`）；唯一 skip 是既有平台边界 `test_fs_guard.py::test_f_type_read_is_unsigned` |
| SQLite 耦合审计 `--max-product-blocking 10` | **exit 0**，`product_blocking=10 <= 10`（与前序一致，没有新增耦合面） |
| 凭据扫描 | `secret/pg.env` 三个真实口令值 ×（本卡改动文件 + 证据目录 + scratch 产物）→ **0 命中**（1087 文件 / 19,662,404 B）；pytest 失败头里的 DSN 片段已 `***REDACTED***` 脱敏 |

---

## 4. 纪律

- 只 `git add` 本卡路径（工具 ×2、测试、`docs/fix_log_…`、`docs/evidence/v11_w4_1h/`）；
- 未 push、未改 `main`（`main` 仍 `564a14b`）；
- 覆写前先 `read_file`；PG 口令只经环境变量/DSN 进子进程，日志/报告零回显；
- 一次性产物（baseline worktree、探针）全部在 scratch，跑完移除，仓库工作区无残留。
