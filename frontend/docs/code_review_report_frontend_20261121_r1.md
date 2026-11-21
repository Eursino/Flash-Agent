# 前端代码审查报告 — 测试 R1 修复复审（DEF-009 / DEF-007 / DEF-010 + 通道契约再对齐）

## 基本信息

| 项 | 值 |
|---|---|
| 项目 | FlashAgent Console Web（frontend/flash-agent-frontend） |
| 审查范围 | 测试 R1 遗留缺陷修复（DEF-009/007/010）+ 企微 3 MAJOR 修复后的通道契约再对齐（runtime 归属 / 上限 16 / ws-wss 端点 / bot_id 唯一） |
| 审查对象 | 前端仓库 HEAD `8496945`（含 `6914e96..4d3e7c4` 测试 R1 修复、`1424b8a` 契约再对齐、`60e9872` mock pydantic 镜像、`8496945` 日志与证据） |
| 契约权威 | `/opt/data/projects/flash-agent/docs/contracts/openapi.json`（79 paths，`x-channel-settings-contract` 后端定稿） |
| 测试报告 | `/opt/data/projects/flash-agent/docs/test_report_r1.md` |
| 后端基线 | backend@`80ec0fb`（复审 R2 approved；本报告实测走真实后端，非 mock） |
| 审查日期 | 2026-11-21 |
| 审查结果 | ✅ **通过（approved=true）**：0 BLOCKER / 0 MAJOR / 4 MINOR / 2 INFO |

## 审查汇总

- 🔴 BLOCKER：**0**
- 🟡 MAJOR：**0**
- 🟢 MINOR：**4**（文案/镜像口径/漂移护栏类，均不影响功能与发布）
- ℹ️ INFO：**2**

## 审查方法（独立复跑，未沿用修复方结论）

1. **契约层**：用 esbuild 将 `src/utils/channelContract.ts` 打包为 ESM 在 Node 中执行 `channelSettingsSchemaPayload()`，与 OpenAPI `x-channel-settings-contract` 做**递归深层比对**（键集合/类型/默认值/范围/maxLength/maxItems/schema 片段/description/deprecated/labels 全字段，不只比对键名）。
2. **真实后端**：隔离 scratch DB（`/var/tmp/fa-review-t4d21`，Alembic 0001→0006）+ 随机管理员 + 随机 session/master key，uvicorn `127.0.0.1:8000`；自建探针 25 例（settings-schema、runtime 归属 0/1/多、404/400/409、未知键、ws-wss、上限 16、effective 按归属过滤）。
3. **浏览器 UI（真实后端）**：vite 5173 + `VITE_USE_MOCK=false`，CDP 注入会话（不经过口令输入），真实点击创建/编辑；XHR 钩子记录 PATCH 请求体；`performance.getEntriesByType('resource')` 复核响应码。
4. **URL 策略差分**：同一 URL 矩阵（26 例）分别喂给前端 `validateUrlPolicy`（打包后 Node 执行）与后端 `url_policy.validate_outbound_url / validate_channel_endpoint_url`，比对**接受/拒绝决策**与**错误文案**。
5. **响应式**：CDP `Emulation.setDeviceMetricsOverride` 置 1024×768 / 1280×720 / 1440×900，测 `documentElement.scrollWidth vs clientWidth` 并截图。
6. **三门禁**：亲自顺序复跑 build / vitest / lint，输出重定向到文件后读摘要；检查 `dist/` 无 MSW 残留。

## 逐项核销表

