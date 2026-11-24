# 修复日志：CM-003 Runtime 列表筛选/排序/检索 + CM-006 标签

- 日期：2026-11-24
- 卡片：t_03964826（审计 E12 / G-06，P0；CM-006 标签子项 P1）
- 工作目录：`backend/flash-agent-backend`
- 结论：**功能缺失已修复**；`GET /api/v1/runtimes` 的筛选/排序/关键词/标签全部在 SQL 层生效，`total` 为筛选后总数；标签 CRUD + 按标签筛选落地。真机 50 台效果证据与 P95 见 `docs/evidence/cm003_cm006/`。

## 1. 审计缺口与修复对照

审计（`docs/requirements_coverage_audit.md` E12）的证伪方式与修复后行为：

| 审计事实（修复前） | 修复后 |
|---|---|
| `GET /runtimes` 只认 `page/page_size`，`status/node_id/model/version/group_id/keyword/q/name/tag/sort` 全部被忽略（12 组对照 total 恒为 52） | 上述参数全部生效；非法值显式 400，不静默忽略 |
| 第 1 页搜第 3 页的 Runtime → 「暂无数据」，翻到第 3 页才命中（过滤仅当前页） | `keyword=qa-cm003-45` 在 `page=1/page_size=20` 即命中（`total=1`，`items=[qa-cm003-45]`） |
| 无 tags 字段、无法按标签筛选 | `RuntimeOut.tags` + 标签 CRUD + `?tag=` 筛选（多标签 AND） |
| 排序为当前页本地排序 | `sort_by/sort_order` 服务端全表排序，`id` 兜底保证翻页稳定 |
| 列表延迟 25~27ms（性能非瓶颈） | 50 台真实 HTTP 下 4 类查询 × 10 轮：P50 54ms / P95 110ms / max 174ms（含 uvicorn + NFS 上的临时 SQLite；pytest 进程内 P95 < 250ms 断言通过） |

## 2. API 契约（已导出 OpenAPI）

### 2.1 `GET /api/v1/runtimes`

新增 query 参数（均不影响既有调用方，缺省行为与旧版一致：`created_at asc` 分页）：

| 参数 | 语义 |
|---|---|
| `status` | 状态筛选，可重复 `?status=a&status=b` 或逗号分隔；OR；大小写不敏感；非法值 400 `INVALID_FILTER_VALUE` |
| `group_id` | 分组 ID，多值 OR；不存在的分组返回 0 行 |
| `node_id` | Node ID，多值 OR |
| `model` | 模型名精确匹配（大小写不敏感），多值 OR；数据来源见 §5 |
| `version` | Runtime 版本子串 **或** 期望/实际版本 ID 前缀（UI 展示短码） |
| `keyword` | 名称/ID 子串检索（大小写不敏感）；`q`、`name` 为别名 |
| `tag` | 标签，多值 **AND**（「同时带 prod 和 canary」）；大小写不敏感 |
| `sort_by` | `created_at`(默认)/`updated_at`/`name`/`status`/`last_seen_at`/`runtime_version`/`id`/`node_id`；非法值 400 `INVALID_SORT_FIELD` |
| `sort_order` | `asc`(默认)/`desc`；非法值 400 `INVALID_SORT_ORDER` |
| `sort` | `sort_by` 别名，支持 `-field` 简写降序 |

语义要点：

- **维度之间 AND，同维度多值 OR**（标签例外：AND）。
- `total` 是**筛选后**总数，前端据此翻页；跨页检索因此成立。
- LIKE 通配符（`%`/`_`）被转义：`?keyword=%` 返回 0 行，不会变成全表命中。
- 排序字段走白名单列映射（不拼接用户输入），并以 `id` 作为并列时的第二排序键，翻页不会漏条/重复。
- 每页固定 6 次查询（原 5 次 + 1 次批量取标签），与页大小无关；`model` 筛选只在请求该维度时才 join 一次 `fa_config_versions`（多对一，不放大行数）。

### 2.2 CM-006 标签

| 方法与路径 | 说明 |
|---|---|
| `GET /api/v1/runtimes/{id}/tags` | 读取标签（`{runtime_id, tags}`） |
| `PUT /api/v1/runtimes/{id}/tags` | 整体覆盖标签集合（集合语义，重试幂等；空数组=清空）；规范化：去首尾/压缩空白、大小写不敏感去重、≤32 字符、≤20 个 |
| `DELETE /api/v1/runtimes/{id}/tags/{tag}` | 删除单个标签（大小写不敏感）；未使用 404 `TAG_NOT_FOUND` |
| `GET /api/v1/runtime-tags` | 标签词表 + 使用计数（只看可见 Runtime），供 UI 下拉 |
| `GET /api/v1/runtime-filter-options` | 筛选下拉数据源：`statuses/models/versions/tags/groups/nodes`（只看可见 Runtime） |

`RuntimeOut` 新增两个字段：`tags: string[]`、`model: string | null`（列表与详情同口径）。写入需要 `runtimes:write` 且按 Runtime scope 校验，读需要 `runtimes:read`；标签变更写审计 `runtime.tags.update` / `runtime.tags.delete`（before/after 含 added/removed）。

### 2.3 数据库

迁移 `0008_runtime_tags`：新增 `fa_runtime_tags`（`(runtime_id, tag)` 唯一、`length(tag) BETWEEN 1 AND 32`、Runtime 注销删除时 `ON DELETE CASCADE`、`idx_runtime_tags_tag` 支撑按标签筛选），`user_version → 8`。只新增表/索引，不改既有 DDL 与既有行。

