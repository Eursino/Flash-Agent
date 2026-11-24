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
| `model` | 模型名精确匹配（大小写不敏感），多值 OR；口径 = **已上报 applied 配置优先，其次期望版本 body**，筛选与列表回显同源（一台机器只属于一个模型）；数据来源见 §5 |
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
| `PUT /api/v1/runtimes/{id}/tags` | 整体覆盖标签集合（集合语义，重试幂等；空数组=清空）；规范化：去首尾/压缩空白、**字符集白名单**、大小写不敏感去重、≤32 字符、≤20 个（白名单见 §7 m4） |
| `DELETE /api/v1/runtimes/{id}/tags/{tag}` | 删除单个标签（大小写不敏感）；未使用 404 `TAG_NOT_FOUND` |
| `GET /api/v1/runtime-tags` | 标签词表 + 使用计数（只看可见 Runtime），供 UI 下拉 |
| `GET /api/v1/runtime-filter-options` | 筛选下拉数据源：`statuses/models/versions/tags/groups/nodes`（只看可见 Runtime） |

`RuntimeOut` 新增两个字段：`tags: string[]`、`model: string | null`（列表与详情同口径）。写入需要 `runtimes:write` 且按 Runtime scope 校验，读需要 `runtimes:read`；标签变更写审计 `runtime.tags.update` / `runtime.tags.delete` —— before/after 按 SEC-005 **只落 sha256**，可读事实（`added`/`removed`/`tags_after`）落 `detail_json`（见 §7 m1）。

`GET /runtime-filter-options` 的 `nodes` 选项受 `nodes:read` 约束（见 §7 m5）：只有 `runtimes:read` 的主体（如 TESTER）拿到 `nodes: []`。

### 2.3 数据库

迁移 `0008_runtime_tags`：新增 `fa_runtime_tags`（`(runtime_id, tag)` 唯一、`length(tag) BETWEEN 1 AND 32`、**物理删除** Runtime 时 `ON DELETE CASCADE`、`idx_runtime_tags_tag`），`user_version → 8`。
迁移 `0009_runtime_tag_lower_index`（R1 新增）：为大小写不敏感筛选新增表达式索引 `idx_runtime_tags_tag_lower(lower(tag), runtime_id)`，`user_version → 9`。两条迁移都只新增表/索引，不改既有 DDL 与既有行。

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

1. **`model` 的数据来源**：列表/筛选取「Runtime 上报的 applied 配置优先，其次期望版本 body 的 `provider.model`」；不逐台重算三级继承合并（那会回到 N+1，50 台列表无法承受）。从未上报过 applied 配置、也没有期望版本的预登记 Runtime 的 `model` 为 `null`，`?model=` 不会命中——这是「设备还没告诉我们跑什么模型」的事实，不是筛选失效。**`model` 是单值维度**：筛选与回显共用同一条优先级（R1 MAJOR-1 修复后 SQL 侧用 `coalesce(nullif(trim(applied),''), nullif(trim(desired),''))`），所以漂移态机器（applied=m-large / desired=m-small）只属于 `m-large` 一个值。若产品将来需要「按目标模型预筛」，必须另开参数名（如 `desired_model=`）并在契约里明示，不与单值 `model` 混用。
2. `DELETE /runtimes/{id}` 仍是**注销**（`status=revoked` 保留可审计），不是物理删行；标签随之保留、仍计数进词表/筛选，只有**物理删除**行时才由外键级联清理（此前「注销即级联清理」的措辞有误，R1 MINOR m2 已更正，见 `models.py`/`0008` 注释）。
3. `GET /runtime-tags` / `GET /runtime-filter-options` 的聚合在内存里分页（标签词表/下拉选项天然远小于 Runtime 数量）；数据量继续增长时可改为 SQL 分页，不影响既有契约。
4. 前端配套（筛选栏/标签 UI）由后续前端卡实现；本卡只交付后端 + 契约（`docs/contracts/openapi.json` 仓库副本已同步导出；项目级副本的 CM-003/006 缺口见 §7「未修项」）。
5. **索引与筛选形态（R1 MINOR m6）**：`status` 筛选直接比较列值（走既有 `idx_runtime_status`）；`tag` 筛选是大小写不敏感语义，走 `0009` 的表达式索引 `idx_runtime_tags_tag_lower`。执行计划证据见 §7 m6。

## 6. 回归

