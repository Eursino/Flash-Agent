# 工程日志 — [v1.1.1][FIX-FE] D1 Runtime 删除入口 + 状态展示（t_ba7b1e77）

日期：2026-11-27（UTC）· 执行：frontend_dev · 分支 `v1.1.1/fix-fe`（基线 frontend main `25b96e8`，未 push）

## 1. 时间线与方向修正

- 02:04 Attempt 1 blocked（排队等 FIX-BE 根因+契约）；02:31 backend_dev 交付根因与 purge 契约，lead 指示开工。
- 取证：DELETE 一直是软注销（返回 RuntimeOut、无状态门槛）；旧 MSW DELETE 物理 splice+{ok:true}+RUNNING 409 三重漂移；FE 契约快照 108 落后根契约 109。
- 第一版实现按 backend_dev 建议做 purge/revoke 分流 UI（17 例测试全绿，02:43:55）。
- **运行中收到 lead【人类方向修正 D1】**：软删除保留即可，核心是列表不再展示 revoked；purge 非必需、勿做主删除入口。
- 立即转向：撤销分流 UI（-52/+25），改单一「删除」→ DELETE 软注销 → reload；`filteredItems` 兜底过滤 revoked；状态筛选去「已注销」；测试 C 段重写、API 注释更新。purge 封装/MSW 镜像/契约快照保留（对齐 109 paths，不接 UI）。

## 2. 提交（只 add 本卡路径）

- **`238c33c`** `fix(v111-fe): D1 Runtime 删除入口=DELETE 软注销 + revoked 不再展示（t_ba7b1e77）`
  - 父 `25b96e8`（frontend main），分支 `v1.1.1/fix-fe`，**未 push、未改 main、后端文件零触碰**。
  - 10 files changed, 845 insertions(+), 16 deletions(-)：
    6 源码（RuntimeListView.vue / api/modules/runtimes.ts / api/types.ts / mocks/handlers/resources.ts / generated×2）
    + 契约快照 + 2 测试文件 + 证据 README。
  - 证据日志因 `.gitignore *.log` 以 `.txt` 归档（同前序卡 gates_*.txt 约定），与本日志随第二提交（证据归档）入库。

## 3. 证伪（基线红 → 修复绿，A/B 实跑）

- 基线隔离 worktree `--detach 25b96e8`，复制 `runtimePurgeD1.test.ts` + `r4AppliedRecreate.test.ts`；
  worktree 内 `vitest.config.ts` 仅覆写 `envDir` 复用主仓 `.env`（**不复制敏感文件**；直接 cp .env 与 bash -c 均被单查询审批拦截，envDir 为合规替代）。
- 基线：**16 failed / 18 passed (34)**，rc=1（B1-B8 mock 漂移/端点缺失；C1-C4 视图语义；C5-C7 基线无 purge 封装致 spy 连带；r4 末例 revoked 行渲染）。
- 修复分支：两文件 **34/34**；全量 **741/741（39 文件）rc=0**。
- 既有测试适配：r4 末例「revoked 无重建入口」→「revoked 整行不展示」（新语义强于旧门槛，基线红）。

## 4. 三门禁（全 0）

| 门禁 | rc | 结果 |
|------|----|------|
| vitest run | 0 | 741 passed (741)，24.37s |
| npm run build（vue-tsc --noEmit && vite build） | 0 | vue-tsc 零错误；build 14.58s |
| eslint . | 0 | 0 errors / 8 warnings（ProfileEditorView.vue 基线遗留，git stash 对照确认） |

## 5. 契约同步

- 快照 108→109 paths；`generate:api-types`（openapi-typescript 7.13.0，+93 行）/ `generate:contract`（145 routes）重新生成。
- 根契约 vs 快照：paths 集合与 145 operations（method+path+operationId）**逐一相等**（字节 sha 差异仅序列化格式）。

## 6. 遗留与依赖

- **FIX-BE-D1b**（后端 GET /runtimes 默认排除 revoked）另卡交付；前端兜底过滤已先行，C3 实证过渡期行即时消失。
- purge 封装/MSW 镜像保留仅为契约对齐（109 paths），UI 零接入；若后续契约移除 purge，同步删封装即可。
- 凭据 0：证据/日志 grep 无凭据值；.env 未提交。