| # | 缺陷 / 要求 | 核销证据 | 结论 |
|---|---|---|---|
| 1 | **DEF-009** ChannelView 表单键与后端 channel settings 契约逐键一致 | 镜像层 vs OpenAPI 深层比对 **0 diff**（wecom 15 键=13 有效+2 deprecated、web/other 4、cli 2；default/min/max/maxLength/schema/description 全同）；表单按 `hasKey()` 契约渲染，`buildSettings()` 只遍历契约键且跳过 deprecated | ✅ 核销 |
| 2 | **DEF-009** 真实后端 UI 创建通道不再 400 | 浏览器真实点击：`POST /api/v1/channels` → **201**（`ui-rv-first`，0 Runtime 归属 null）；再次创建 → **201**（`ui-rv-auto`，`ChannelView.vue:225` 提交 `runtime_id: selectedRuntime`（空选择=null），1 Runtime 场景后端**自动归属** `rv-rt-a`），列表回显归属 `rv-rt-a`；无 `INVALID_CHANNEL_SETTING` | ✅ 核销 |
| 3 | **DEF-009** 真实后端 UI 编辑通道 | PATCH → **200**，捕获请求体：`{name, channel_type, settings(13 键全为白名单键), secret_ref_id}`，**省略 `runtime_id`**（未触碰归属）；编辑后归属保持 `rv-rt-a`，`ack_message` 修改回显 | ✅ 核销 |
| 4 | **DEF-009** mock 镜像真实契约（约束一致，不只形状） | mock handler 直接复用同一 `normalizeChannelSettings / resolveChannelRuntimeScope / assertBotIdAvailable / assertChannelLimit` 模块（`resources.ts:984/994/995/1028/1039/1046`）；`validateChannelPydantic` 的 400 + `details.fields[{loc,type,msg}]` 与实机响应逐字段对齐（实测后端 65 字符 runtime_id → 400 `VALIDATION_ERROR` + `loc:["body","runtime_id"], type:string_too_long`）；集成层用例经真实 MSW handler × 真实 api client（`tests/channelWriteContract.test.ts`） | ✅ 核销（另有 3 处镜像口径 MINOR，见下） |
| 5 | **DEF-007** URL 校验接受 docker 服务名 | 前端策略 `http://mock-llm:8090/v1` → **无错误**（UI 表单实测，base_url 无字段级错误）；后端 `POST /provider-presets` 同一 URL → **201**，落库 `base_url` 原值；`http://192.168.112.55:18090/v1` 亦接受 | ✅ 核销 |
| 6 | **DEF-007** 仍拒非法输入、与后端策略一致 | UI：`ftp://mock-llm:8090/v1` → 拒绝「base_url 必须是 http/https URL」；`not a url at all` → 拒绝；26 例差分矩阵**接受/拒绝决策 25/26 一致**（唯一分歧为前端更严格，见 INFO-01）；内嵌凭据/query/元数据地址/169.254.x/fe80:: 全部两端一致拒绝；后端 ftp → 400 `INVALID_URL` | ✅ 核销 |
| 7 | **DEF-010** 1024×768 无横向溢出 | `documentElement.scrollWidth == clientWidth`：channels 1024/1024、providers 1024/1024；无页面级横向滚动（宽表格在 `el-table` 自身滚动容器内消化）；截图 `ui_channels_1024x768.png` / `ui_providers_1024x768.png` | ✅ 核销 |
| 8 | **DEF-010** 1280/1440 不回归 | channels/providers @1280×720、1440×900：`scrollWidth == clientWidth`（1280/1280、1440/1440），4 张截图留档 | ✅ 核销 |
| 9 | **契约再对齐** runtime 归属 0/1/多规则 | 真实后端：0 Runtime 省略→201 `runtime_id=null`；1 Runtime 省略→201 自动归属；多 Runtime 省略→400 `CHANNEL_RUNTIME_REQUIRED`；显式归属创建→201+读回一致；未知→404 `RUNTIME_NOT_FOUND`；PATCH 未含 `runtime_id`→保持原值；PATCH 显式 null（多 Runtime）→400；PATCH 未知→404 | ✅ 核销 |
| 10 | **契约再对齐** 上限 16 | 16 条时第 17 条→400 `CHANNEL_LIMIT_EXCEEDED` 且未落库；前端 `MAX_CHANNELS` 上限态告警+新建禁用（代码核） | ✅ 核销（漂移护栏 MINOR-04） |
| 11 | **契约再对齐** bot_id 唯一 | 同 `bot_id`（strip 后）跨通道→409 `CHANNEL_BOT_CONFLICT`，文案含占用者与归属 Runtime | ✅ 核销 |
| 12 | **契约再对齐** ws-wss 端点 | 后端：`long_connection_url` 仅 ws/wss（http→400 `INVALID_URL`，消息首段为字段键名）；`outbound_url` 仅 http/https（ftp→400）；`reconnect_max_seconds` 1~30（31/0→400、30→201）。前端：http 长连接地址→字段级错误「long_connection_url 必须是 ws/wss URL」，**未发请求** | ✅ 核销 |
| 13 | **契约再对齐** effective 按归属过滤 | Runtime A = A 归属 + 历史 NULL 兜底（16 条全命中）；Runtime B 无归属则响应不含 `channels` 键；条目为资源表形态（id/name/channel_type/enabled/settings） | ✅ 核销 |
| 14 | **三门禁**（亲自复跑一次） | build `EXIT=0`（`✓ built in 12.39s`）／vitest `EXIT=0`（13 files / **279 passed**）／lint `EXIT=0` | ✅ 全绿 |
| 15 | **生产构建无 MSW** | `dist/` 仅 `assets/` + `index.html`；全量 `grep -ri mockServiceWorker dist` 零命中，`dist/assets/*.js` 无 `msw` 引用（vite 插件 `strip-mock-service-worker` 生效） | ✅ 核销 |

