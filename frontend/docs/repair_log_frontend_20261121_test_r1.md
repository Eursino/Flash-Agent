# 前端修复日志 — 测试 R1（DEF-009 契约 / DEF-007 URL / DEF-010 响应式）

- 任务：t_e6b8660d「[修复] FlashAgent 前端 - 测试R1（契约对齐+URL+响应式）」
- 日期：2026-11-21（UTC）
- 仓库：frontend/flash-agent-frontend，基线 `b821e5e`，修复提交 `6914e96..4d3e7c4`（+ 本日志/证据提交），**未 push**
- 契约权威：`/opt/data/projects/flash-agent/docs/contracts/openapi.json`（后端 t_f8d2eae6 定稿，79 paths，内联 `x-channel-settings-contract`）
- 测试报告：`/opt/data/projects/flash-agent/docs/test_report_r1.md`

## DEF-009（P1）通道 settings 契约对齐 — 已修复并实测核销

**根因**：ChannelView 提交 `allow_from / max_message_length / retry_max / mention_required / session_isolation` 5 个后端白名单外键 → 400 INVALID_CHANNEL_SETTING，UI 无法创建任何企微通道。

**修复**（commit 79a8a78 / bc3e5ba / ac299d9 / 4d3e7c4）：
- 新增 `src/utils/channelContract.ts`（350 行）：逐键镜像 OpenAPI `x-channel-settings-contract`（13 合法键 + 类型/默认值/范围），作为表单与 mock 的单一契约源；`tests/channelContract.test.ts` 漂移护栏（契约产物 vs 镜像层逐键断言）。
- 键映射：`allow_from` → `allowed_users`/`allowed_groups`（用户/群白名单两个多行文本，按行 split）；`mention_required` → `require_mention`；`max_message_length` → `max_segment_chars`（100~4096）；`retry_max` → `reconnect_max_seconds`（**1~30**，后端新硬上限）；`session_isolation` 删除（后端无对应语义键）。表单按 settings-schema `hasKey` 契约驱动条件渲染，绝不提交契约外键。
- 范围对齐：`dedupe_ttl_seconds` 30~86400、`heartbeat_seconds` 5~120、`reconnect_max_seconds` 1~30；`app_id/agent_id` deprecated 不再出现于表单。
- mock 同步镜像：`src/mocks/handlers/resources.ts` 提供 settings-schema、未知键 400 INVALID_CHANNEL_SETTING（文案逐字「未知设置: ['<key>']」）、范围校验与真实后端一致；`src/mocks/db.ts`、`handlers/config.ts` 同步。
- 类型修复（ac299d9）：vue-tsc 3.3.14 对 reactive 属性 + textarea + v-if 组合误报 → settings/白名单文本改独立 ref + hasKey 条件渲染规避；移除契约外 keyword 查询。
- 契约产物重生成：`src/api/generated/openapi.d.ts`（+409）、`contract-routes.ts`、`src/api/types.ts`。

**实测证据（真实后端，隔离 scratch DB，非 mock）**：
- API 套件 **9/9 PASS**（`docs/evidence/test_r1_frontend/api_channel_evidence.json` + `api_run.log`）：创建 201 / 编辑 200 / 未知键 400 / reconnect=31 → 400 / 各范围越界 400 等负例。
- **浏览器 UI 创建**：POST /api/v1/channels → **201**（id `776ccb94-bce1-457a-877b-ca4f88ef0696`），请求体 settings 仅含 13 个契约键，无 400（`ui_netlog_full.json`）。
- **浏览器 UI 编辑**：PATCH → **200**，allowed_users=["zhang.san","li.si"]、ack_message、max_segment_chars=1500 修改全部回显一致（`ui_edit_netlog.json`）。
- **读回复核**：GET /channels/{id} → 200，持久化值与提交一致（`ui_readback.json`）。
- 列表页截图：`ui_channel_list_after_edit.png`。

## DEF-007（P2）Base URL 校验拒绝 docker 服务名 — 已修复并实测核销

**根因**：前端旧校验按公网/内网区分强制 HTTPS，抢先拒绝后端接受且部署在用的 `http://mock-llm:8090/v1`。

