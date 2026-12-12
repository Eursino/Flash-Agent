# v1.1 W4-1h 证据包 · 迁移工具运维护栏加固

- **任务卡**：`t_e8a2f36f` · `[v1.1][W4-1h] 迁移工具运维护栏加固`
- **分支**：`v1.1/w4-1h`，基线 `main@564a14b`（未 push、未改 `main`）
- **上游报告**：`docs/code_review_report_v11_w4_1_r1.md` §2（MINOR-1…6）、
  `docs/code_review_report_v11_w4_6_r3.md` §6（MINOR-1…3）
- **环境**：Python 3.13.5（后端 venv）+ PostgreSQL **16.16**
  （`datcollate=en_US.utf8`；每用例独立 schema，结束 `DROP SCHEMA CASCADE`）；
  PG 凭据只经 `secret/pg.env` 注入环境变量，产物经真实口令值扫描（§5）

## 0. 结论

| 项 | 结果 |
|---|---|
| 九项 MINOR（W4-1 ×6 + W4-6 R3 ×3） | **9/9 修复**（无豁免），每项都有回归用例 |
| 新增用例前红后绿 | 同一份测试文件：`564a14b` **8 failed** → 本卡分支 **8 passed** |
| `tests/test_migrate_sqlite_to_pg.py` | **24 passed**（31.28s） |
| PG 全量矩阵（带 `pg_dump/restore` shim） | **1419 passed / 1 skipped / 0 failed / 0 errors**（1420 collected，850.02s，`MATRIX_EXIT=0`；JUnit `tests=1420 failures=0 errors=0 skipped=1`） |
| SQLite 耦合审计（`--max-product-blocking 10`） | **exit 0**：`product_blocking=10 <= 10`（与前序相同，无新增耦合面） |
| 凭据 | **0 命中**（扫描范围见 §6） |
| 产品面 | `console/`、`runtime/`、`deploy/` **零改动**（`git diff --name-only 564a14b` 只有 `scripts/`、`tests/`、`docs/`） |

唯一 skip 是既有平台边界（`tests/test_fs_guard.py::test_f_type_read_is_unsigned`：
64 位平台 `c_long/c_ulong` 读数一致，无法复现符号位问题），与 R1/R2/R3 各轮矩阵一致。

---

## 1. 九项修复与证据映射

| # | 项 | 修复后行为 | 证据 |
|---|---|---|---|
| 1 | W4-1 MINOR-1 / W4-6 R3 MINOR-3 verify 排序口径 | 两侧统一**逐字节序**：SQLite `ORDER BY "pk" COLLATE BINARY`、PG 文本列 `ORDER BY "pk" COLLATE "C"`（非文本列不加，PG 对不可排序类型加 COLLATE 会报错） | `test_verify_is_green_with_collation_sensitive_pks`：主键 `U-3/a-3/Z-3/_3` + `u-1/u-2` → 7/7 绿，且断言两侧顺序 == Python UTF-8 字节序；baseline 日志里同一场景为 `[FAIL] verify:content_fingerprint` + `[FAIL] verify:pk_set_hash`、`5/7 项通过`、`exit=1` |
| 2 | MINOR-2 preflight 体检绕开 `immutable=1` | `verify_sqlite_source` 改 `file:...?mode=ro&immutable=1` | `probe_minor2_sidecars.py` 前后对照：`minor2_before.json`（`-wal` 0 B + `-shm` 32,768 B 被创建，`read_mode=null`）→ `minor2_after.json`（**无边车**，`read_mode=mode=ro&immutable=1`）；用例 `test_preflight_integrity_is_immutable` 含 0500 目录 + 「旧 `mode=ro` 必然失败」证伪 |
| 3 | MINOR-3 `--rollback` 无护栏 | 必须 `--yes`；`_migrate_run` 非空 + `alembic_version` == 代码 head；`--force-rollback` 显式越过并登记 | 用例 `test_rollback_requires_yes_and_migration_metadata`（无 `--yes` → exit 2 且一行未动；无元数据 → exit 1 且数据在；强制 → 清空） |
| 4 | MINOR-4 追加式表整表替换 | 替换前识别 append-only（静态集合 + `pg_trigger` 动态），fail-closed 并给出 `--rollback --yes` 路径；preflight 报告列出 append-only 表 | 用例 `test_resume_on_append_only_table_points_to_rollback`（旧：`RaiseException: audit events are append-only`；新：点名表 + 可执行路径，审计 10 行零丢失，恢复后 7/7） |
| 5 | MINOR-5 `--resume` 只比行数 | 重算源侧内容指纹（与 copy 同口径）与 `_migrate_run.sha256` 比对，不一致则重迁；`resume_rejected` 记录原因 | 用例 `test_resume_recopies_table_whose_source_content_changed`（改 `fa_channels.name` → 该表重迁 + 其余 35 跳过 + 目标值已更新 + 7/7） |
| 6 | MINOR-6 rollback 计划外残留 | 清空目标库**全部** `fa_` 表；计划外表登记 `unplanned_fa_tables`；非 `fa_` 表仍有数据 → `ok=false`、exit 1 | 用例 `test_rollback_clears_unplanned_fa_leftovers`；旧态探针 `probe_old_rollback.py`：`OLD-MINOR6 exit=0 ok=True extra_rows=1` |
| 7 | W4-6 R3 MINOR-1 `--rollback` 被 WAL 闸门挡 | `--rollback` 独立路径：不构造 `SqliteSource`、不搬源数据、只登记 `-wal` 状态；迁移/体检仍 fail-closed | 用例 `test_rollback_works_while_source_wal_is_live`；旧态探针：`OLD-W46-R3-MINOR1 exit=1`（`-wal = 12392 字节` 被闸门拒绝） |
| 8 | W4-6 R3 MINOR-2 `-wal` stat 失败 fail-open | `_sidecar_bytes`：`EACCES` / 悬空符号链接 / 非普通文件 → `MigrationError`；确实不存在 → 0 字节 | 用例 `test_wal_gate_fails_closed_when_sidecar_state_is_unknown`（同名目录、悬空 symlink 两种） |
| 9 | 文档/文案口径 | 模块 docstring、`--help`、`run_rollback` docstring 写清 `--rollback`（只清数据）与「drop schema 重建」的边界；`--resume` 说明改为「行数 + 内容指纹」 | 见本卡 `docs/fix_log_backend_v11_w4_1h_20261125.md` §1 |