## 3. 效果级测试（强制断言真实行为）

`tests/test_cm003_cm006_runtime_filters.py`（4 用例，全部通过）：

1. `test_cm003_list_filters_50_runtimes`：真实 `POST /runtimes` 造 50 台（2 Node、2 分组、3 种模型、3 个版本、5 种状态、3 个标签），逐维度断言 **命中集合精确相等**：
   - `status` 每状态 10 台；多值 OR 20 台；大小写不敏感；
   - `node_id` 25/50；`group_id` 17/17/合并 34；不存在分组 0；
   - `model` 17/16/15 + desired 版本 body 兜底 2 台（`desired-only-model`）；不存在模型 0；
   - `version=0.2.0` 17 台；版本 ID 前缀命中 2 台；
   - `keyword` 命中第 3 页的 `qa-cm003-45` 在 `page=1` 返回 1 条；`q`/`name` 别名；按 ID 检索；`%`/`_` 通配符转义后 0 命中；
   - `tag` prod 25 / canary 5 / qa 10；`prod+canary` AND 5；组合 `status=online&tag=prod` 5；
   - 非法 status/sort_by/sort_order/超长 tag 全部 400。
2. `test_cm003_sort_is_global_and_pagination_is_stable`：全表升/降序（含 `sort=-name`），7 条/页 × 8 页拼接 50 条无重复无遗漏。
3. `test_cm006_tags_crud_effect`：覆盖写规范化、幂等重放、整体替换删除旧标签、单标签删除/重复删除 404、词表计数、空/超长/超量/未知 Runtime 校验、viewer 只读 + 写 403、审计留痕、物理删行后标签级联清空。
4. `test_cm003_filter_options_and_latency_p95`：筛选选项内容断言 + 40 次真实查询 P95 < 250ms。

> 状态断言与并发干扰：控制面 tick 会把无控制连接的 Runtime 置 `offline`（生产正确行为）。本测试模块用模块级 `settings` fixture 关闭控制面，状态由测试显式构造，避免异步改写导致 flaky。

## 4. 真机证据

`scripts/evidence/cm003_cm006_filters.py` → `docs/evidence/cm003_cm006/evidence.json`（`run.log` 为控制台日志）：

- 真实 uvicorn（独立端口 + 独立 Alembic 迁移库）+ 真实 HTTP，造 50 台；
- 12 组筛选探针 total 全部精确命中（含 `keyword` 第 1 页命中、`status` 多值、`tag` AND、组合筛选）；
- 排序：升序有序、降序恰为逆序；
- 延迟：40 样本 P50 54.16ms / P95 110.49ms / max 173.89ms；
- 标签 CRUD：规范化 `["Blue","prod"]`、读回一致、删 `BLUE` 后 `["prod"]`、超长 400；词表计数正确；
- 清理：50 台 DELETE 注销 → 物理清行 → `total` 回到基线 0、`leftover_tags=0`，`restored=true`。

## 5. 已知边界（如实记录）

1. **`model` 的数据来源**：列表/筛选取「Runtime 上报的 applied 配置优先，其次期望版本 body 的 `provider.model`」；不逐台重算三级继承合并（那会回到 N+1，50 台列表无法承受）。从未上报过 applied 配置、也没有期望版本的预登记 Runtime 的 `model` 为 `null`，`?model=` 不会命中——这是「设备还没告诉我们跑什么模型」的事实，不是筛选失效。
2. `DELETE /runtimes/{id}` 仍是**注销**（`status=revoked` 保留可审计），不是物理删行；标签随之保留到行真正删除。测试/证据脚本在注销后物理清行，用于验证外键级联。
3. `GET /runtime-tags` / `GET /runtime-filter-options` 的聚合在内存里分页（标签词表/下拉选项天然远小于 Runtime 数量）；数据量继续增长时可改为 SQL 分页，不影响既有契约。
4. 前端配套（筛选栏/标签 UI）由后续前端卡实现；本卡只交付后端 + 契约（`docs/contracts/openapi.json` 两处副本已同步导出）。

## 6. 回归

- 新增 4 个效果用例全部通过；`tests/test_db_schema.py`、`tests/test_console_api.py` 的 `user_version/table_count`、`tests/test_backup.py` 的 `expected_tables` 已随 0008 更新（29→30）。
- 契约同步用例 `tests/test_openapi_contract_sync.py` 通过（仓库副本 + 项目级副本均由 `scripts/export_openapi.py` 重新导出，98 paths）。
- **全量 pytest（隔离 worktree，本卡提交为基线）**：`872 passed, 17 failed, 2 skipped`（`docs/evidence/cm003_cm006/full_pytest.log` / `.xml`）。
- 剩余 17 个失败与 CM-003/CM-006 **无关**，全部在干净 HEAD（71be5ad，不含本卡改动）上**同样失败**（基线复核日志见 §4 与 `wt-baseline` 运行记录）：
  - `test_rt001_startup_schema.py`（5）：8e522e0 引入的启动期 Schema 校验与用例期望不一致（日志断言/503 语义）；
  - `test_fr012_no_duplicate_write.py`（4）、`test_fr013_dry_run_compare.py`（4）：Runtime 子进程因同一启动校验（`runner.mode=flash` 被拒）启动即退出；
  - `test_bug_r3_001_provider_failure.py`（2）、`test_m08_m11_contract.py`（1）、`test_wecom_runtime_wiring.py`（1）：同上/并行卡改动遗留。
- 本卡范围内相关用例（fleet/groups/config/db schema/openapi 契约 + 新增 4 条）全部通过。
