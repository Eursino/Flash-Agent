# 工程日志：v1.3 BE-RETIRE-DELETE 审查 4 MINOR 修复

- **卡片**：`t_87e06ba9`（[v1.3][BE-RETIRE-DELETE-FIX] 修复审查 4 MINOR）
- **上游审查**：`t_b954a8c0` approved=true（0 BLOCKER / 0 MAJOR / 4 MINOR），报告
  `docs/code_review_report_v13_retire_delete_be_r1.md`（§6 MINOR-1…MINOR-4）
- **分支**：`v1.3/retire-delete-fix`（独立 worktree `.worktrees/t_87e06ba9`，**不动 main**）
- **基线**：`e4f664a`（`v1.3/retire-delete` HEAD）；基线复跑 worktree
  `scratch/v13fix_base`（detached @ `e4f664a`，用后已清理）
- **提交**：`91d8adc`（代码 + 用例 + 契约重导出）/ 本证据包提交
- **数据库**：测试服务器真实 PostgreSQL 16.16（`FA_TEST_PG_URL` 来自 `secret/pg.env`，
  只进子进程 env；每用例独立 `t_<hex>` schema）
- **解释器**：主仓 `.venv`（Python 3.13.5），`PYTHONPATH=<worktree>`

---

## 1. 四条 MINOR 的根因与修法

### MINOR-3（安全）：退役守卫 check-then-act → 版本行写锁 + 锁下重读（原子化）

**根因**：`retire_version` 先 `version_retire_blockers()`（普通 SELECT，不加锁）再写
`status`，中间是 TOCTOU 窗口；并发 `set_desired`（发布/分组发布/灰度推进的**唯一**写
入口）在这段窗口里提交，两端都成功 ⇒ 终态「`status='retired'` **且**
`runtime.desired_version_id == 该版本`」。

**修法（两侧配对，锁的是同一条版本行）**：

| 侧 | 改动 | 机制 |
|---|---|---|
| 退役 | `_lock_config_version(db, id, status="published")` | 条件 UPDATE 触锁（`FOR NO KEY UPDATE`，与子表外键的 `FOR KEY SHARE` **兼容**，沿用 BE7 结构消环原语）→ `rowcount=0` ⇒ 409 `VERSION_STATE_INVALID`（与基线口径一致）；持锁后**重读**引用/活跃灰度再写状态 |
| 下发 | `_gate_desired_version(db, version_id)`（`set_desired` 内，替换裸读 `version.status`） | 同形条件 UPDATE（`WHERE id=? AND status='published'`）→ `rowcount=0` ⇒ 409 `VERSION_NOT_PUBLISHED`（零写入）；同事务多次下发只取一次锁（`Session.info` 记忆） |

**为什么两侧都要**：只有退役侧加锁不够 —— `set_desired` **不写版本行**，它的 FK 检查取的是
`FOR KEY SHARE`（与 `FOR NO KEY UPDATE` 兼容），单边加锁仍留窗口。两侧都在同一条版本行上
取排他锁后：(a) 退役先提交 ⇒ 下发 `rowcount=0` 被拒；(b) 下发先提交/持锁 ⇒ 退役等待后
**锁下重读**看得见这次下发并 409。

**锁序（不新增环）**：退役「先 V 后无锁只读 R」，全仓既有的唯一方向仍是「R 先于 V」
（`revocation_guard` 不变量），且 `console/` 仍无一处 `SELECT ... FOR UPDATE`
（`test_no_select_for_update_in_console` 绿）。

### MINOR-4（文案）：B3 跨组直发被误标「待灰度下发」

**根因**：`publish_delivery` 按**版本**全局查活跃灰度，A 组对 v2 有活跃灰度时，对 **B 组**
直发 v2 也被算成「已确认 0 / 待灰度 1」——但 B 组不是灰度成员、不受 `dispatch_confinement`
门控，desired 本事务已置好。

**修法**：改成**按目标 Runtime 逐台**判定，口径与 `canary_service.dispatch_confinement`
（控制面下发唯一收敛表）同源：成员 ∈ 已确认批次 → 已下发；成员 ∉ 已确认 → 待灰度；
非成员 → 直发。混合场景文案单独成形（`影响 N（直发 X / 灰度已确认 Y）；其余 Z 个待灰度批次下发`），
纯灰度/纯直发仍保持原句（既有用例零改动）。

### MINOR-1（契约/文案漂移）：`DELETE /config-versions/{id}` 仍称「被任何灰度流水引用」受保护

**修法**：`config_m2.py::delete_config_version` docstring 改为**方案甲**口径（历史终态灰度
保留审计但**不锁死版本实体**，删除时 `config_version_id` 由外键 `ON DELETE SET NULL` 置空、
`config_version_no` 快照留痕），并点明「先退役 → 再删除 → 删尽后模板可删」；重导出两份契约。

### MINOR-2（文案）：`TEMPLATE_IN_USE` 未指向「退役 → 删除」路径

**修法**：`config_service.delete_template` 的 409 `message` 由「版本是配置审计链，不允许
删除…改用其他模板」改为「先退役可退役的版本（`POST /config-versions/{id}/retire`）→ 删除
这些版本（`DELETE /config-versions/{id}`）→ 版本删尽后即可删除本模板」，并在
`details.guidance` 里给同一条路径（`details.versions` 版本清单保留）；模板删除路由
docstring（⇒ OpenAPI description）同步。

