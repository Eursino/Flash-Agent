# FlashAgent 前端 · DEF-017 配置闭环可用性快审 R1

- 审查人：frontend_reviewer（独立会话；浏览器真走 + 真实后端 + 生产构建）
- 审查时间：2026-11-22（UTC）
- 审查对象：`frontend/flash-agent-frontend`，基线 `3bc6d94` 之后 → HEAD `cee9037`（代码 HEAD `69dc25d`，后 4 个 commit 为 docs/evidence）
  - `e7eaff5` 契约再生成（83 paths/111 routes）+ 模板 CRUD API + configSchema 镜像
  - `1369e87` 模板管理 UI + ConfigBodyEditor + Runtime「去配置」+ mock 镜像
  - `7d8c629` 18 视图级用例
  - `69dc25d` DiffOut.changes 扁平 dict 镜像
- 工作树：干净；本卡只读代码，未改业务代码（仅新增本报告与审查截图）

## 1. 结论

**approved = false**

| 级别 | 数量 | 说明 |
| --- | --- | --- |
| BLOCKER | 1 | 新库首次打开 Runtime「配置」tab → `config:effective` 500「数据库错误」，生效配置核验不可用（重试才恢复） |
| MAJOR | 1 | 作用域预筛为 0 模板时点「新建配置版本」→ 静默绑定作用域外的 company-default 模板 |
| MINOR | 5 | 版本表不随预筛、mock 排序/参数偏差、错误路径丢 request_id、资源加载失败静默 |
| INFO | 4 | 环境工件与措辞 |

**旅程判定**：建模板（runtime 作用域 + 插入 Provider/Profile）→ 建版本 → 校验 → 发布 **四步全部真实可用**；第五步「Runtime 详情生效核验」**首次访问即 500**，刷新/重试后正确（证据见 §4）。因此「用户可在浏览器独立完成 runtime 配置」在生产新库上**不成立为首次即通**，需修复后再交付。

## 2. 独立验证方法（不采信实现方自报）

| # | 验证 | 方式 | 结果 |
| --- | --- | --- | --- |
| A | 真实环境 | 后端 `127.0.0.1:18099`：alembic 0001→0006 + bootstrap，全新 SQLite；前端 `npm run build` 生产包，自建同源静态服务器 `127.0.0.1:4173` 反代 `/api`（无 CORS 干扰） | 全部种子（Provider 预设/密钥/Profile/Runtime/Channel）走真实 API |
| B | 浏览器完整旅程 | Chrome 真实操作：Runtime 详情 → 配置 tab → 去配置 → 建模板 → 插入 Provider/Profile → 建版本 → 校验 → 发布 → Runtime 生效核验 → 二次「去配置」 | 见 §3、§4；截图 01–13 |
| C | 模板 CRUD 全路径 | UI 亲走：创建 / 列表 / 编辑改 scope（409）/ 删除被引用（409）/ 删除未引用（204 成功） | 全部如实展示，逐字见 §4 |
| D | 契约 | 解析项目级 `docs/contracts/openapi.json`；对照 `contract-routes.ts`、mock 路由；重跑 `generate:api-types` + `generate:contract` | **83 paths / 111 path+method**；config 相关 12 path 全部在 routes 与 mock；生成器重跑 `git diff` 为空 |
| E | 三门禁亲跑 | `npm run build` / `npx vitest run` / `npx eslint .`（输出重定向只读 tail） | build EXIT=0（16.84s）；vitest **419 passed / 20 files**；eslint EXIT=0 零 finding |
| F | 生产无 MSW | 检查 `dist`：`mockServiceWorker.js` 不存在，`grep setupWorker/msw` 零命中；`dist/build-meta.json` = `commit cee903703a21…`、`branch main`、`dirty false` | 通过 |
| G | 首访 500 可控复现 | 新库 + 新 Runtime，**并发**发起 `config:diff` 与 `config:effective`（与 `RuntimeDetailView.onTabChange` 完全同序） | `FIRST_HIT diff=200 effective=500`；随后串行重试 200/200（§5 BLOCKER） |
| H | 既有功能冒烟 | `/channels/{id}/approvals`、`/secrets` 真实后端打开 | 均正常挂载；审批页 0 条 + `CHANNEL_RUNTIME_OFFLINE`（Runtime 未注册的环境工件）；密钥页 1 条、引用数 1 |

