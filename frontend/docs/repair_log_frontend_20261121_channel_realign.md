# 前端修复日志 — 通道契约再对齐（企微 3 MAJOR 修复后）

- 任务：t_ac432fa3（Kanban，frontend_dev）
- 日期：2026-11-21
- 契约来源：`docs/contracts/openapi.json`（后端复审 R2 通过版，79 paths）+ 后端 `repair_log_backend_20261121_wecom_major.md` §5 契约变更说明
- 上游：t_51aa4711 企微复审 R2 approved（backend@80ec0fb）；背景 DEF-009 见 `docs/test_report_r1.md`
- 范围：仅契约对齐（runtime 归属 / 上限 16 / ws-wss 端点 / 错误码 / settings 键），不扩大

## 批次 1 — frontend@1424b8a

契约产物重生成 + 写入侧镜像 + ChannelView UI + mock + 21 新用例：

1. `src/api/generated/openapi.d.ts` / contract-routes 重生成：ChannelCreate/Patch/Out 增 `runtime_id`（nullable，≤64）。
2. `src/utils/channelContract.ts` 镜像层：
   - `MAX_CHANNELS=16`（与生效配置 channels.maxItems 同源）；
   - runtime 归属解析镜像后端 `_resolve_channel_runtime_scope`：0 个留空合法 / 恰好 1 个自动归属 / 多个必须显式（400 CHANNEL_RUNTIME_REQUIRED）；
   - bot_id 唯一（strip 后）冲突 409 CHANNEL_BOT_CONFLICT；未知 runtime 404 RUNTIME_NOT_FOUND；
   - endpoint 400 文案首段为字段键名（MINOR-02）：`long_connection_url 必须是 ws/wss URL`、`outbound_url 必须是 http/https URL`；
   - settings 契约 15 键=13 有效+2 deprecated（agent_id/app_id），reconnect_max_seconds 1~30。
3. `src/views/ChannelView.vue`：
   - 归属 Runtime 下拉（自动选项文案随 0/1/多规则变化；多 Runtime 时「自动（多 Runtime 时不可用，须显式选择）」）+ 归属提示文案；
   - 列表「归属 Runtime」列（null → 未归属标签）；
   - 上限态：alert 提示 + 新建按钮禁用（tooltip 说明）；
   - 错误降级：ApiError 明示 `[code] message`；CHANNEL_RUNTIME_REQUIRED/RUNTIME_NOT_FOUND 落到归属字段级错误；
   - 编辑语义：仅在创建或归属变化时提交 runtime_id（未触碰归属的 PATCH 省略该键，避免显式 null 触发后端重解析）。
4. mock（`src/mocks/handlers/resources.ts`、`config.ts`、`db.ts`）：写入侧全部新校验镜像 + effective channels 按 Runtime 归属过滤（NULL 历史兜底归最早 Runtime）。
5. 新增 `tests/channelWriteContract.test.ts`（23 用例）等，共 +21 用例。

## 批次 2 — frontend@60e9872

真实后端探针首轮 24/25，唯一差异 B8：**pydantic 层校验实机返回 400 VALIDATION_ERROR**（`console/api/errors.py:119`），OpenAPI 静态声明 422 与运行时不符。
处置：mock 通道 POST/PATCH pydantic 层改为 400+fields 镜像（`validateChannelPydantic`），测试/探针期望同步。
发现项上报：lead 已登记后端清账批 MINOR-11（后端文档口径，属后端范围，前端不处理）。

## 真实后端实测（隔离环境，无真实凭据）

环境：uvicorn 127.0.0.1:8000 + 隔离 scratch DB `/var/tmp/fa-ac432fa3/console.db`（Alembic 0006 已应用），bootstrap 随机管理员；vite 5173 真实模式（USE_MOCK=false）。

### API 探针 25/25 PASS（DB 重置后复证）

见 `evidence/channel_realign_ac432fa3/probe_channel_contract_r3.json` / `probe_run.txt`：

