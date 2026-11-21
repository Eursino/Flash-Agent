# 前端清账日志 — 交付前 MINOR 清账批（2026-11-21）

- 任务：Kanban t_5c6f9558「[清账] FlashAgent 前端 - 交付前 MINOR 清账批」
- 依据：`docs/code_review_report_frontend_20261121_r1.md`（4 MINOR + 2 INFO，范围严格限定报告清单）
- 仓库：`frontend/flash-agent-frontend`，基线 HEAD `29a751c`（工作树干净）
- 结论：**4 MINOR 全部修复并逐项 commit；2 INFO 简处留档（均无需放宽/改动行为）；三门禁全绿；URL 文案 parity 18/26 → 25/26（余 1 为 INFO-01 有意更严格）**

## 1. 逐项处理

### MINOR-01 URL 策略错误文案与后端不一致（8 例）— 已修复
commit `a3ad726`。改动 `src/utils/urlPolicy.ts`、`src/utils/validation.ts`：
1. **scheme 标签双路径**：新增 `schemeLabel` 选项。Provider Base URL（`validateBaseUrl`，镜像 `validate_outbound_url`）固定 `http(s)`；channel 端点（`coerceEndpoint`，镜像 `validate_channel_endpoint_url`）仍按 spec schemes 以 `/` 拼装（ws/wss、http/https）。
2. **解析失败分支镜像 urlparse 宽松语义**：空串/无 scheme/有 scheme 无 host（`http://`）→ 后端 urlparse 不抛错、走 scheme 分支文案；仅畸形端口/未闭合 IPv6 方括号等 ValueError 才报「不是合法 URL」。
3. **SSRF 文案 host 取原始字面量**：新增 `hostLabelForMessage()`，按 urlparse.hostname 口径（小写、去方括号与端口）从输入 authority 提取，不做 WHATWG 重序列化（`[::ffff:169.254.169.254]` 不再变成 `::ffff:a9fe:a9fe`）。
- 判定逻辑零改动（不放宽任何安全校验）；仅文案对齐。
- 回归：`tests/validation.test.ts` 新增逐字文案用例（7 断言）；`tests/channelContract.test.ts` 补 channel 侧 `http/https` 拼装断言，锁定双路径区别。

### MINOR-02 Mock 通道 PATCH 缺改名重名 409 — 已修复
commit `dc73806`。`src/mocks/handlers/resources.ts` PATCH `/channels/:id`：settings 归一化之后、归属解析之前插入改名查重（镜像后端 `update_channel` 检查顺序），重名 → `409 CHANNEL_NAME_TAKEN`「Channel 名称已存在」；未改名不查重。
- 回归：`tests/channelWriteContract.test.ts` 集成用例（409 码+文案逐字、409 未落库读回、同名提交放行、新名成功）。

### MINOR-03 Mock 通道 404 错误码 NOT_FOUND ≠ 实机 CHANNEL_NOT_FOUND — 已修复
commit `24641f8`。GET/PATCH/DELETE `/channels/:id` 三处 `fail(404, 'NOT_FOUND', …)` → `fail(404, 'CHANNEL_NOT_FOUND', 'Channel 不存在')`（文案本就一致，仅码对齐）。
- 回归：三端点集成用例，码+文案逐字断言。

### MINOR-04 MAX_CHANNELS 漂移护栏只断言字面量 16 — 已修复
commit `aa5af4c`。`tests/channelContract.test.ts` 新增同源护栏 describe（2 用例）：
- 从后端单源 `backend/flash-agent-backend/shared/protocols/config_schema.py` 正则提取 `MAX_CHANNELS` 数值，断言 ≡ 前端 `MAX_CHANNELS`（后端调限即红）；
- 断言生效配置 `channels.maxItems` 引用同一常量（`"maxItems": MAX_CHANNELS`，非独立字面量）。
- 取证说明：`docs/contracts/openapi.json` **未内联**生效配置 channels.maxItems（全文无该 maxItems），故护栏直读后端单源文件，与既有 openapi.json 护栏同为 monorepo 相对路径约定。`channelContract.ts` 常量注释同步标注护栏位置。