## 3. 核销表（DEF-017 前端声明）

| # | 核验点 | 期望 | 实测 | 判定 |
| --- | --- | --- | --- | --- |
| 1 | 模板管理 UI：列表/创建/编辑/删除 | 全路径可用 | 真实创建 2 个模板；编辑对话框回填 body（列表 `ConfigTemplateOut` 含 body，未丢内容）；删除 spare → toast「模板已删除」、列表 2→1 | 核销 |
| 2 | 作用域选择器 | runtime/global/group，作用域对象必选 | 新建时按预筛预选 `Runtime（runtime）+ def017-review-runtime`；切 global 后 `scope_id` 归零 | 核销 |
| 3 | 409 TEMPLATE_SCOPE_LOCKED 如实展示 | 后端文案 + 已发布版本清单 | MessageBox「作用域已锁定（409）」+「已发布版本：v1」+ 处理建议，逐字含后端 message | 核销 |
| 4 | 409 TEMPLATE_IN_USE 如实展示 | 引用版本清单 | 对话框列出 `27311dde-… / v1 / 已发布`，title「模板不可删除（409 TEMPLATE_IN_USE）」 | 核销 |
| 5 | 版本创建 schema 引导 + 示例 | 五键说明、channels 明示、示例插入 | 编辑器顶部两条 alert（additionalProperties:false 五键 / channels 自动下发不生效）；示例段一键插入可用 | 核销 |
| 6 | 从 Provider 资源插入 | provider 段含真实映射 | 插入后 body：`base_url/model/vendor/api_key_ref/temperature/max_tokens/stream/extra_params`，`api_key_ref=19662eb3-…` 与预设一致 | 核销 |
| 7 | 从 Profile 插入 | 不插假键，如实说明 + 复制/跳转 | 显示「Profile…不属于配置 body（schema 无 profile 键，插入会被后端拒绝）」+ profile_id + 「复制 profile_id」「去 Profile 编辑器」 | 核销 |
| 8 | 校验 → 发布 | 校验通过置 validated；发布影响 Runtime 并置 desired | 校验对话框「校验通过…可以发布」；发布结果「影响 1 个 Runtime」；API 复核 `desired_version_id=27311dde-…` = 该版本 id | 核销 |
| 9 | Runtime 详情 diff 扁平 dict | `changes={path:{before,after}}` 正确渲染，不再「无差异」 | 5 条新增（channels/provider/runner/schema_version/tools），provider 含 api_key_ref 与 extra_params | 核销 |
| 10 | 三级继承生效配置 | 层列表 + 合并 body + SHA | layers：公司默认 `company-default v1` + Runtime 覆盖 `def017-rev-template v1`；SHA-256 `efc18a9d9e02…`；生效 body 含发布内容 | 核销（**首次访问 500，重试后**） |
| 11 | channels 自动下发 | 按 Runtime 归属注入，模板不手填 | 模板 body 无 channels；生效配置 `channels=[{id:893b4787…, name:def017-review-channel, channel_type:web, enabled:true}]` | 核销 |
| 12 | 「去配置」预筛跳转 | `?scope_type=runtime&scope_id=…`，横幅 + 模板筛选预选 + 列表过滤 | URL 正确；横幅「已预筛 Runtime…」；模板筛选器 = `def017-rev-template`；模板列表 1 条（company-default 被过滤） | 核销 |
| 13 | DiffOut 镜像后端 `_flat_diff` | 单测 + 旅程实证 | `utils/diff.flatDiffChanges` 与后端逐条同形；真实浏览器 5 条 added | 核销 |
| 14 | 契约 83 paths / mock 一致 | 83 paths / 111 routes；config 路由全在 mock | 契约复核 83/111；`/config-templates` 5 方法、`/config-versions/{id}` PATCH、validate/publish/diff、config:diff/effective 全部在 mock 与 routes；生成器重跑零 diff | 核销（见 M-2/M-3 的 mock 语义偏差） |
| 15 | vitest 419 | 20 文件 419 全过 | 20 files / 419 passed / 0 failed，EXIT=0 | 核销 |
| 16 | 生产无 MSW | dist 无 MSW | dist 仅 assets/build-meta/index；无 mockServiceWorker.js；无 msw 字符串 | 核销 |
| 17 | 审批 / 密钥不回归 | 页面可用 | 审批页正常（0 pending + 环境工件提示）；密钥页 1 条、引用数 1 | 核销 |

