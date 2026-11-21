# 修复日志 — FlashAgent 前端 DEF-015 写审批 UI（v2 重建卡）

- 任务卡：t_0e016c61（run 124，崩溃恢复收尾）
- 日期：2026-11-21（UTC）
- 工作目录：`frontend/flash-agent-frontend`
- 上游：后端 MAJOR-01 修复 + R2 复审 approved=true（父卡 t_5c317f8c，0 BLOCKER / 0 MAJOR / 2 MINOR / 4 INFO）
- 契约最终态：`docs/contracts/openapi.json` 81 paths，sha256 `4302bb1e967da37e3cf5a9bbd5242829d59ac1cbc106eee4bca3bf26fa5215dc`（与 R2 复审四副本指纹一致，本轮亲测复核）

## 1. 批次与提交（均未 push）

| 批次 | commit | 内容 |
|---|---|---|
| 1 | `d9dda27` | 契约重生成（81 paths 含 channels approvals/approve）+ 写审批 API 层与类型 + `hasGlobalPermission` |
| 2 | `fae92d2` | mock 写审批镜像：种子五态（pending/approved/rejected/executed/failed）+ 离线通道、approvals/approve handlers 全镜像（含校验约束、400 先于 403、权限文案逐字） |
| 3 | `729ca03` | `ChannelApprovalsView` 独立审批入口 + 路由 + `ChannelView` 审批按钮；18 用例全路径 |
| 4 | 本次 | chat_id 空串兜底显示 + 真实后端探针复跑证据 + 三门禁证据 + 本日志 |

### 崩溃恢复说明
attempt 2（run 123）已完成批次 1–3 与真实后端 API 探针（60/60），在浏览器实测准备阶段因会话存储故障崩溃（managed_worker_failed）。工作区遗留 2 项在途改动：`ChannelApprovalsView.vue` chat_id 兜底修复、证据目录。本轮按 lead 恢复指令收尾：在途改动检查点 commit、探针以新鲜凭据**复跑**取第一手证据、三门禁一次全绿、证据归档。

## 2. 功能覆盖（任务项 1/2）

- 通道详情入口（ChannelView 审批按钮）+ 独立审批入口（ChannelApprovalsView，路由可达）
- pending 审批列表：user_id / chat_id / text / created_at 全展示；平铺分页信封 `{items,total,page,page_size,request_id}`
- 批准/拒绝：`POST /channels/{id}/approve {approval_id, approved}`，ElMessageBox 二次确认，决策后状态刷新
- 状态派生展示：pending / approved / rejected / executed / failed（failed 为 MAJOR-01 修复后新增态，可重试）
- 错误处理：409 ALREADY_DECIDED / 404 APPROVAL_NOT_FOUND·CHANNEL_NOT_FOUND / 503 CHANNEL_RUNTIME_OFFLINE·APPROVAL_RUNNER_UNAVAILABLE 明示；权限不足（channels:read / 全局 channels:write）降级文案逐字镜像后端
- mock 镜像真实契约：五态种子 + 离线通道 + Query/Body 校验约束（page≥1、1≤page_size≤100、status 枚举、approval_id 非空白≤64、Body 键集精确）
- chat_id 兜底：单聊 chat_id 为空串是**真实后端行为**（探针 check #6 实证）；UI 会话列与确认对话框在空串时兜底显示 user_id（单聊会话即该用户），chat_type 标签保留，不伪造数据

## 3. 真实后端实测（任务项 3，本轮亲跑）

探针：`docs/evidence/def015_ui_729ca03/probe_api_def015.py`（60 项）
装配：`assemble.py` — 真实 Console `create_app`（真库迁移 + 真登录/CSRF）× 真实 Runtime `_channel_command` → ChannelManager → WeComChannel → ApprovalStore 落盘；隔离实例 `/var/tmp/fa-def015-ui`，随机会话/主密钥（setup_env.py 生成，用后即清）。
后端 HEAD：`6465a28`（产品代码 `98b3014`，R2 复审对象，探针期间无变更）。

**结果：TOTAL=60 FAILED=0，exit=0**（`probe_api_run.txt` / `probe_result.json`）。关键路径：

