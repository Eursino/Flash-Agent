# ENGINEERING LOG — [v1.1.2][FE-D10] 配置版本删除入口 + 当前生效版本标识

- **任务**：t_c60c2f0c（frontend_dev）
- **分支**：`v1.1.2/fe-config-publish`（基线 frontend main **abaf0ce**，v1.1.1 集成 HEAD）
- **后端对齐**：backend main **c16d9bc**（DELETE /api/v1/config-versions/{version_id}）
- **日期**：2026-11-27（UTC）
- **纪律**：检查点 commit；只 add 本卡路径；未 push；main 未动；未改后端。

## 提交

| commit | 内容 |
|---|---|
| `d7a7c19` | feat：契约同步 + 删除入口 + 生效标识 + MSW 镜像 + 17 证伪用例（11 files，+879/−22） |
| （本提交） | chore：eslint 新增告警收口（2 处模板换行）+ 四门禁证据归档 |

## 范围与决策

### 1. D10 删除入口（ConfigPublishView 版本列表）
- 可删态判定单源后端 `config_service.py:1017 VERSION_DELETEABLE_STATUSES = frozenset({"draft","validated","retired"})`；
  前端 `stateMachine.isDeletableVersion` 逐字镜像，仅用于按钮可用性预判。
- 可删态 → 红色「删除」按钮 → ElMessageBox 二次确认（明示仅草稿/已校验/已停用可删、不可恢复）→
  `configApi.versions.remove`（真实 `DELETE /config-versions/{id}`，解除 v1.1.1 的 CapabilityUnavailable 降级）→
  成功提示 + `list.reload()`。
- 受保护态（published/applying/applied 等）→ 置灰按钮 + tooltip（`versionDeleteProtectedHint`，文案同源后端
  `VERSION_DELETE_PROTECTED_LIFECYCLES` 保护语义：审计与回滚依赖该版本）。
- **409 VERSION_DELETE_PROTECTED**：弹窗如实展示后端 `message` + blockers 表（保护原因中文化标签 /
  说明 + runtime_ids/canary_ids 引用清单 / 逐条处理指引）+ guidance。blocker code 未知时原样透传。
  「能否删」的最终裁决在后端，前端不重复实现保护规则（retired 被引用时按钮可用但服务端拒删 → 弹窗指引）。
- 新增窄化类型 `ConfigVersionDeleteBlocker` / `ConfigVersionDeleteProtectedDetails`（ErrorEnvelope.details
  是自由 dict，用 [FE] 接口而非 any）。

### 2. 当前生效版本标识（UX：生命周期态 ≠ Runtime 实时生效态）
- **ConfigPublishView 版本列表**：`appliedRuntimeByVersion`（runtimes[].applied_version_id 反查）→
  真正被 Runtime 应用的版本行追加绿色「生效中」徽标 + tooltip「当前生效于 Runtime：{names}」。
  published/applying 等生命周期态不再被误读为「正在跑」。
- **RuntimeDetailView**：
  - 概览「已应用版本」旁「生效中」徽标（data-test=applied-version-badge）；
  - 生效配置面板三级继承表：applied_version_id 对应行高亮（effective-applied-row）+「生效中」徽标 +
    表下口径说明（生命周期态 vs 实时生效态）；
  - 配置应用下拉：当前生效版本选项追加「· 生效中」后缀。
- 未改版本生命周期语义与既有状态机显示。

### 3. MSW 镜像（src/mocks/handlers/config.ts）
- `DELETE /config-versions/:id`：guarded('configs:write') → 404 VERSION_NOT_FOUND → scope 校验 →
  blockers → 409 VERSION_DELETE_PROTECTED（details 形状/文案逐字同源后端）→ splice →
  审计 `config.version.delete`（before=版本摘要，after=显式「已不存在」，SEC-005）→ 204。