## 4. 实测摘录（逐字）

### 4.1 首访 Runtime 配置 tab（新库）
```
数据库错误（request_id: e89bc7858ed94d3c9dfc1b38fb71e038）
三级继承有效配置
有效配置加载失败或暂无数据
```
同一次访问中 `config:diff` 200（左 none → 右 1155358a-643…），仅 `config:effective` 500。

### 4.2 受控复现（新库 + 新 Runtime，并发两条 GET）
```
FIRST_HIT diff= 200 effective= 500
{"error":{"code":"INTERNAL_ERROR","message":"数据库错误"},"request_id":"bb7252cd83054462af2a46138058dbfb"}
RETRY: diff 200 / effective 200
server.log: database error path=.../config:effective error=IntegrityError
```
`RuntimeDetailView.vue:107-110` 的 `onTabChange` 同时 `void loadDiff(); void loadEffective()`；两个 GET 都会经 `runtime_layers → ensure_company_default` 懒创建公司默认模板/版本（写操作），并发首访时后者 `IntegrityError`。

### 4.3 发布 / 生效核验
```
发布结果（PublishOut）: 版本 v1 已发布，影响 1 个 Runtime
runtime.desired_version_id = 27311dde-5faa-419f-847c-c29225bd5ee5  (= v1)
继承层: 公司默认 company-default v1 | Runtime 覆盖 def017-rev-template v1 (94df4664-…)
生效配置 SHA-256: efc18a9d9e02…
provider.api_key_ref = 19662eb3-230b-4063-87a3-7233806ce6ea
channels = [{"id":"893b4787-…","name":"def017-review-channel","channel_type":"web","enabled":true,"settings":{}}]
```

### 4.4 409 文案
```
作用域已锁定（409）
模板已有已发布版本，不能改作用域；请新建目标作用域的模板并发布新版本 已发布版本：v1 如需调整作用域，请在目标作用域新建模板。
```
```
模板不可删除（409 TEMPLATE_IN_USE）
模板「def017-rev-template」仍被配置版本引用，不能删除（版本是配置审计链，不允许删除）；如需停用请改用其他模板并停止发布。
版本 ID 27311dde-5faa-419f-847c-c29225bd5ee5 / v1 / 已发布
```

## 5. 新发现问题

### 🔴 BLOCKER