- A1-A2：settings-schema wecom 15 键=13 有效+2 deprecated；long_connection_url 仅 ws/wss、reconnect 1~30。
- B0-B13：0 Runtime 省略→201 null；1 Runtime 省略→自动归属；多 Runtime 省略→400 CHANNEL_RUNTIME_REQUIRED；显式归属创建+读回一致；未知 runtime→404；runtime_id 65 字符→400 VALIDATION_ERROR（实机口径）；同 bot_id→409；编辑改归属 B→A 200；编辑未含 runtime_id 保持原值；编辑显式 null（多 Runtime）→400；编辑未知 runtime→404。
- C1-C5：未知 settings 键→400 INVALID_CHANNEL_SETTING 文案逐字；http 长连接→400 INVALID_URL 键名首段；ftp 出站→400；reconnect 31/0→400、30 上界→201。
- D1：16 条时第 17 条→400 CHANNEL_LIMIT_EXCEEDED 且未落库。
- E1-E3：effective channels 按归属过滤（A=归属+NULL 兜底 16 条；B 无归属则不含 channels 键）；条目为资源表形态。

### UI 完整交互实测（浏览器真实点击，wire 级 netlog 证据）

见 `evidence/channel_realign_ac432fa3/ui/ui_summary.json` + 7 张截图 + netlog：

1. 初始上限态：16 行 + 上限 alert + 新建禁用 + 归属列（未归属/r3-rt-a）。
2. UI 删除 r3-reconnect30：DELETE 204 → 15 行，alert 消失，新建启用。
3. 创建归属留空提交：前端镜像校验拦截（多 Runtime 必选），字段级错误文案与后端口径一致（未发请求；后端 400 兜底由探针 B5 覆盖）。
4. 创建显式选 r3-rt-b：POST 201，runtime_id=f8ec040e…，列表读回 r3-rt-b。
5. 编辑归属 B→A + 改名：PATCH 200 含 runtime_id=A，读回 r3-rt-a，16 条上限 alert 恢复。
6. 编辑未触碰归属（仅改 ack_message）：PATCH 200 **省略 runtime_id**，归属保持 A。
7. 单资源读回 GET /channels/{id}：200，runtime_id/name/settings 与写入一致。

## 三门禁（HEAD 60e9872 复跑，输出重定向后读摘要）

| 门禁 | 结果 |
| --- | --- |
| build（vue-tsc --noEmit && vite build） | EXIT=0，✓ built in 12.74s |
| vitest run | EXIT=0，13 files / **279 passed** |
| lint（eslint .） | EXIT=0 |

证据：`evidence/channel_realign_ac432fa3/gates_{build,vitest,lint}.txt`（.gitignore 排除 *.log，证据日志以 .txt 入库，沿用既有惯例）。

DEF-007/010 不回归：urlPolicy 模块（`src/utils/urlPolicy.ts`）未改，validation.test.ts 59 用例 + channelWriteContract 23 用例（含 ws/wss 端点镜像）全过；DEF-010 的 1024 最小宽度 CSS（index.scss）本轮零改动（diff 仅 9 个 TS/Vue 文件）。

## 批次 3 — 本提交

- 证据归档 `docs/evidence/channel_realign_ac432fa3/`（21 件：探针脚本/结果/运行日志、bootstrap 重置日志、三门禁日志、UI 7 截图 + 6 JSON（4 netlog + 单资源读回 + 汇总））。
- 归档前对全部文件做运行时敏感值扫描（bootstrap 密码/master key/session secret/探针密码/会话 Cookie 值，含 PNG 二进制扫描）：21/21 CLEAN，值不落盘不打印。
- 本日志。

## 清理（宿主机零残留，已执行并复核）

- 进程：uvicorn pid 28801、vite pid 30271/30301/30302 全部停止。
- 目录：`/var/tmp/fa-ac432fa3`（隔离 DB）与任务 scratch 目录整体删除。
- 凭据：env.sh / probe_creds.json / cookie_values.json 随 scratch 删除，复核 GONE；浏览器会话 Cookie（fa_session/fa_csrf）经 CDP 清除，remaining=0。
- 未 push 任何 commit；未使用真实凭据；未用容器。

## 遗留 / 上报

- MINOR-11（lead 登记，后端范围）：OpenAPI validation 响应静态声明 422 vs 实机 400 VALIDATION_ERROR。前端 mock 已按实机 400 镜像，后端修正导出后前端无需再改（镜像以实机为准）。