- **与后端的数据模型差异（代码注释明示）**：
  - mock 无 ConfigAssignment 表 → Runtime 引用取 desired/applied/last_good 并集；
  - mock 灰度状态词表（in_progress/succeeded/failed/stopped，resources.ts 同口径）≠ 后端
    ACTIVE_CANARY_STATUSES（pending/pilot_applied/expanding）→ 活跃判定取「非终态」。

### 4. 契约同步
- 权威源 backend `docs/contracts/openapi.json`（md5 `5baede0320f60cc1c2c37a6ca45728d6`）。
  三份契约程序化比对：唯一差异 = backend 独有 `delete /api/v1/config-versions/{version_id}`，schemas 无增改。
- monorepo `docs/contracts/openapi.json` 同步为 backend 版（monorepo 根目录**非 git 仓库**，该文件为未跟踪
  工作副本；前端仓 `tests/contract-snapshot/openapi.json` 为受跟踪快照，已同步）。
- `generate:api-types`（openapi-typescript 7.13.0）+ `generate:contract`：**145 → 146 routes**，
  生成物 diff 仅 delete 路由/operation（204/400）。
- 契约声明缺口（如实记录）：backend DELETE responses 仅声明 204/400，409 VERSION_DELETE_PROTECTED
  只在 description 描述 → 前端 409 分支按后端实现对齐（wire 用例覆盖）。

## 证伪用例（17 新增，两层互补）

### tests/configVersionDelete.test.ts（wire，msw/node，11）
- 契约：CONTRACT_ROUTES 含 delete 路由。
- 删除成功 ×3（draft/validated/retired）：204 + 列表不再含 + 审计 before/after（SEC-005）。
- 受保护拒删 ×5：published（VERSION_STATUS_PROTECTED 文案逐字）；applied+Runtime 引用（双 blocker +
  runtime_ids）；draft+活跃灰度（CANARY_ACTIVE，证伪「可删态一定能删」）；validated+历史灰度
  （CANARY_HISTORY）；retired+last_good 引用（RUNTIME_REFERENCED，证伪「retired 一定能删」）。
- 404 VERSION_NOT_FOUND；viewer 403（configs:write 门禁）。

### tests/configVersionDeleteUi.test.ts（jsdom 真实 SFC 挂载，6）
- 可删态 3 可用按钮 / 受保护态 2 置灰。
- 二次确认取消不调用；确认 → DELETE + 成功提示 + 列表真刷新（spy splice 验证非本地假删）。
- 409 → 弹窗展示后端 message/blocker 标签/指引/引用清单，版本不删。
- 生效徽标仅 applied_version_id 命中行（published 未应用不标）+ tooltip Runtime 名。
- Runtime 详情：概览徽标 + 继承表行高亮/徽标 + 口径说明 + 应用下拉「· 生效中」（未应用版本不标）。

## 四门禁（本分支 HEAD，证据见同目录）

| 门禁 | 结果 | 证据 |
|---|---|---|
| vitest 全量 | **814/814 passed**（47 files；基线 797 + 新增 17） | gate_vitest_full.txt |
| vue-tsc --noEmit | **rc0** | gate_typecheck.txt |
| vite build | **rc0**（12.79s） | gate_build.txt |
| eslint . | **rc0，0 errors / 8 warnings**（= 基线既有告警，新增 4 条已收口） | gate_eslint.txt |

基线参考（t_dd9adf08 @ abaf0ce）：797/797、tsc0、build0、eslint 0err/8warn。

## 变更文件（11 + 证据）

src/api/generated/{contract-routes.ts,openapi.d.ts}、tests/contract-snapshot/openapi.json、
src/api/modules/config.ts、src/api/types.ts、src/utils/stateMachine.ts、src/mocks/handlers/config.ts、
src/views/ConfigPublishView.vue、src/views/RuntimeDetailView.vue、
tests/configVersionDelete.test.ts、tests/configVersionDeleteUi.test.ts。