### 1.1 前红后绿（同文件、同环境）

```
# baseline 564a14b（隔离 worktree，测试文件为本卡版本）
8 failed, 16 deselected        # baseline_new_tests_red.log
# 本卡分支
24 passed                      # migrate_tests_fixed.log
```

其中两条在 baseline 上因 `--yes` 参数尚未存在而 `SystemExit(2)`，行为层面的旧态另用
一次性探针取证（`probe_old_rollback.py`，跑在 baseline worktree）：

```
OLD-MINOR6 exit= 0 ok= True extra_rows= 1
OLD-W46-R3-MINOR1 exit= 1 error= 源库存在未 checkpoint 的 WAL（…-wal = 12392 字节）…
```

---

## 2. 关键设计取舍（详见 fix log §1.1–§1.3）

1. **排序口径选「显式 collation」而不是「排序无关集合哈希」**：verify 需要逐行差异
   （主键 + 列名，不回显值），zip 对齐必须真的逐行对齐；集合哈希要把百万行 digest 收进内存。
2. **`--rollback` 改成完全不读源库**（而不是给 WAL 闸门加 `mode != rollback` 例外）：
   回滚不搬数据，计划内/计划外分类改用代码计划 schema（`PlannedSchema`）；源库损坏时
   回滚仍可用，且闸门不需要记例外。
3. **`--resume` 的代价**：已完成表要完整扫一遍源库算指纹。正确性优先（审查建议的显式取舍）。

---

## 3. 产物清单

| 文件 | 说明 |
|---|---|
| `migrate_tests_fixed.log` | 本卡分支 `tests/test_migrate_sqlite_to_pg.py`（24 passed） |
| `baseline_new_tests_red.log` | 同一测试文件跑在 `564a14b` 上的 8 条失败明细（前红） |
| `baseline_rollback_probe.log` | baseline 的 `--rollback` 旧行为探针输出（MINOR-6 / W4-6 MINOR-1） |
| `probe_old_rollback.py` | 上述探针源码（跑在 baseline worktree，属一次性产物） |
| `probe_minor2_sidecars.py` / `minor2_before.json` / `minor2_after.json` | MINOR-2 前后对照：`-wal/-shm` 是否被创建 |
| `pg_matrix_w4_1h.log` / `postgres_matrix.xml` | PG 全量矩阵日志与 JUnit |
| `audit_coupling_fix.log` / `audit_coupling_fix.json` | SQLite 耦合审计（`product_blocking=10 <= 10`） |
| `leak_scan_w4_1h.log` | 凭据扫描（0 命中，不含口令值） |
| `scan_credentials.py` | 扫描脚本（只输出计数/路径，不回显口令） |

---

## 4. 范围外（未改动，登记备查）

上游 R1 的 6 条 **INFO** 与 R3 的 4 条 **INFO** 不在本卡范围（卡面只要求六 MINOR + 三 MINOR）：

- INFO-1（`--verify-only` 会先 `ensure_metadata_table()` 产生写副作用）——未改；
- INFO-2（`jsonb` 规范化键序/空白，逐字保留在字面层不成立）——设计取舍，未改；
- INFO-3（表名/列名 f-string 拼接，值全部参数化）——注入面可忽略，未改；
- INFO-4（preflight JSON 统计整列进内存）——当前量级无风险，未改；
- INFO-5（测试缺口）——本卡已补 8 例，其余（损坏源库/FK 孤儿/head 不匹配）由 W4-1 已有用例覆盖；
- INFO-6（设计文档写 25 张表 / 元数据列名漂移）——文档在仓库外，未改；
- W4-6 R3 INFO-1…4（闸门非原子锁 / 审计门禁顶格 / 半成品副本 / 只看 `-wal`）——未改。

---

## 5. 纪律

- 只 `git add` 本卡路径；未 push、未改 `main`（仍 `564a14b`）；
- baseline 隔离 worktree 与全部一次性探针放在 scratch，跑完移除；
- PG 口令只经环境变量/DSN 进子进程；报告 `source_url/target_url` 走 `redact_url`；
- 本证据包与全部产物经真实口令值扫描 **0 命中**。
- **注意**：pytest 在用例失败时会把 fixture 值打进 traceback 头部（`target_url = '…'`），
  这是 pytest 自身行为、不是工具回显。`baseline_new_tests_red.log` 因此按真实口令值做了
  `***REDACTED***` 脱敏（14 处，只影响 DSN 片段，断言内容不变）；后续跑失败用例建议加
  `--tb=line` 避免把头信息写进日志。扫描脚本 `scan_credentials.py` / 脱敏脚本逻辑见同目录。