- 新增 4 个效果用例全部通过；另新增 `tests/test_cm003_r1_fixes.py`（13 例，见 §7）。
- `tests/test_db_schema.py`、`tests/test_console_api.py` 的 `user_version`（8→9）已随 `0009` 更新，`table_count`（30）与 `tests/test_backup.py` 的 `expected_tables` 不变（0009 只加索引）。
- 契约同步用例见 §7「未修项」：路由面未变（本卡未增删路由/参数），契约文件缺陷由其他卡遗留。
- **全量 pytest（隔离 worktree `3cc48bc` + 本卡补丁，`PYTHONPATH` 指向 worktree）**：`2 failed, 967 passed, 1 skipped`（542s，`/opt/data/profiles/backend_dev/cache/scratch/t_e26de060/full_pytest.log` + `full.xml`）。2 个失败全部是 `tests/test_openapi_contract_sync.py`，与代码无关，见 §7「未修项」。

## 7. R1 审查修复（本卡 t_e26de060）

审查报告：`docs/code_review_report_cm003_r1.md`（approved=false：1 MAJOR + 9 MINOR + 8 INFO，security_issues=2）。本卡只修必修项与**涉安全/影响面**的 MINOR，逐项给出效果断言。

### MAJOR-1 `model` 维度筛选/展示口径漂移 —— 已修

- 代码：新增 `_model_expression()`（`console/api/routes/fleet.py`），筛选侧改为
  `coalesce(nullif(trim(applied_model),''), nullif(trim(desired_model),''))`，与展示侧
  `_json_model(applied) or _json_model(desired)` 共用同一条优先级（applied 优先，其次 desired）；
  `runtime-filter-options.models` 同步改为「每台机器一个解析值」，不再把 applied/desired 两个值都塞进下拉。
- 效果（`tests/test_cm003_r1_fixes.py::test_model_filter_and_display_share_one_scope`，真造 applied≠desired 漂移机器）：
  - `?keyword=r1-drift&model=r1-applied-model` → `total=1`，该行 `model == r1-applied-model`；
  - `?keyword=r1-drift&model=r1-desired-model` → `total=0`（**修复前会命中同一台机器**）；
  - 未上报 applied 的机器仍按期望版本兜底命中（`total=1` 且回显一致）；
  - applied 带空白（`"  r1-applied-model-2  "`）→ 展示 strip 后仍是 `r1-applied-model-2`，筛选同一值命中（trim 口径一致）；
  - 不变量：下拉里每个 `models` 值都能筛到「回显该值」的机器；每台机器的回显值都能筛到自己（一台机器只属于一个 model）。

### MINOR（安全优先）