### 复跑证据（本机实测，2026-11-21 10:5x UTC）

```
$ npm run build         → BUILD_EXIT=0   （vue-tsc --noEmit && vite build，✓ built in 12.39s）
$ npx vitest run        → VITEST_EXIT=0  （Test Files 13 passed (13)，Tests 279 passed (279)）
$ npm run lint          → LINT_EXIT=0    （零 error / 零 warning 输出）
$ grep -ri mockServiceWorker dist → （无命中）
真实后端探针            → RESULT: 25/25 PASS
契约深层比对            → diff_count = 0（4 种通道类型）
URL 策略差分            → decision parity 25/26，message identical 18/26
DOM 测量                → 6/6 组合 scrollWidth == clientWidth
```

证据目录：`docs/evidence/review_frontend_20261121_r1/`
（`gate_build.txt` / `gate_vitest.txt` / `gate_lint.txt` / `probe_channel_contract_r3.py` / `probe_result.json` / `contract_deep_diff.json` / `url_policy_parity.json` / `width_measurements.json` / `ui_summary.json` / 6 张分辨率截图）

## 详细问题列表

### 🔴 BLOCKER 问题

无。

### 🟡 MAJOR 问题

无。

### 🟢 MINOR 问题

#### 1. [src/utils/urlPolicy.ts:78-94] Base URL 错误文案与后端不完全一致
- 位置：`validateUrlPolicy` 的 scheme 分支与 URL 解析失败分支
- 描述：前端 `必须是 ${schemes.join('/')} URL` 渲染为 `base_url 必须是 http/https URL`；后端 `console/services/url_policy.py:96` 为 `base_url 必须是 http(s) URL`。另：空串/不成形输入前端先报「不是合法 URL」（`:83`），后端 `urlparse` 通过后报「必须是 http(s) URL」。差分矩阵 26 例中 8 例文案不同、决策全部一致。
- 影响：用户看到的提示与后端/Swagger 文案不同；修复日志中「错误文案与后端逐字一致」的表述对这两条分支不成立（功能无影响，接受/拒绝行为一致）。
- 修复建议：把 scheme 文案改为 `http(s)`/按 spec 拼装；或明确「前端文案以可读性优先」并在日志中不宣称逐字一致。示例：
  ```ts
  const label = schemes.length === 2 && schemes[0] === 'http' ? 'http(s)' : schemes.join('/')
  return `${field} 必须是 ${label} URL`
  ```

#### 2. [src/mocks/handlers/resources.ts:1016-1055] mock PATCH 未镜像改名重名 409
- 位置：`PATCH ${API}/channels/:id` 处理体
- 描述：真后端 `update_channel`（`resource_service.py:690`）在 `name != channel.name` 时查重并抛 409 `CHANNEL_NAME_TAKEN`；mock PATCH 直接 `name: body.name ?? c.name` 赋值，无查重（仅 POST 有，`resources.ts:981`）。
- 影响：Demo/mock 模式下把通道改名为已存在名称会“成功”，与真实环境行为不一致（生产路径无影响）。
- 修复建议：在 mock PATCH 赋值前加同款检查：
  ```ts
  const nextName = body.name ?? c.name
  if (nextName !== c.name && channels.some((x) => x.id !== c.id && x.name === nextName))
    return fail(409, 'CHANNEL_NAME_TAKEN', 'Channel 名称已存在')
  ```

#### 3. [src/mocks/handlers/resources.ts:965,1018,1066] 通道 404 错误码与实机不同
- 位置：`GET/PATCH/DELETE /channels/:id` 的 not-found 分支
- 描述：mock 返回 `NOT_FOUND`，真机返回 `CHANNEL_NOT_FOUND`（实测 `PATCH /channels/does-not-exist` → 404 `CHANNEL_NOT_FOUND`）。
- 影响：UI 统一以 `[code] message` 展示，mock 模式错误码与生产不同，影响排障与按码断言。
- 修复建议：mock 三处改为 `fail(404, 'CHANNEL_NOT_FOUND', 'Channel 不存在')`。