**修复**（commit 79a8a78）：
- 新增 `src/utils/urlPolicy.ts`（99 行）逐条镜像后端 `console/services/url_policy.py`：仅指定 scheme（Provider http/https；channel 长连接 ws/wss）、必须带 host、拒内嵌凭据；Provider Base URL 额外拒 query/fragment（channel 端点允许）；统一拦截云元数据/链路本地地址（metadata 主机名、169.254.0.0/16、fe80::/10、IPv4-mapped）；**不再按公网/内网区分 HTTPS 强制**——docker 服务名与内网 IP 均为后端接受的合法部署形态；错误文案与后端逐字一致；MAX_URL_LENGTH=500。
- `src/utils/validation.ts` 接入新策略；`tests/validation.test.ts` 扩充用例（服务名/内网 IP/非法协议/凭据/query/元数据地址）。

**实测证据**：
- UI 提交级校验探针（`def007_ui_probe.json` + `ui_provider_baseurl_def007.png` / `ui_provider_ftp_rejected.png`）：
  - `http://mock-llm:8090/v1` → **无 Base URL 错误**（缺陷场景不再被拒）
  - `ftp://mock-llm:8090/v1` → 拒绝「base_url 必须是 http/https URL」
  - `not a url at all` → 拒绝「base_url 不是合法 URL」
  - `http://192.168.112.55:18090/v1`（内网 IP 回归）→ 接受（与后端口径一致）
- 单测覆盖：vitest 258 passed 含 validation/channelContract 专项。

## DEF-010（P3）1024×768 横向溢出 — 已修复并实测核销

**根因**：全局 min-width 1280 + 主区 flex 子项未设 min-width:0，宽内容撑破布局。

**修复**（commit 6914e96）：`src/styles/index.scss` 最小支持宽度 1280→1024；`src/layouts/ConsoleLayout.vue` 主区 flex `min-width:0` 防宽内容撑破（表格等宽内容在自身滚动容器内消化）。

**实测证据（真实后端渲染页面，CDP 设备度量 + DOM 测量）**：`width_measurements.json`

| 页面@分辨率 | docScrollWidth | docClientWidth | 横向溢出 |
|---|---|---|---|
| channels@1024×768 | 1024 | 1024 | 无 |
| channels@1280×720 | 1280 | 1280 | 无 |
| channels@1440×900 | 1440 | 1440 | 无 |
| providers@1024×768 | 1024 | 1024 | 无 |

截图：`ui_channels_1024x768.png` / `ui_channels_1280x720.png` / `ui_channels_1440x900.png` / `ui_providers_1024x768.png`。1280/1440 无回归。

## 三门禁（最终树 4d3e7c4 顺序亲跑，2026-11-21 07:42 UTC）

| 门禁 | 结果 | 日志 |
|---|---|---|
| build（vue-tsc + vite build） | EXIT=0 | `build_r6.log` |
| vitest | EXIT=0，12 文件 **258 passed** | `vitest_r3.log` |
| lint（eslint） | EXIT=0 | `lint_r2.log` |

汇总：`summary_r3.txt`。全部位于 `docs/evidence/test_r1_frontend/`（18 文件，归档前经敏感值扫描：会话 cookie/口令/主密钥等 9 项敏感值零命中）。

## 提交清单（未 push）

| commit | 内容 |
|---|---|
| 6914e96 | DEF-010 响应式 1024 |
| 79a8a78 | DEF-007/009 URL 策略 + channel settings 契约镜像层 + 漂移护栏 + 契约产物重生成 |
| bc3e5ba | DEF-009 ChannelView 表单/mock 按契约键重写 |
| ac299d9 | DEF-009 类型修复（vue-tsc 3.3.14 误报规避） |
| 4d3e7c4 | DEF-009 测试期望修正（endpoint scheme 后端口径 ws/wss） |
| （本提交） | 修复日志 + R1 实测证据归档 |

## 取证环境与清理（宿主机零残留）

- 环境：隔离 scratch DB @ /var/tmp/fa-r1-evidence（fsguard 通过，随机会话/主密钥），console:8000 + mock-llm:8090 + vite:5173 real 模式（VITE_API_BASE_URL=http://localhost:8000），admin 引导登录后 CDP 注入会话 cookie 取证。
- 清理已执行并复核：3 个取证进程（console/mock-llm/vite，pid 6040/5878/5905）已终止，8000/8090/5173 端口全部释放；`/var/tmp/fa-r1-evidence` 已删除（/var/tmp 无 fa- 残留）；`.env.development.local` 已删除；scratch 内 cookies/env/口令文件已删除；`docker ps -a` 无 fa- 容器（本轮未新建容器/镜像）；未 push。
- 边界遵守：真实企微机器人连线不在开发宿主机执行（lead 指令），由 R2 续接卡 t_6575db74 承接；本轮通道实测仅配置面 CRUD（无 runtime 长连接）。