**B-1｜新库首次打开 Runtime「配置」tab，生效配置 500「数据库错误」（可 100% 复现）**
- 位置：`src/views/RuntimeDetailView.vue:106-111`（`onTabChange` 并发 `loadDiff()` + `loadEffective()`）；触发后端 `GET /runtimes/{id}/config:effective` 与 `config:diff` 并发懒初始化公司默认配置。
- 描述：两条 GET 都走 `runtime_layers(..., ensure_defaults=True)`，首次调用会 `ensure_company_default()` 写库（模板+版本+发布+assignment）。并发时一条成功、另一条 `IntegrityError` 被统一错误处理映射为 500「数据库错误」。实测 diff 200 / effective 500，重试即 200；实现方 DEF-017 日志里也记录过该错误但按「未复现」放过（`docs/repair_log_frontend_20261122_def017.md` §2 末）。
- 影响：**验收核心**——真实用户第一次进入 Runtime 配置 tab 就看不到「三级继承有效配置」，只看到红色「数据库错误」；生效核验检查点首次 FAIL。新安装/新 Runtime 必现（非偶发）。
- 修复建议（前端最小改动）：`onTabChange` 串行化——`await loadDiff(); await loadEffective()`（或 effective 先于 diff），避免两条懒初始化并发；同时在 `loadEffective` 失败时提供显式「重试」按钮而非只显示空态。后端建议同时把 `ensure_company_default` 做成幂等 upsert（根治），但本卡可先由前端解除并发。
- 证据：`01_runtime_config_first_hit_integrity_error.png`；`server.log` request_id `e89bc785…`；受控复现 `bb7252cd…`（§4.2）。

### 🟡 MAJOR

**M-1｜预筛作用域下模板数为 0 时，「新建配置版本」静默绑定作用域外模板**
- 位置：`src/views/ConfigPublishView.vue:278-286`（`openCreate`：`createForm.template_id = visibleTemplates[0]?.id ?? templates.value[0]?.id ?? ''`）。
- 描述：从 Runtime「去配置」进入时 `scopeFilter` 生效、`visibleTemplates` 可能为 0（新库/新 Runtime 的常态）。此时点「新建配置版本」，`template_id` 回退到**全局** `company-default`，而模板下拉的 options 只渲染 `visibleTemplates`（空）——界面显示空白模板选择器，用户无法更改，提交后会在未察觉的情况下创建 **global 作用域**的版本。
- 影响：用户以为在配置本 Runtime，实际改的是全局默认模板链；作用域语义被破坏，且无任何提示（横幅仍写「已预筛 Runtime…」）。
- 修复建议：无可见模板时不要回退到 `templates[0]`；`openCreate` 在 `visibleTemplates.length===0` 时提示「请先在该作用域新建模板」并关闭/禁用提交；下拉 options 至少使用与 `template_id` 同源的集合，禁止模型值不在 options 中。
- 证据：首访 `去配置` 后模板数 0，点「新建配置版本」出现的对话框：模板选择器空白但「创建草稿」可点（本次旅程改走「新建模板」规避）。

### 🟢 MINOR

**m-1｜作用域预筛只过滤模板表，版本表仍显示全局 company-default 版本**
- 位置：`ConfigPublishView.vue:106-112`（`visibleTemplates`）与 `:56-66`（`visibleVersions` 仅按状态过滤）。
- 影响：横幅声明「已预筛…模板」，下方版本表却出现全局 v1，用户可能误判作用域；无功能错误。
- 建议：版本表按 `visibleTemplates` 的模板 id 过滤，或在横幅/表头注明「版本表不随预筛过滤」。

**m-2｜mock 模板列表默认按 name 排序，后端按 created_at 升序且无 sort 参数**
- 位置：`src/mocks/handlers/config.ts:297-306`（`defaultSort: 'name'`）vs 后端 `list_templates` `order_by(ConfigTemplate.created_at)`。
- 影响：>20 条模板时 demo 与真实后端分页内容不同；演示排序与生产不一致。
- 建议：mock 默认排序改 `created_at`，或契约补 sort 参数后再实现。

**m-3｜`configApi.templates.list` 暴露契约外 `scope_type` 参数**
- 位置：`src/api/modules/config.ts:21-22`；mock 会按其过滤（`config.ts:299`），真实后端忽略未知 query（FastAPI）→ 同请求两端结果不同。
- 影响：当前视图未使用该参数（无实际故障），但后续若有人使用会得到「mock 有过滤、生产全量」的静默差异。
- 建议：删除该参数或契约补齐；mock 不实现契约外行为。

