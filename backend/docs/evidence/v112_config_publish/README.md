# v1.1.2 FIX-CONFIG-PUBLISH 证据包：D10 配置版本可删除 + D11 单成员灰度完成

- 卡片：`t_04713dc5`（backend_dev）
- 分支：`v1.1.2/config-publish`（基线 `b1a0828` = v1.1.1；**未 push、main 未动、前端零改动**）
- 提交：`03552ec` 代码 + 用例 + 契约；`de24f93` RBAC 用例补强（让基线 405 也计入证伪）
- 运行环境：本机 PostgreSQL（`FA_TEST_PG_URL` 由 `secret/pg.env` 注入子进程 env；本文件与日志**不含口令**，泄漏自检见 §6）

## 1. 文件清单

| 文件 | 内容 |
|---|---|
| `console/api/routes/config_m2.py` | `DELETE /api/v1/config-versions/{version_id}`（204）+ `config.version.delete` 审计 |
| `console/services/config_service.py` | `version_delete_blockers` / `delete_version` / `version_snapshot`（可删性唯一权威） |
| `console/services/canary_service.py` | `_expand_next_batch` 返回 `dispatched/exhausted/stopped`；`advance` 在 `exhausted` 时仍做 100% 完成判定 |
| `tests/test_v112_config_publish.py` | 14 例（D10 10 例 + D11 4 例，其中 1 例为契约用例） |
| `docs/contracts/openapi.json` + 项目级副本 | 契约重导出（109 paths，两份 md5 一致 `5baede03…`） |
| `artifacts/baseline_b1a0828_new_cases.log` | 基线 `b1a0828` 干净 worktree 跑同一份用例：**10 failed / 4 passed** |
| `artifacts/new_cases_fixed.log` | 本卡 `de24f93` 跑同一份用例：**14 passed** |
| `artifacts/mutation_no_next_batch.log` | 变异实验（把「无下一批」还原成直接 return）：**3 failed / 2 passed** |
| `artifacts/postgres_matrix.log` + `artifacts/junit/postgres_matrix.xml` | PG 全量矩阵：**1588 passed / 8 skipped / 0 failed**（1001s） |
| `artifacts/contract_sync_two_copies.log` | `test_openapi_contract_sync`：**2 passed**（仓库副本 + 项目级副本） |

## 2. D10 配置版本可删除

**端点**：`DELETE /api/v1/config-versions/{version_id}` → `204`；不存在 → `404 VERSION_NOT_FOUND`；
权限 `configs:write` + 模板所在 scope（与模板删除同一套口径，viewer → 403）。

**可删**：`draft` / `validated` / `retired`（还没进入发布/下发链）。

**保护（`409 VERSION_DELETE_PROTECTED`，`details.blockers[]` 逐条 code + 人话 + `guidance`）**：

| blocker code | 触发条件 |
|---|---|
| `VERSION_STATUS_PROTECTED` | `status=published`（含 `applying`/`applied`/`rolled_back` 等 published 派生生命周期） |
| `CANARY_ACTIVE` | 版本是活跃灰度（pending/pilot_applied/expanding）的目标 |
| `CANARY_HISTORY` | 版本被灰度流水引用（append-only 审计链 + 外键 `ON DELETE RESTRICT`，硬删会直接抛 DB 错） |
| `RUNTIME_REFERENCED` | 被 Runtime 或 `fa_config_assignments` 的 desired/applied/last_good 引用（外键 `SET NULL` 等于悄悄丢掉下发目标/回滚锚点） |

判定只有一处实现（`config_service.version_delete_blockers`），错误 `details` 与前端「不可删」提示同源。
删除写 `config.version.delete` 审计：`before` = 版本摘要（含 `status`/`apply_status`/`body_sha256`），
`after` = 显式「已不存在」（`NO_POST_VALUE`）；用例按 `content_hash` 逐字比对两列。
`fa_config_skill_snapshots` 为 `CASCADE` 子表，删除前显式清理（避免方言差异）。

## 3. D11 单成员灰度完成（核心 bug）

**根因形状**（需求所指 `_expand_next_batch` L912-920）：`queue = members - pilot`，单成员组
`queue=[] → remaining=[] → batch=[]`，此处 `if not batch: return` **没有任何可被调用方判定的信号**，
「全部成员 applied==目标 100%」的完成判定因此悬挂在调用顺序上。

**修复**：`_expand_next_batch` 显式返回三态 `dispatched / exhausted / stopped`；`advance` 在
`exhausted`（扩容队列为空 = 单成员组 pilot 即全部成员）时**照做完成判定**（`_finalize`）而不是直接
返回；`dispatched` 维持逐批扩大，`stopped` 维持失败即停。