### INFO-01 无方括号 IPv6（`wss://fe80::1/ws`）前端更严格 — 维持，不放宽
WHATWG URL 直接拒绝、后端 urlparse 放行。属前端更严格（拒绝侧更安全），按任务口径**不为对齐而放宽安全校验**；收紧归后端范围。决策已留档于 `urlPolicy.ts` 头部注释（含样例）。parity 复测中唯一残留分歧即此例（见 §2）。

### INFO-02 Mock 列表平铺信封 vs「实机嵌套信封」— 复核前提不成立，无需改动
实测后端单源 `console/api/responses.py` `page()`（L18-32）返回**平铺** `{items,total,page,page_size,request_id}`；全部列表路由（含 channels，`console/api/routes/resources.py:550`）直接 `return page(...)`，无 `ok()` 二次嵌套。**Mock `okPage()` 平铺与实机一致**，报告所述「实机嵌套 data」与当前后端源码不符。处理：`src/mocks/helpers.ts` okPage 注释补单源引用留档（随证据 commit），行为零改动。

## 2. MINOR-01 parity 复测（修复后，真实函数差分）

探针与复审同法：后端真实 `validate_outbound_url` / `validate_channel_endpoint_url`（backend venv）vs esbuild 打包的真实 `urlPolicy.ts`（Node），复用复审归档 26 case 矩阵。

| 指标 | 复审 r1（before） | 清账后（after） |
| --- | --- | --- |
| decision_parity | 25/26 | 25/26 |
| identical_message | **18/26** | **25/26** |
| 后端重算 vs 归档不一致 | — | 0（探针口径保真） |

- 8 条文案分歧全部消除；唯一残留 = INFO-01 `wss://fe80::1/ws`（有意更严格，见 §1）。
- 证据：`docs/evidence/cleanup_frontend_20261121/url_policy_parity_after.json`（逐 case before/after）、`url_policy_parity_after_summary.txt`；探针脚本 `probe_url_parity_backend.py` / `probe_url_parity_frontend.mjs` 同目录入库可复跑。

## 3. 三门禁（最终代码态亲跑，输出重定向文件后读摘要）

| 门禁 | 命令 | 结果 | 证据 |
| --- | --- | --- | --- |
| build | `npm run build`（vue-tsc --noEmit && vite build） | exit 0，✓ built in 11.52s（chunk 体积 warning 为既有提示，非错误） | `gate_build.txt` |
| vitest | `npm test`（vitest run 全量） | exit 0，**13 files / 284 passed / 0 failed**（基线 276 → +8 新用例） | `gate_vitest.txt` |
| lint | `npm run lint`（eslint .） | exit 0，0 error 0 warning | `gate_lint.txt` |

证据目录：`docs/evidence/cleanup_frontend_20261121/`。门禁在含 INFO-02 注释的最终代码态重跑，与交付 HEAD 代码一致（证据 commit 仅追加文档）。

## 4. Commit 清单（未 push，树干净）

| commit | 项 | 内容 |
| --- | --- | --- |
| `a3ad726` | MINOR-01 | urlPolicy 文案逐字镜像（scheme 双路径/urlparse 宽松分支/host 原始字面量）+ 用例 |
| `dc73806` | MINOR-02 | mock PATCH 改名重名 409 CHANNEL_NAME_TAKEN + 集成用例 |
| `24641f8` | MINOR-03 | mock 通道三端点 404 CHANNEL_NOT_FOUND + 集成用例 |
| `aa5af4c` | MINOR-04 | MAX_CHANNELS 后端单源派生漂移护栏 |
| （本 commit） | INFO-02 留档 + 证据 | helpers.ts 单源注释、清账日志、parity 复测与三门禁证据 |

## 5. 纪律

- 范围严格限定报告 4 MINOR + 2 INFO，未扩大；判定逻辑零放宽。
- 未 push（lead 核证据后推送）；无伪造输出，全部数字来自重定向日志/JSON 实读。
- 未使用容器（无需）；临时探针产物在 scratch，入库证据仅脚本与结果文件。