**m-4｜模板错误分支丢失 request_id**
- 位置：`ConfigPublishView.vue:152-164`（`showTplApiError` 非 SCOPE_LOCKED 走 `e.message`）。
- 影响：409/400 报障时无 request_id 关联；文案本身正确。建议 `e.userMessage`。

**m-5｜资源插入下拉加载失败被静默吞掉**
- 位置：`src/components/ConfigBodyEditor.vue:85-94`（两处 `catch { presets/profile = [] }`）。
- 影响：拉取失败与「确实没有预设」在 UI 上不可区分（只显示空下拉），用户无法自助排查；建议空态区分并给重试。
- 备注：本卡首访曾出现一次下拉为空，刷新后正常，未稳定复现；但静默 catch 使该类失败不可观测，属真实风险。

### ℹ️ INFO

- **I-1**：生效区空态文案「有效配置加载失败或暂无数据」把「失败」与「空」混在一句，B-1 场景下用户只能靠顶部 toast 知道是数据库错误；建议拆分失败/空态。
- **I-2**：本卡 Runtime 为 `pending`（无 Runtime 进程注册），`applied_version_id=null`，故 diff 左值为 none、`applied 为空` 属环境工件，非缺陷。
- **I-3**：审批页 `CHANNEL_RUNTIME_OFFLINE` 同理（Runtime 控制连接未建立），页面如实展示 + 重试按钮，非回归。
- **I-4**：首访时模板下拉为空的现象与 m-5 静默 catch 相符，但因未稳定复现，不作为独立缺陷计数；B-1 修复时一并加错误态可观测性即可。

## 6. 亮点

- **schema 引导是「可执行文档」**：五键白名单、channels 不生效、Provider 真实字段映射、Profile「不能插假键」都在 UI 明示，并在真实后端逐条验证成功——这是「此前完全配不动」转成「可配」的关键。
- **409 全部按后端语义如实展示**：作用域锁定带已发布版本清单、删除带引用版本清单，且 mock 与后端同源实现，没有「先说能删再 409」的分歧。
- **契约/生成物可复现**：83 paths/111 routes，`contract-routes.ts` 与 mock 均覆盖全部 config 端点；生成器重跑零 diff。
- **DiffOut 扁平形状修正到位**：真实旅程 5 条 added 正确渲染（含 channels 自动下发与 api_key_ref），不再误报「无差异」。
- **发布目标推导与后端一致**：runtime 作用域 → 1 个 Runtime，`desired_version_id` 精确指向新版本。

## 7. 证据清单

`frontend/flash-agent-frontend/docs/evidence/def017_fe_review_r1/`：
- `01_runtime_config_first_hit_integrity_error.png`（B-1，新库首访 500）
- `02_template_create_provider_profile_insert.png`（Provider 插入 api_key_ref + Profile 如实说明）
- `03_template_created_list.png`、`04_version_create_prefilled.png`、`05_version_validated.png`、`06_version_published.png`
- `07_template_list_published.png`、`08_runtime_diff_flat_changes.png`、`09_runtime_effective_layers_channels.png`
- `10_goto_config_prefilter_published.png`、`11_scope_locked_409.png`、`12_template_in_use_409.png`、`13_template_delete_success.png`
- `14_regression_secrets.png`
- `gate_build.txt` / `gate_vitest.txt` / `gate_lint.txt`（本卡亲跑输出）

## 8. 环境与清理

- 后端 `127.0.0.1:18099`（独立 SQLite：`scratch/def017rev/console.db`，bootstrap admin）；前端生产 `dist` 由自建同源服务器 `127.0.0.1:4173` 提供并反代 `/api`。
- 全程未 push；未改业务代码；未使用容器。
- 收尾：终止 18099/4173 进程，删除临时库与 scratch 目录（见任务完成记录）。
