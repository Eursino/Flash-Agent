# t_00ba0de4 修复证据 — B1 + 2 MAJOR + 7 MINOR（M-09+Profile FE 批）

基线：frontend main `7669529`。工作目录 `frontend/flash-agent-frontend`。
审查报告：`docs/code_review_report_m09_profile_fe_r1.md`（approved=false）。
验证方式：真浏览器（Browser Use，1440×900）+ 应用内 MSW mock + wire fetch；vitest 全量 + build + lint。
登录：MSW mock 演示会话（经 Vite dev ESM 注入 admin session，未触碰任何真实凭据）。

## 浏览器旅程断言（真浏览器实测）

### 旅程 1 — BLOCKER-1 企微官方网关预填（截图 01）
- 进入「企微 Channel」→ 点「+ 新建 Channel」→ 类型默认 wecom。
- 断言：长连接地址输入框 `value === "wss://openws.work.weixin.qq.com"`（非空官方值，可编辑）。**PASS**
- placeholder = `wss://openws.work.weixin.qq.com（默认官方网关）`；提示「默认预填企业微信官方网关（可编辑）；清空 = 不走长连接（仅出站）。」
- 创建期默认层 ≡ OpenAPI `creation_defaults`（单元护栏 3 例，见 tests/channelContract.test.ts）。

### 旅程 2 — MAJOR-1 白名单 fail-closed 文案（截图 01）
- 新建对话框用户白名单提示：「每行一个 ID（≤128 字符，最多 500 项）；留空 = 未配置（fail-closed）：拒绝全部入站，回复『通道未配置允许用户，请联系管理员』。生产必须显式配置。」**PASS**
- 断言 `failClosedHint=true`、`noOldWording=true`（旧「留空=不限制用户」文案已消失）。
- 页面描述同步：「用户白名单留空 = 未配置（fail-closed）：拒绝全部入站；群白名单留空 = 不限制群。」
- 群白名单保留「留空 = 不限制群（后端契约语义）」（allowed_groups 与 allowed_users 语义不同，未误改）。

### 旅程 3 — MAJOR-2 策略层优先级生效（截图 02）
- 浏览器 db 注入场景：runtime `rt-maj2` + 两份 runtime 模板 `runtime-config`（先入数组，字典序在策略后）与 `runner-policy`，各一份已发布版本。
  - runtime-config body：`runner.timeout_seconds=999`、`provider.temperature=0.9`
  - runner-policy body：`runner.timeout_seconds=42`、`provider.temperature=0.5`
- wire `GET /api/v1/runtimes/rt-maj2/config:effective`（200）：
  - `body.runner.timeout_seconds === 42`（策略胜，非 runtime-config 999）**PASS**
  - `body.provider.temperature === 0.9`（策略只对 runner 段有权威，provider 继续继承 runtime-config，0.5 被裁剪）**PASS**
  - `layers` 末层 `name === "runner-policy"`；层序 `[公司默认配置, runtime-config, runner-policy]` **PASS**
- UI「Flash Runner 策略」选 rt-maj2：超时时间（秒）= **42**，来源「Runtime 覆盖 · runner-policy v1」；继承链「公司默认 · 公司默认配置 v2 → Runtime 覆盖 · runtime-config v1 → Runtime 覆盖 · runner-policy v1」；其余字段（执行模式/最大模型调用次数等）继承公司默认。**PASS**
- 对照（vitest）：无策略 runtime 的 timeout 仍为 runtime-config 999，证明 42 非硬编码。

## 三门禁（纯状态实跑）
- `npm run test`（vitest run）：**28 文件 / 514 过 / 0 失败**（基线 507 + 新增 7：M2 效果 4 + B1 创建期默认层 3）。rc=0。
  - 注：日志中 `ECONNREFUSED 127.0.0.1:3000` 为既有 jsdom XHR 噪声，非测试失败（全部 514 通过）。
- `npm run build`（vue-tsc --noEmit && vite build）：**rc=0**（chunk size 警告为 element-plus 既有，非错误）。
- `npm run lint`（eslint .）：**rc=0，零警告**（N-5 的 RunnerPolicyView 457/464 multiline 警告已 eslint --fix 清除）。

## 7 MINOR 处置
- N-1 testTimeoutClamped 改用提交瞬间快照 lastTestFormTimeout（切 runtime 重置）。
- N-2 「三级继承」→「三层覆盖（公司默认 → 分组模板 → Runtime 覆盖）+ 内置默认兜底」（页描/卡片标题/头注释/SOURCE_LABEL 注释；浏览器已确认）。
- N-3 profileInline 码点计数 codePointLength / 按码点截断 sliceCodePoints（不切开代理对，与 Python len()/s[:n] 同口径）。
- N-4 ProfileInlineError interface → class extends Error（7 处 throw 改 new；status/code/details 形状不变）。
- N-5 eslint --fix 清除 4 警告，全量 lint 零警告。
- N-6 initForm 草稿未命中前 100 版本时 ElMessage.warning 显式告警。
- N-7 契约快照纳入 FE 仓库 tests/contract-snapshot/{openapi.json,config_schema.py}（逐字节 md5 一致：openapi d41cbdc5…、config_schema a533c95d…），护栏改读仓库内快照，消除跨仓库可变依赖。

## 截图
- 01_channel_create_prefill_failclosed.png — 新建对话框：官方网关预填 + fail-closed 文案。
- 02_runner_policy_precedence.png — Runner 策略：超时 42 来源 runner-policy，继承链策略置末。