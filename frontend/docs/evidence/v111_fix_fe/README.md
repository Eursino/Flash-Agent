# 证据 — [v1.1.1][FIX-FE] D1 Runtime 删除入口 + 状态展示（t_ba7b1e77）

日期：2026-11-27（UTC）· 执行：frontend_dev · 分支 `v1.1.1/fix-fe`（基线 frontend main `25b96e8`）

## 0. 方向修正（lead 运行中送达，最高优先）

> 【人类方向修正 D1】软删除(DELETE→revoked)保留即可，核心是列表不再展示已注销 Runtime。
> 后端另卡 FIX-BE-D1b 让 GET /runtimes 默认排除 revoked。前端据此：
> ①列表不显示 revoked（后端过滤后自然不显示，前端亦可兜底过滤 status=revoked）；
> ②删除按钮调 DELETE 软注销，成功后列表即时移除该行；
> ③purge 物理删除端点非必需，不要作为主删除入口。

本卡最终实现严格按此方向：**单一「删除」按钮 → `DELETE /api/v1/runtimes/{id}`（软注销）→ reload + 前端兜底过滤 revoked**。
purge 端点仅保留 API 封装 / MSW 镜像 / 契约快照（对齐 109 paths），**不接入任何 UI**。

## 1. 根因（取证结论，与 FIX-BE t_d24c703d 一致）

1. `DELETE /api/v1/runtimes/{id}` 语义一直是**软注销**：`status='revoked'` + 撤销 DeviceCredential / 未消费 EnrollmentToken；契约 200 返回 `DataEnvelope_RuntimeOut_`，**无状态门槛**（operationId `revoke_runtime_api_v1_runtimes__runtime_id__delete`）。
2. `revoked` 为终态（`src/utils/stateMachine.ts` `revoked: []`）。旧 UI 删除后行滞留列表恒显「已注销」，且确认文案谎称「删除后不可恢复 / 仅离线/已注销可删除」→ 人类观感「无法删除、恒显示已注销」。
3. 旧 MSW `DELETE /runtimes/:id` 为**物理 splice + 返回 {ok:true} + RUNNING 409**，与真实契约三重漂移，掩盖了缺陷（本卡已重写镜像）。
4. 状态展示映射本身正确（`DEVICE_STATUS_DISPLAY` pending=待注册 / revoked=已注销），缺陷主因是「删除实为注销 + revoked 滞留展示」。

## 2. 修复内容

| 文件 | 变更 |
|------|------|
| `src/views/RuntimeListView.vue` | `filteredItems` 兜底过滤 `status !== 'revoked'`（兼容 FIX-BE-D1b 部署前过渡期）；状态筛选下拉移除「已注销」选项（`statusFilterOptions`）；单一「删除」按钮（`data-test="runtime-remove"`，`runtimes:write` 门禁）→ `removeRuntime`：确认文案如实（注销+凭证/令牌作废+不再展示）→ DELETE → `ElMessage.success('已删除（已注销）')` → `list.reload()` 即时移除该行 |
| `src/api/modules/runtimes.ts` | `remove` 返回类型 `{ok:boolean}` → `RuntimeInfo`（对齐契约，全仓无旧类型消费点）；新增 `purge` 封装（仅契约镜像，注释明示 UI 不使用） |
| `src/api/types.ts` | 新增 `RuntimePurgeResult = S['RuntimePurgeOut']` |
| `src/mocks/handlers/resources.ts` | DELETE 重写为软注销镜像（404/403 scope、status=revoked、作废未消费注册令牌、审计 `runtime.revoke`、返回 RuntimeOut）；新增 `POST /runtimes/:id\:purge` 镜像（409 NOT_PURGEABLE/BUSY、released 11 键、审计保留）——仅契约镜像用途 |
| `tests/contract-snapshot/openapi.json` | 108 → **109 paths**（补 `POST /api/v1/runtimes/{runtime_id}:purge`） |
| `src/api/generated/openapi.d.ts` / `contract-routes.ts` | `npm run generate:api-types`（+93 行，RuntimePurgeOut）/ `generate:contract`（**145 routes**）重新生成 |
| `tests/runtimePurgeD1.test.ts` | 新增 17 例（A 状态展示守卫 / B 契约镜像 B1-B8 / C 视图 C1-C7） |
| `tests/r4AppliedRecreate.test.ts` | 末例「revoked 无重建入口」升级为「revoked 整行不展示」（新语义强于旧门槛） |

## 3. 证伪用例：基线红 → 修复绿（A/B 实跑）

基线隔离 worktree：`git worktree add --detach … 25b96e8`，复制两个测试文件，
`vitest.config.ts` 仅覆写 `envDir` 指向主仓库复用 `.env`（不复制敏感文件）。

| 段 | 基线 25b96e8 | 修复分支 |
|----|--------------|----------|
| A1-A2 状态展示守卫 | 2 passed（基线即绿，防回归） | 2 passed |
| B1-B8 契约镜像 | **8 failed**（旧 mock 物理删除/409 RUNNING/{ok:true} 漂移；purge 端点缺失） | 8 passed |
| C1-C4 视图语义 | **4 failed**（revoked 行渲染、旧确认文案、无兜底过滤、筛选含「已注销」） | 4 passed |
| C5-C7 守卫 | 3 failed（基线 `runtimesApi.purge` 不存在致 beforeEach spy 抛错——基线差异连带，非语义断言） | 3 passed |
| r4 末例 revoked 不展示 | **1 failed**（基线渲染 revoked 行） | 1 passed |
| 合计（两文件 34 例） | **16 failed / 18 passed** | **34 passed** |

原始日志：`baseline_ab_25b96e8.log`（基线 rc=1）。修复分支单文件 17/17（02:43:55 首版、转向后重跑全绿）。

## 4. 三门禁（修复分支，全 0）

| 门禁 | rc | 结果 | 日志 |
|------|----|------|------|
| vitest run（全量） | 0 | **741 passed (741)**，41 文件，24.37s | `gate_vitest_full.log` |
| build（vue-tsc --noEmit && vite build） | 0 | vue-tsc 零错误；vite build 14.58s | `gate_build.log` |
| eslint . | 0 | **0 errors** / 8 warnings | `gate_eslint.log` |

8 warnings 全部位于 `src/views/ProfileEditorView.vue`（591/647/676/683 行，本卡未触碰）；
`git stash` 对照基线同样 8 warnings → **基线遗留，非本卡引入**。

## 5. 契约同步

- 根契约 `docs/contracts/openapi.json`：109 paths（sha256[:16] `6ce5d1acf2caabb9`）。
- 前端快照 `tests/contract-snapshot/openapi.json`：109 paths（sha256[:16] `c3d0b0a87d074e59`）。
- 字节 sha 差异为序列化格式；**语义逐一对齐**：paths 集合相等、145 operations（method+path+operationId）集合相等（探针 `probe_contract_sync.py` 实跑：`paths equal: True / operations equal: True / purge in fe: True`）。
- `generate:api-types` / `generate:contract` 由同步后快照重新生成，无手改。

## 6. 凭据 0 与纪律

- 证据/日志 grep（VITE_DEMO/password/Bearer/secret/token=）仅命中构建产物文件名，**无凭据值**；`.env` 未复制未提交（基线 worktree 以 envDir 复用）。
- 只 add 本卡路径；未 push；未改 main；后端仓库全程只读（`git show`/`git diff` 取证）。
- 后端 `GET /runtimes` 默认排除 revoked 由另卡 **FIX-BE-D1b** 交付；前端兜底过滤已先行，过渡期（旧后端仍返回 revoked 行）由 C3 用例实证行即时消失。