#### 4. [src/utils/channelContract.ts:373] `MAX_CHANNELS` 为前端硬编码，缺与契约同源的漂移护栏
- 位置：`export const MAX_CHANNELS = 16`
- 描述：注释声明「≡ 生效配置 channels.maxItems 单源」，但测试仅断言字面量 `toBe(16)`（`tests/channelWriteContract.test.ts:116`），未从 `docs/contracts/openapi.json` 或配置 Schema 派生；后端调高/调低 maxItems 时前端测试仍绿。
- 影响：上限口径漂移不会被自动发现（当前 16 与后端一致，实测吻合）。
- 修复建议：在 `tests/channelContract.test.ts` 中从契约产物读取 maxItems 断言相等，或由 `scripts/gen-contract.mjs` 生成常量。

### ℹ️ INFO

#### INFO-01 [src/utils/urlPolicy.ts:45] 无方括号 IPv6 字面量：前端更严格
- `wss://fe80::1/ws` 前端判「不是合法 URL」（WHATWG URL 拒绝），后端 `urlparse` 宽松放行（hostname 解析异常未触发）。差分矩阵中唯一决策分歧项。前端更严格、拒绝侧更安全，**不构成缺陷**；如需完全一致可在后端收紧，属后端范围。

#### INFO-02 构建产物体积告警
- `gate_build.txt` 有 chunk >500 kB 的既有告警（非本轮引入）；建议后续按路由拆分（路由已懒加载，主要为 Element Plus 整包）。

## 亮点

- **契约镜像做成了单一模块 + 深层比对护栏**：`channelContract.ts` 不只是“键名对齐”，默认值/范围/schema 片段/description/deprecated/unknown-key 文案全部镜像；本轮独立深层比对 4 种通道类型 0 diff。
- **mock 复用同一归一化模块**而非复制逻辑，约束（含 `reconnect 1~30`、`max_segment_chars 100~4096`、ws/wss、白名单条目长度）天然与生产一致；pydantic 层 400 `VALIDATION_ERROR` + `details.fields` 也按**实机口径**（而非 OpenAPI 静态 422）镜像。
- **归属语义处理正确且克制**：编辑未触碰归属时 PATCH 省略 `runtime_id`（避免显式 null 触发后端重解析→多 Runtime 400），实测请求体确证；前端在多 Runtime 下用同一后端文案做字段级拦截且**不发请求**。
- **上限 16 前端有 UX 降级**（告警 + 新建禁用 + tooltip），后端仍有 400 硬兜底，双层防护。
- **无 XSS 面**：本轮改动文件无 `v-html`/`innerHTML`/`dangerouslySetInnerHTML`；无硬编码凭据；`secret_env` 只存环境变量名不落明文。

## 汇总与结论

| 维度 | 结果 |
|---|---|
| DEF-009 契约对齐（表单键 + 真实创建/编辑 + mock 约束） | 核销通过 |
| DEF-007 URL 策略（docker 服务名接受 / 非法拒绝 / 与后端一致） | 核销通过 |
| DEF-010 响应式（1024 无溢出、1280/1440 不回归） | 核销通过 |
| 契约再对齐（归属 / 上限 / bot 唯一 / ws-wss / effective 过滤） | 25/25 实测通过 |
| 三门禁 + 生产包无 MSW | 全绿 |
| 安全（XSS / 凭据 / SSRF） | 无新增问题 |

**结论：approved=true。** 测试 R1 的 3 项缺陷与契约再对齐全部实测闭环，未发现 BLOCKER/MAJOR；4 个 MINOR 均为文案/镜像口径/护栏类，可随下轮顺带处理，不阻塞发布。

## 取证环境与清理（宿主机零残留）

- 环境：uvicorn 127.0.0.1:8000 + 隔离 scratch DB `/var/tmp/fa-review-t4d21`（Alembic 0006）+ vite 5173（`.env.development.local` 临时覆盖为 real 模式，测试后删除）；无真实企微凭据、未建容器/镜像。
- 清理已复核：uvicorn/vite 进程停止（8000/5173 端口释放）、`/var/tmp/fa-review-t4d21` 与含凭据的 scratch 目录删除（`/var/tmp/fa-*` 为空）、浏览器 Cookie 清空（`document.cookie` 为空）、`.env.development.local` 已删除、`docker ps -a`/`docker images` 无 `fa-*`。
- 纪律：未修改产品代码、未创建任务、未 push；报告与证据仅本地 commit。