- **m4 标签字符集白名单（存储型 XSS / 不可寻址标签）**：`_normalize_tags` 增加 `_TAG_PATTERN = ^[\w .:+\-]+$`（`\w` 含 CJK），禁 `/ , " ' < > \` 与控制字符；写入口径与寻址口径一致（`/` 是路径分隔符、`,` 是多值分隔符）。
  效果：`["a/b"]`/`["x,y"]`/`["<script>…"]`/`["a'b"]`/`['a"b']`/`["a\\b"]`/`["a<b>"]` 全部 400 `INVALID_TAG` 且**不入库**（7 个参数化用例）；
  `?tag=<script>` 同一口径 400（`,` 例外：被当多值分隔符拆开后命中 0 行）；合法标签 `Blue`/`ops team`/`标签-1`/`a.b:c+1`/`v1.2.3` 仍可写、可筛、可单删；换行/制表符压成空格后入库（控制字符不入库）。
- **m5 `/runtime-filter-options` 绕过 `nodes:read`**：`nodes` 选项改为需要 `Permission.NODES_READ`，并按 `visible_node_ids` 再收窄；无权限回 `[]`（`node_id` 本已在 `RuntimeOut` 暴露，仍可按 id 筛选）。
  效果：TESTER（只有 `runtimes:read`）`GET /nodes → 403`、`/runtime-filter-options.nodes == []`，同一主体的 `/runtimes` 仍正常；admin 仍能看到 Node 名称。
  `groups` 复核结论：`GET /runtime-groups` 的读权限就是 `runtimes:read`，无新增越权面，不做裁剪。

### MINOR（影响面）

- **m1 标签审计无可读明细**：`runtime.tags.update` / `runtime.tags.delete` 增传 `detail={"added","removed","tags_after"}`，before/after 仍按 SEC-005 只落 sha256。
  效果：连续三次 PUT 的 `detail_json` 精确等于 `{added:["audit-a"],removed:[]}` / `{added:["audit-b"],removed:[]}` / `{added:[],removed:["audit-a"]}`，三条 `before_sha256` 互不相同且与 `after_sha256` 无交集。
- **m3 大小写重复行导致 `PUT []` 清不干净**：`_replace_runtime_tags` 改为按 `lower(tag)` 分组、整组删除；替换时保留首行并回写请求写法（先 flush 腾出唯一键）；单标签删除也整组删。
  效果：直插 `prod`+`Prod` 后 `PUT []` → 响应 `[]` 且库内 0 行；`PUT ["prod"]` → `["prod"]` 且库内 1 行；`DELETE /tags/PROD` → 库内 0 行。
- **m6 「按标签筛选走索引」不成立**：`status` 筛选去掉多余的 `lower()`（`statuses` 已小写 + 白名单校验）；`tag` 筛选保留 `lower(tag)` 语义，新增迁移 `0009` 的表达式索引。
  执行计划（200 台 × 5 标签、ANALYZE 后的真实 EXPLAIN QUERY PLAN）：

  | 查询 | 修复前形态 | 现状 |
  |---|---|---|
  | tag AND 筛选 | `SCAN fa_runtime_tags USING COVERING INDEX sqlite_autoindex_fa_runtime_tags_2` + `USE TEMP B-TREE FOR count(DISTINCT)` | `SEARCH fa_runtime_tags USING COVERING INDEX idx_runtime_tags_tag_lower (<expr>=?)` |
  | `?status=online` | `SCAN fa_runtimes` | `SEARCH fa_runtimes USING INDEX idx_runtime_status (status=?)` |

  用例 `test_status_and_tag_filters_use_indexes` 从真实端点请求里捕获 SQL 再 `EXPLAIN QUERY PLAN`，断言 `idx_runtime_tags_tag_lower` 出现且 `SCAN fa_runtime_tags` 消失。
- **m9 新增迁移缺 schema 级回归**：`tests/test_db_schema.py` 增补 `(runtime_id,tag)` 唯一约束、空/33 字符 CHECK、32 字符边界、物理删除 Runtime 后标签级联清零、`idx_runtime_tags_tag`/`idx_runtime_tags_tag_lower` 存在性、`0009` 降级/再升级往返；`test_indexes_exist` 纳入两个标签索引。删掉任一约束索引，CI 会红。
- **m2 文档自相矛盾**：`console/db/models.py` 与 `0008` 迁移注释改为「物理删除才级联清理；注销（revoked）保留标签并仍计数，需显式 `?status=` 过滤」，与本文件 §5.2 一致。

### 未修项（如实记录，非本次范围）

- **m7 证据/基线声明不精确**：本卡不再引用旧 `17 failed/16 failed` 数字，改为在本卡 worktree 上重跑全量并逐条归因（见 §6 与下方「未修项」）；旧基线与 head 失败清单的集合差属历史证据问题，由后续证据卡整理。
- **m8 实现代码不在原卡提交内**：只能文档标注 —— CM-003/006 的筛选与标签路由实现位于 `8e522e0`（`feat(security,config): RT-001 …SEC-005`），本卡 R1 修复的 diff 均在 `fleet.py`/`models.py`/`0009`/测试上。
- **INFO（i1–i8）**：`?status=` 空串静默忽略、`sort=-name&sort_order=asc` 冲突、失败路径不落审计、内存分页、DB 层无 ≤20 标签约束、`version` 短码不可发现、幂等 PUT 仍写审计行 —— 均为已知行为/产品语义选择，审查方已标注为 INFO，本卡不改（改 `?status=` 空值与审计跳过会变更既有契约/审计口径，需产品确认）。
- **契约同步（`tests/test_openapi_contract_sync.py`，2 例，与本卡无关，已在干净 HEAD 复现）**：
  1. 仓库副本缺 `/api/v1/runtimes/self/provider-secrets:resolve` —— 该路由由 DEF-PV001-01 卡（`a951a0e`）新增但未重新导出契约；
  2. 项目级副本 `/opt/data/projects/flash-agent/docs/contracts/openapi.json` 缺 CM-003/006 四路径（94 vs 98 paths）—— 原 CM-003 卡只同步了仓库副本。
  本卡未改任何路由/参数/响应模型，故不重新导出（共享工作区里 `docs/contracts/openapi.json` 正被并行卡改写，重导出会互相覆盖）；复现方式：把本卡补丁 `git stash` 后在同 worktree 跑该用例，仍 2 failed。