## 2. 改动面（`91d8adc`）

| 文件 | 变更 |
|---|---|
| `console/services/config_service.py` | `_reload_version` / `_lock_config_version` / `_gate_desired_version`（新增）+ `retire_version` 原子化 + `set_desired` 版本闸 + `publish_delivery` 逐台判定 + `delete_template` 文案 |
| `console/api/routes/config_m2.py` | DELETE 版本 docstring → 方案甲（MINOR-1） |
| `console/api/routes/configs.py` | DELETE 模板 docstring → 指向退役→删除（MINOR-2） |
| `tests/test_v13_retire_guard_atomic.py` | **新增**：M3 两条并发证伪 + 锁序回归 + 守卫不回归（4 例） |
| `tests/test_v13_retire_delete.py` | 新增 M4 跨组直发、M2 文案、M1 契约三例（共 22 例） |
| `docs/contracts/openapi.json` | 重导出（仓库副本；项目级副本同 md5） |

产品代码未改任何状态机/审计口径：退役仍写 `config.version.retire`（`after=NO_POST_VALUE`）、
删除仍走 `config.version.delete`，`VERSION_LIFECYCLE_TRANSITIONS` / `version_delete_blockers`
的 blocker 集合一字未动。

## 3. 证伪（同一份用例在基线红 → 修复绿）

| 用例 | 基线 `e4f664a` | 修复 `91d8adc` |
|---|---|---|
| `test_v13_retire_guard_atomic::test_concurrent_desired_after_guard_read_cannot_reference_retired` | **FAILED**：两端都提交，终态 `retired` + `desired==version` | PASS：退役 200、下发 409「只能下发已发布版本」 |
| `…::test_concurrent_desired_before_commit_blocks_retire` | **FAILED**：同上（同样「已退役 + 被引用」） | PASS：退役 409「仍被 Runtime 的 desired/applied/last_good 引用」 |
| `test_v13_retire_delete::test_cross_group_direct_publish_is_not_mislabelled_as_canary` | **FAILED**：`mode=canary / confirmed=0 / pending=1` | PASS：`mode=direct / 1 / 0`「影响 1 个 Runtime」 |
| `…::test_template_in_use_points_to_retire_then_delete_path` | **FAILED**：旧文案「版本是配置审计链，不允许删除…」，无 guidance | PASS：新文案 + `guidance` 指向 retire/delete |
| `…::test_delete_version_contract_describes_plan_a_history_canary` | **FAILED**：契约仍写「被任何灰度流水引用」 | PASS：live + 两份副本均为方案甲口径 |

基线复跑日志：`baseline_m3_atomic.log`（2 failed / 2 passed）、`baseline_m124.log`
（3 failed / 19 deselected）；修复后：`fix_m3_atomic.log`（4 passed）、`fix_m124.log`（22 passed）。

## 4. 门禁

| 项 | 结果 | 证据 |
|---|---|---|
| 定向回归（12 个受影响文件） | **131 passed / 0 failed**（171.60s） | `directed_regression.log` / `.xml` |
| 全量 PG 矩阵 | **2510 collected / 2502 passed / 8 skipped / 0 failed**（1313.94s / 21:53，rc=0；junit `errors=0 failures=0`） | `postgres_matrix.log` / `.xml` |
| 契约两副本 md5 | `9ac54d25cb1dde8aaa26be6beb2fe98d`（仓库副本 == 项目级副本） | `contract_md5.log` |
| 凭据扫描 | `secret_needles=6 scanned_files=20 real_value_hits=0` / `verdict=CLEAN` | `credential_scan.log` |

## 5. 全量 PG 矩阵

```
collected 2510 items
2502 passed, 8 skipped, 1 warning in 1313.94s (0:21:53), rc=0
junit: tests="2510" errors="0" failures="0" skipped="8"
```

口径：`scripts/test_matrix.sh postgres` ⇒ `pytest -o addopts="" -m "not sqlite_only" tests/`，
真实 PG 16.16，每用例独立 `t_<hex>` schema。用例总数 2510 = 上一轮 2503 + 本卡新增 7
（`test_v13_retire_guard_atomic.py` 4 例 + v13 用例集新增 M4/M2/M1 3 例）；8 skipped 与
上一轮基线同源（7 个 `requires_pg_client_tools` 未装 `pg_dump/pg_restore` + 1 个平台符号位
边界 `test_fs_guard.py::test_f_type_read_is_unsigned`）。

## 6. 边界与遗留

- 只改了 4 处语义（退役取锁顺序 / 下发版本闸 / B3 口径判定 / 两处文案）；状态机、blocker
  集合、审计动作与 `after=NO_POST_VALUE` 口径零改动。
- M3 的同族窗口（`create_canary` 与发布并发时的「无活跃灰度」判定）未在本卡展开：它不破坏
  「退役版本不被 desired 引用」这条不变式，`guard_publish_targets` 已挡「向灰度成员发布另一
  版本」；如需同口径收口建议单开卡。
- 契约的项目级副本（`/opt/data/projects/flash-agent/docs/contracts/openapi.json`）是并行卡
  共享文件；本卡导出后与仓库副本同 md5，合入 main 后建议再导出一次（前端据此生成类型）。
- 基线复跑 worktree（`scratch/v13fix_base`，detached @ `e4f664a`）用后已 `git worktree remove`
  清理；复现两条基线红见 §4 的命令 + `baseline_*.log`。