**关键事实（必须如实记录）**：在基线 `b1a0828` 上，四条 D11 **行为**用例本来就绿 —— 基线
`advance` 尾部还有一次 `_finalize`，单成员组实际能走到 `succeeded`（`artifacts/baseline_b1a0828_new_cases.log`
里 4 passed 即这四条）。也就是说「单成员灰度永远无法完成」在 b1a0828 上**未能复现**（另附现场核对：
线上 `fa_canary_releases` 仅 3 条真实记录，全部是单成员组，停止原因是 R6 时代已修的 `PILOT_UNHEALTHY`
哈希口径，不是批次扩容）。因此本卡按需求把该判定**显式收敛到「无下一批」这条路径上**，并用两种方式证伪：

1. **契约证伪（基线红）**：`test_expand_next_batch_reports_exhausted_for_single_member` 断言
   `_expand_next_batch` 返回 `"exhausted"`；基线返回 `None` → **红**（日志里唯一一条 D11 失败）。
2. **变异证伪**：在修复后的代码上把 `exhausted` 分支还原为「直接 return」（= 修复前的形状），
   单成员完成 / 单成员重试 / 多成员收口 **3 例立即转红**（`artifacts/mutation_no_next_batch.log`）。
   即：「无下一批就返回」这条形状确实会把灰度留在 `pilot_applied`。

**回归面**：多成员仍一次只放一批、最后一台应用完才 `succeeded`；单成员试点不健康仍 `stopped`
（`PILOT_UNHEALTHY`，不假成功）；试点未应用 → `stopped`（可重试），应用后再次 advance → `succeeded`。

## 4. 基线 vs 修复（同一份用例，两棵树）

| 树 | 结果 | 说明 |
|---|---|---|
| `b1a0828`（干净 detached worktree） | **10 failed / 4 passed** | 10 红 = 8 个 D10 端点/保护断言（`405 Method Not Allowed` / 无 `version_snapshot`）+ D10 RBAC 用例（admin 删除 204）+ D11 契约用例（`None != "exhausted"`）|
| 本卡 `de24f93` | **14 passed** | 可删态删除成功、受保护版本拒删（错误码+指引+零副作用）、Runtime 引用拒删、活跃灰度/历史流水拒删、viewer 403、单成员完成/重试、多成员逐批、失败停止 |

## 5. 门禁

- PG 全量矩阵：`scripts/test_matrix.sh postgres` → **1588 passed / 8 skipped / 0 failed**（JUnit 见同目录）。
  *在 `backend/wt-v112-contract`（与真实仓库同层级，契约测试的「项目级副本」路径才解析正确）里跑；
  在 `.worktrees/` 下跑时该用例会把**主仓工作树**（另一分支）当成项目级副本，出现 1 条环境性失败。*
- 契约同步：`test_openapi_contract_sync.py` → **2 passed**（两份副本逐字节等于 live app spec）。
- `test_sec005_audit_before_after.py`：新增 `record_audit` 调用点显式带 `before=`/`after=` → 通过。
- 定向回归：`test_cfg008_canary_rollout.py` + `test_groups_canary.py` + 本卡用例 → 35 passed。

## 6. 凭据 0

`secret/pg.env` 的口令只进子进程 env，不落盘；对 `docs/evidence/v112_config_publish/` 全量 grep
`PG_OWNER_PASSWORD` / `PG_APP_PASSWORD` 实值 → **0 命中**；日志内无 DSN（`postgresql+psycopg://` 0 命中）。

## 7. 工程日志

- 09:29 读需求 / 建 worktree（`v1.1.2/config-publish` @ `b1a0828`）。
- 09:32 线上库核对 `fa_canary_releases`：3 条真实灰度全为单成员组，均 `stopped/PILOT_UNHEALTHY`（R6 哈希口径），无 `pilot_applied` 卡死样本。
- 09:33–09:40 D11 复现实验：单成员 / 自动 pilot / batch_size>members / 多成员 共 6 组序列在基线**全部能完成**（行为层未复现），据此把修复定义为「显式三态 + 无下一批仍判定」并改用契约+变异证伪。
- 09:44 D10 实现：service 判定 + DELETE 路由 + 审计；14 例用例全绿。
- 09:41/09:52 基线对照（10红/4绿）、变异实验（3红）。
- 09:56 契约重导出（两份副本 md5 一致）。
- 09:58 PG 全量矩阵（.worktrees 下跑出 1 条环境性契约失败 → 在 `backend/wt-v112-contract` 重跑 0 failed）。
- 未 push；main 未动；前端零改动。