- 列表：401 未认证 / viewer 5 条 pending / 平铺信封 wire keys / wire 字段集不暴露 claimed·failed_error·channel_id / reverse 最新在前 / user_id·chat_id·text·created_at 齐全
- 批准：200 executed + 文案「审批通过，任务已执行（只执行一次）」/ runner 只 +1 / decided_by=登录用户名（防冒名）
- 拒绝：200 rejected 无执行；拒绝后批准 → 409 终态不可翻转
- 重复决定：已执行项再批准 → 200 already_executed 幂等不重放（delta=0）；再拒绝 → 409 ALREADY_DECIDED 文案逐字
- 离线：GET/POST → 503 CHANNEL_RUNTIME_OFFLINE 文案逐字、未执行
- 权限：tester 无 channels:read → 403「缺少权限: channels:read」；viewer 决策 → 403「需要全局范围权限: channels:write」；无 CSRF → 403 CSRF_INVALID 且未执行
- 校验：非法 status / page=0 / page_size=0·101 / 空白 approval_id（MINOR-04 不下发 Runtime）/ >64 / Body 键集缺失·多余 → 400 VALIDATION_ERROR
- 404：未知 approval_id / 未知 channel / 跨通道 id 不越权 / 未知 runtime
- MAJOR-01 失败路径：runner 抛错 → 502 COMMAND_REJECTED，派生 failed 列表可见、不暴露内部字段、status=failed 过滤命中；failed 再批准 → 200 executed（重试不卡 in_progress）；no_runner → 503 APPROVAL_RUNNER_UNAVAILABLE 同样 failed 可重试
- 归属：runtime_id 不一致 → 409 CHANNEL_RUNTIME_MISMATCH；显式归属 → 200
- 审计：channel.approve 成功/失败均留痕 13 条，均含 channel_id + approval_id
- 对账：runtime 终态 executed×2 / rejected×1 / pending×2；落盘与内存一致（重启可恢复）；runner 总调用 5 次精确对账

## 4. 三门禁（一次全绿，输出重定向文件）

| 门禁 | 结果 | 证据 |
|---|---|---|
| build（vue-tsc --noEmit && vite build） | exit=0，14.12s（chunk >500kB 为既有提示非错误） | `build_gate.txt` |
| vitest run | exit=0，**14 files / 302 tests 全过**（含审批 18 用例） | `vitest_gate.txt` |
| eslint . | exit=0，零告警 | `lint_gate.txt` |

生产无 MSW：dist 无 mockServiceWorker.js；全部 50 个 JS chunk `grep -ci mockserviceworker` 与 `grep -ci msw` 均 0（`no_msw_gate.txt`）。三层门控（client.ts PROD 硬 false / main.ts DEV-only 动态 import / stripMockServiceWorker 插件）为既有架构，本轮产物实测佐证。

## 5. 证据归档与敏感值治理

归档目录：`docs/evidence/def015_ui_729ca03/`（12 件）：
`setup_env.py` `assemble.py` `probe_api_def015.py` `serve_def015.py` `browser_login.py` `probe_api_run.txt` `probe_result.json` `serve_backend.txt` `build_gate.txt` `vitest_gate.txt` `lint_gate.txt` `no_msw_gate.txt`

- 归档前运行时敏感值扫描（16 个秘密值：新旧凭据 + 会话 Cookie，字节串匹配，只打印 CLEAN/LEAK）：`probe_creds.json`（5 hits）与 `browser_cookies.json`（6 hits）判 LEAK，**删除不入库**（凭据可由 setup_env.py 再生）；运行时 DB 副本 `var/` 删除；其余 10 件 CLEAN。
- `serve_backend.log` 按仓库惯例（.gitignore 排除 *.log）改名 `.txt` 入库。
- 会话 secret 已在复跑时轮换，崩溃前浏览器旧 Cookie 密码学失效。

## 6. 清理（用后即清）

- kill 崩溃残留进程：serve_def015.py（uvicorn 127.0.0.1:8000，pid 5390）、vite dev（127.0.0.1:5173，pid 5914）
- 删除隔离实例目录 `/var/tmp/fa-def015-ui`（探针 DB / runtime state / backups）
- 删除 scratch 旧凭据备份与清理脚本

## 7. 已知边界（不阻塞，留档）

- 探针 `delivery_ok=false` 为隔离环境预期（无真实企微连接，delivery 路径返回未投递），不影响审批决策语义验证。
- 后端 R2 已披露 MINOR-01(r2) 失败后重试重复写窗口、MINOR-02(r2) claimed 残留无人工释放入口，属后端范畴，不在本卡处理。
- 浏览器端 UI 走查未在本轮执行（lead 恢复指令将实测收窄为隔离实例 API 关键路径）；UI 逻辑由 18 项 vitest 用例覆盖，独立审查卡 t_83fa8e4b 将做独立验证。