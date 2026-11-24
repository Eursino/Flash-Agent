# FlashAgent 使用操作手册 v1.0

| 文档编号 | FA-UM-001 |
|---|---|
| 版本 | 1.0 |
| 日期 | 2026-11-24 |
| 适用对象 | 系统管理员、运行时管理员、配置编辑者、测试人员、审计员、观察者 |
| 适用系统 | FlashAgent Console（Web 管理控制台）v1.0 |

**配套文档**

- 部署与接入：`docs/FlashAgent_Deployment_Guide_v1.0.tar.gz`（内含 `deployment/00_overview.md` ～ `10_security_checklist.md`，本手册不重复部署步骤，仅引用）。
- 需求基线：`docs/FlashAgent_Requirements_v1.0.md`（FA-PRD-SRS-001）。注意：需求文档自述为「拟实现方案」，本手册一律以**已交付并通过验收的真实 UI 与后端行为**为准。

**截图与脱敏约定**

- 全部截图来自真实测试环境（`http://192.168.112.55`）的验收证据（`docs/evidence/test_r4/`、`docs/evidence/test_r5/`、`docs/evidence/def017_fe/` 及前端仓库 `docs/evidence/r4_fe/`、`def017_fe*/`），已复制到 `docs/manual_assets/` 并以相对路径引用；少量缺失界面（登录页、概览、Provider、Profile）为编写本手册时在同一环境只读补拍。
- 密钥值、口令、Token 等敏感值一律以 `[REDACTED]` 表示；截图中如出现 Bot ID 等身份标识，均为测试环境占位示例，不代表生产身份。
- 按钮名、字段名、提示文案均与真实 UI **逐字一致**（以「」标注），可照做。

---

## 目录

1. [快速入门](#1-快速入门)
2. [Runtime 管理](#2-runtime-管理)
3. [配置中心（重点）](#3-配置中心重点)
4. [Provider 与密钥](#4-provider-与密钥)
5. [企微 Channel](#5-企微-channel)
6. [写审批](#6-写审批)
7. [测试中心](#7-测试中心)
8. [运维操作](#8-运维操作)
9. [Profile 编辑器](#9-profile-编辑器)
10. [常见问题 FAQ](#10-常见问题-faq)
11. [附录](#11-附录)

---

## 1. 快速入门

### 1.1 登录

1. 浏览器打开 Console 地址（测试环境为 `http://192.168.112.55`，生产地址由部署方提供）。未登录时自动跳转到登录页。
2. 输入「用户名」「密码」，点击「登录」。

![登录页](manual_assets/login.png)

3. 登录成功后进入「工作台概览」。页面底部提示：**会话有效期 12 小时；退出或过期后需重新登录。**
4. 右上角显示当前账号与角色徽章（如「系统管理员」）。点击账号下拉菜单可「修改密码」「退出登录」（退出前会弹出「确认退出当前会话？」确认框）。

> **注意**：「修改密码」对话框当前显示「后端能力未就绪：暂无自助修改密码端点。请联系系统管理员在「用户与角色」中重置口令。」——即**自助改密暂不可用**，需管理员在「用户与角色」页重置（见 1.2 与 FAQ）。

### 1.2 账号与角色（RBAC）

FlashAgent 实际实现为 **6 个全局角色**（需求 §3.1，后端 `shared/protocols/roles.py` 同源）：

| 角色码 | 显示名 | 可执行操作（需求基线） |
|---|---|---|
| `system_admin` | 系统管理员 | 用户/角色管理、密钥策略、全局配置、全部运行时与 Node 操作 |
| `runtime_admin` | 运行时管理员 | 指定分组运行时配置、发布、重启、测试；不可管理全局用户 |
| `config_editor` | 配置编辑者 | 编辑草稿、测试连接、申请发布；不可单独执行生产容器重建 |
| `tester` | 测试人员 | 执行沙箱测试、查看测试结果、导出不含密钥的报告 |
| `auditor` | 审计员 | 查看审计、配置差异、操作历史；无修改权限 |
| `viewer` | 观察者 | 查看授权分组的运行状态和脱敏指标 |

权限使用须知（均为真实 UI 行为）：

- **前端菜单/按钮只是展示层控制，服务端才是权限权威**。看不到按钮不代表能绕过接口；越权请求会被服务端拒绝（403）。
- 「用户与角色」页（系统管理 → 用户与角色）可「新建用户」：用户名（至少 3 个字符）、姓名、初始口令（至少 12 个字符）、全局角色（可多选）。行操作含「编辑」「重置口令」（留空则不修改；至少 12 个字符）与启用/停用。
- **当前限制（页面原文如实展示）**：
  - 「用户列表不返回角色绑定（UserOut 无 roles/grants 字段）；当前页本地过滤用户名/状态。角色绑定仅本人 /auth/me 可见。」
  - 「作用域角色绑定管理：后端能力未就绪（无 /users/{id}/grants 端点）。」——即按 Runtime/分组授权（scope）暂不能在 UI 管理，角色为全局生效。
  - 编辑用户时角色不可改：「角色绑定编辑：后端能力未就绪（UserPatch 无 roles 字段，无 grants 管理端点）。如需调整角色，请联系后端对齐后操作。」

### 1.3 导航总览

左侧菜单共 6 个入口（分组可展开），与真实部署逐字一致：

| 菜单 | 子项 | 用途 |
|---|---|---|
| 工作台概览 | — | Runtime/Node/操作/版本统计聚合（见 FAQ：非实时推送） |
| 运行时管理 | Runtime 列表 / Runtime 分组 / Node / Supervisor | Runtime 注册、状态、详情；分组；Node 登记 |
| 配置中心 | 模型 Provider / Profile / SOUL / Skill / MCP 管理 / 企微 Channel / Session / Memory / Flash Runner 策略 / 配置发布中心 | 预设与文档管理、渠道登记、**配置模板/版本/发布**（第 3 章） |
| 测试中心 | Agent 测试（L1～L5） | 分级测试（第 7 章） |
| 运维中心 | 运维操作中心 / 指标与日志 | 操作 Job 列表与详情、指标日志 |
| 系统管理 | 用户与角色 / 密钥管理 / 审计与备份 | 账号、Secret、审计事件与备份 |

![工作台概览（含完整侧边导航）](manual_assets/overview.png)

![配置中心菜单展开](manual_assets/nav_config_menu.png)

> **写审批入口不在主菜单**：在「企微 Channel」列表的行操作中点「审批」进入对应通道的「写操作审批」页（第 6 章）。

### 1.4 五分钟上手路径

前置：部署方已按部署指南完成 Console / Node Supervisor 部署，且至少一个 Node 在线（部署指南 `04_node_supervisor.md`、`06_registration_walkthrough.md`）。

| 步骤 | 做什么 | 详见 |
|---|---|---|
| ① 建 Runtime | 运行时管理 → Runtime 列表 → 「注册 Runtime」：选在线 Node、填名称 → 保存一次性 Token → 在目标主机接入 → 检测上线 | 第 2 章 |
| ② 配 Provider | 配置中心 → 模型 Provider → 「新建 Provider」：填 Base URL/模型 ID，API Key 用 Secret 引用（先在第 4 章建 Secret） | 第 4 章 |
| ③ 发布配置 | 配置中心 → 配置发布中心：建模板（选作用域）→ 建版本（引导插入 Provider 段）→ 「校验」→ 「发布」→ 等待「已应用」 | 第 3 章 |
| ④ 建 Channel | 配置中心 → 企微 Channel → 「新建 Channel」：Bot ID / Bot Secret 引用 / 归属 Runtime；渠道随生效配置自动下发 | 第 5 章 |
| ⑤ 发消息验证 | 在企业微信向机器人发消息 → 收到「已收到，正在处理」回执；写操作进入「写审批」→ 批准后执行并回执 | 第 5、6 章 |
| ⑥（可选）跑测试 | 测试中心 → 「发起测试」：L1 健康 → L2 Provider → L3 MCP → L4 Agent E2E | 第 7 章 |

> 测试环境验收（R5）实测：渠道长连接下发约 12 秒收敛；L1～L4 全部通过。测试环境模型为 mock-llm（见附录 A），时延数字不代表真实模型性能。

---

## 2. Runtime 管理

### 2.1 Runtime 列表与状态含义

入口：运行时管理 → Runtime 列表。页头按钮「注册 Runtime」；勾选多行后可「批量重启（n）」；行操作「详情」「重启」「重建」。

![Runtime 列表](manual_assets/runtime_list.png)

状态标签（与后端状态机同源）：

| 状态码 | 显示 | 含义 |
|---|---|---|
| `pending` | 待注册 | 已创建但尚未用 Token 接入，等待部署 |
| `online` | 在线 | 心跳正常，可接收配置与任务 |
| `degraded` | 降级 | 心跳异常或部分能力不可用 |
| `offline` | 离线 | 心跳超时 |
| `revoked` | 已注销 | 凭证已吊销 |

列表支持按名称/状态查询（「查询」按钮）。点击名称或「详情」进入详情页。

### 2.2 注册 Runtime（三步向导）

入口：Runtime 列表 → 「注册 Runtime」。页面说明：「创建 Runtime → 获取一次性注册凭证 → 在目标 Node 部署并检测上线」。向导三步：「基本信息」「注册凭证」「检测上线」。

**第 1 步 基本信息**

- 「目标 Node」：下拉「选择在线 Node」（显示 Node 名称与主机标签）。若无在线 Node，页面提示「暂无在线 Node，请先在 Node 管理页登记并上线节点。」
- 「Runtime 名称」：1～100 字，组内不重复。
- 「资源组」：可多选。

**第 2 步 注册凭证**

提交后弹出「一次性注册凭证」对话框：

- 警告条：**「Token 仅显示这一次」**——「关闭本对话框后，控制台与任何接口都不会再返回该 Token。请立即复制并妥善保存；凭证 ×× 后过期（过期时间）」（默认有效期 1 小时，以对话框实时倒计时为准）。
- 「注册 Token」：点「复制」保存 `[REDACTED]`。
- 「注册目标（后端未返回部署命令：请使用 Token 在目标主机完成接入，命令格式见部署文档）」：显示 `Runtime · <目标 ID>`，可「复制目标 ID」。
- 勾选「我已将 Token 与注册目标信息保存到安全位置」后，才能点「我已保存，关闭」。

> 接入命令不在 Console UI 中生成（后端契约不返回部署命令）。请持 Token 按部署指南 `06_registration_walkthrough.md` 在目标主机完成 Runtime 容器接入。向导未结束时可点「重新打开凭证窗口」再次查看；**过期后无法找回，需重新发起注册**。

**第 3 步 检测上线**

- 页面说明：「凭证对话框已弹出。Token 仅显示一次，关闭后无法再次查看；请复制后在目标 Node 执行部署命令。」
- 自动检测：每 3 秒一次、最多 40 次（约 2 分钟），显示「检测中…（n/40）」；也可点「立即检测」。
- 成功提示「Runtime 已上线」；超时提示「2 分钟内未检测到上线，可稍后在列表页查看状态」。

### 2.3 Runtime 详情页

详情页三个 tab：「概览」「配置」「最近操作」。页头操作按钮：「重启 Runtime」「重建 Runtime」（高风险确认见第 8 章）。

![Runtime 详情 · 概览](manual_assets/runtime_detail.png)

- **概览**：状态、所属 Node、所属分组、在途任务数、最近心跳、期望版本 / 已应用版本、有效配置 SHA-256、更新时间等。
- **配置**：期望/已应用对账与字段级差异（字段路径 / 期望值 / 已应用值 / 生效值 / 继承层），以及三级继承的有效配置明细。页内提供「去配置」按钮，直达配置发布中心并预筛本 Runtime 作用域（见 3.9）。

![Runtime 详情 · 配置 tab](manual_assets/runtime_config_tab.png)
![Runtime 详情 · 有效配置](manual_assets/runtime_config_effective.png)

- **最近操作**：该 Runtime 的操作 Job 历史（类型/状态/阶段/发起人/创建时间），可跳转运维中心查看详情。

### 2.4 重建入口

Runtime 列表行操作「重建」与详情页「重建 Runtime」均可发起容器重建（保留数据卷、失败自动回滚原容器）。**当前测试环境 Node Docker API（TLS）未启用，重建提交后会被拒绝执行——属预期行为**，详见第 8 章与 FAQ。

![Runtime 列表 · 重建入口](manual_assets/runtime_list_recreate_entry.png)
![Runtime 详情 · 重建入口](manual_assets/runtime_detail_recreate_entry.png)

---

## 3. 配置中心（重点）

入口：配置中心 → 配置发布中心。页面分两块：上方「配置模板」卡（模板是版本的载体，**配置版本必须基于模板创建**），下方配置版本列表（行操作：编辑/校验/对比/发布/回滚/删除等，随状态与权限变化）。

![配置发布中心](manual_assets/config_publish_center.png)

**核心概念**

- **模板（template）**：定义作用域（global / runtime_group / runtime）与初始 body。
- **版本（version）**：基于模板创建的配置 JSON，生命周期：`draft 草稿 → validated 已校验 → published 已发布 → applying 应用中 → applied 已应用`；异常分支 `failed 应用失败`、`rolled_back 已回滚`、`retired 已停用`。
- **发布 ≠ 立即生效**：发布把版本设为期望配置（desired），实际下发经 reconcile 通道收敛到 Runtime（见 3.7 与 FAQ）。
- **配置 body 结构**：顶层仅允许 `schema_version / runner / provider / profile / tools / channels` 六个键；`schema_version` 固定「1.0」，`runner` 为必填段。`preset_ref / profile_ref / context_budget / container` 等旧键**不是合法配置**，后端会拒绝。
- **profile 绑定（发布期内联生效）**：`profile` 为可选段，引用形态 `{ "profile_id": "prof-xxx" }` 或 `{ "slug": "…" }`。**发布配置版本时**，Console 把该 Profile **已发布**的 SOUL/AGENTS/Skills 内联进版本快照的 `body.profile`（manifest 逐条记 `kind/path/version/sha256`），随配置下发注入对话的 system_prompt；**回滚配置版本即回滚 Profile**。内联内容由发布期自动生成，不接受手写 documents/manifest；未发布制品、手写内联、拼装超 65536 字符都会被拒绝（见 3.4/3.6 与 9.3）。
- **channels 自动下发**：生效配置按 Runtime 归属自动下发已登记渠道；未登记渠道时 `channels` 键会被剔除，**手填内容不生效**。渠道请到「企微 Channel」登记并绑定 Runtime（第 5 章）。

### 3.1 第 1 步：新建模板（选作用域）

点「新建模板」，弹出「新建配置模板」对话框：

![新建模板对话框](manual_assets/new_template_dialog.png)

- 「模板名称」（必填）：1~128 字符；同名称+同作用域唯一。
- 「作用域」（必填）三选一：

| 选项 | 含义 | 选择建议 |
|---|---|---|
| 全局（global） | 对所有 Runtime 生效的默认层 | 公司级默认配置（如统一 runner 策略）；谨慎修改，影响面最大 |
| Runtime 组（runtime_group） | 对选定分组内 Runtime 生效 | 按业务/环境分组差异化配置；需再选「选择 Runtime 组」 |
| Runtime（runtime） | 仅对选定单个 Runtime 生效 | 单实例特化（如某台机器换 Provider）；需再选「选择 Runtime」 |

![作用域选择 Runtime](manual_assets/template_scope_runtime.png)

- 「模板 body」：引导编辑器（见 3.2）。
- 点「创建模板」保存。

![模板已创建](manual_assets/template_created.png)

> **作用域变更策略**（编辑模板时页面原文）：「模板已有 published 版本时改作用域会被拒绝（409 TEMPLATE_SCOPE_LOCKED）；仅 draft/validated 时允许。已发布模板如需换作用域，请在目标作用域新建模板。」
> **模板删除保护**：模板被版本引用时删除会弹「模板不可删除（409 TEMPLATE_IN_USE）」对话框，需先处理引用版本。

### 3.2 引导编辑器（模板与版本共用）

body 编辑区上方有两条固定提示（逐字）：

1. 「body 顶层仅允许 schema_version / runner / provider / profile / tools / channels 六个键（additionalProperties:false）；schema_version 固定 「1.0」，runner 为必填段。preset_ref / profile_ref / context_budget / container 等旧键不是合法配置，后端会拒绝。」
2. 「channels 无需手填：生效配置按 Runtime 归属自动下发已登记渠道（effective_config_detail）；未登记渠道时 channels 键会被剔除，手填内容不生效。请到「渠道管理」登记渠道并绑定 Runtime。」

两个折叠面板提供引导插入：

**① body schema 说明与示例片段（点击展开，可一键插入）**：每个示例段旁有「插入此示例段」按钮，点击后提示「示例段已插入，可按需修改」。若当前 JSON 无法解析，会提示「当前 JSON 无法解析，请先修正后再插入」。

![引导插入面板展开](manual_assets/insert_guide_open.png)

**② 从资源插入（Provider 预设 / Profile 引用）**：

- **Provider 预设**：下拉「选择预设 → 插入 provider 段」，点「插入 provider 段」→ 提示「已插入 Provider「××」的 provider 段（含密钥引用）/（未配置密钥引用）」。插入的 provider 段含 `base_url / model / vendor / api_key_ref / options`，密钥只以引用出现，不出现明文。

![Provider 预设下拉](manual_assets/provider_preset_options.png)
![Provider 段已插入](manual_assets/provider_inserted.png)

- **Profile 引用**：下拉「选择 Profile（SOUL/AGENTS/Skills）」，点「插入 profile 引用」把 `{ "profile": { "profile_id": "prof-xxx" } }` 写入 body，提示（逐字）：「已插入 Profile「××」引用（body.profile.profile_id）；发布时内联已发布 SOUL/AGENTS/Skills，生效于对话」。选中后页面明示（逐字）：「Profile「××」发布时由 Console 内联已发布 SOUL/AGENTS/Skills 至配置 body.profile（manifest 记 kind/path/version/sha256），随配置下发生效于对话 system_prompt；回滚配置版本即回滚 Profile。点「插入 profile 引用」写入 { profile: { profile_id } }；内联内容发布时自动生成，无需手写。」另提供「复制 profile_id」按钮（测试运行引用，7.2）与「去 Profile 编辑器」链接（第 9 章）。schema 帮助面板同步提供 profile 段说明与示例（`{ "profile": { "profile_id": "prof-xxx" } }`）。

![版本创建 · Provider/Profile 插入](manual_assets/version_provider_profile_insert.png)
![Profile 引用插入与内联生效说明](manual_assets/profile_insert_ref.png)

### 3.3 第 2 步：新建配置版本（草稿）

点「新建配置版本」，弹出「新建配置版本（草稿）」对话框：

![新建版本对话框](manual_assets/new_version_dialog.png)

- 「配置模板」（必填）：下拉「请选择配置模板」，选项带作用域标注。
- 「基于版本」（可选）：「可选：以已有版本 JSON 为起点（仅本地预填）」。点选后出现可见提示：**「已载入 vN 的配置 body（仅本地预填，可继续编辑；提交将创建新草稿）」**。

![已载入基线版本提示](manual_assets/o3_base_loaded.png)

- 「变更说明」（必填）：「本次变更内容与原因（审计必填），≤500 字」。
- 「配置 body」：引导编辑器（3.2）。用 3.2 的「插入 provider 段」把 Provider 预设写入 body，按需调整 runner 段。

![body 已填写](manual_assets/version_body_filled.png)

提交后版本以「草稿」状态出现在列表。

![草稿已创建](manual_assets/draft_created.png)

> **预筛保护（防误改其他作用域）**：从 Runtime 详情「去配置」跳转而来时，新建版本**仅可选择该作用域的模板**；若该作用域 0 个模板，页面明示「该作用域暂无模板」并提供「先创建模板」按钮（作用域已预选），**不会静默绑定全局默认模板**。试图提交作用域外模板会被阻止：「所选模板不属于当前预筛作用域，已阻止创建版本（避免误改其他作用域的配置）；请改选该作用域的模板或清除预筛」。

![空作用域引导](manual_assets/empty_scope_guidance.png)

### 3.4 第 3 步：校验

草稿行点「校验」，弹出「校验结果 vN」对话框：

- 通过：绿色提示 **「校验通过，版本已标记为 validated，可以发布」**。
- 失败：红色提示「校验失败：N 个错误」+ 错误明细表（# / 错误）。修正 body 后重新校验。
- **Profile 预检**：schema 无错时，校验还会按发布期同源规则预检 `body.profile`，错误以 `profile: ` 前缀列出，例如「profile: 配置 body.profile 引用的 Profile 不存在」「profile: Profile「××」没有任何已发布的 SOUL/AGENTS/Skills，发布后不会生效于对话；请先在 Profile 编辑器发布制品」「profile: Profile 拼装后 N 字符，超过 system_prompt 上限 65536（请精简 SOUL/AGENTS/Skills 或拆分 profile）」。手写 documents/manifest 同样被拒（内联只能由发布期生成）。
- 固定说明：「变更类型（热加载 / 组件重启 / 容器重建）由后端在实际应用时判定（apply 响应 change_class）；发布预览中提供前端预估。」

![校验结果](manual_assets/validate_result.png)

### 3.5 对比（JSON Diff）

行操作「对比」打开「配置版本对比（JSON Diff）」对话框：左右两个版本下拉（「新：vN（状态）」「旧：vN（状态）」），逐字段高亮差异。发布前建议先对比基线。

![Diff 预览](manual_assets/diff_preview.png)
![对比对话框](manual_assets/compare_dialog.png)
![对比版本下拉](manual_assets/compare_dropdown.png)

### 3.6 第 4 步：发布（影响预览）

已校验版本行点「发布」，弹出「发布配置 vN」对话框，**先预览后确认**：

![发布对话框](manual_assets/publish_dialog.png)

预览内容：

- 目标范围（由模板作用域推导：全局 / 分组 / 单 Runtime）与「对比基线」（「vN（已发布）」或「无已发布基线（首次发布）」）。
- 「变更类型（前端预估，以后端 apply 判定为准）」：

| 变更类型 | 页面说明（逐字） |
|---|---|
| 热加载 | Runner 策略 / Session / Memory 等参数变更，进程内热加载，不中断会话 |
| 组件重启 | Provider / MCP / Channel 绑定变更，需要重启对应组件，短暂中断 |
| 容器重建 | 镜像或容器资源变更，需要重建容器，在途任务将被排空 |

- 目标 Runtime 表（Runtime / 当前状态 / 在途任务；在途任务未上报时显示「未知」，不会假装为 0）。
- 「与基线 vN 的差异（服务端 diff）」：真实服务端 diff 结果。

![发布影响预览（R5 实测）](manual_assets/publish_preview_r5.png)

确认无误后点「确认发布」。成功提示（逐字）：

> **「版本 vN 已发布，影响 N 个 Runtime；实际下发经 reconcile 通道收敛，可在 Runtime 详情查看配置状态。」**

![发布成功](manual_assets/published.png)

**发布结果中的 Profile 内联 manifest**：若版本带 `body.profile` 引用，发布成功后对话框内追加「Profile 内联（body.profile，发布期生成）」面板：Profile 名称、拼装字符数（`拼装 N / 65536 字符`）与 manifest 表（类型 / 制品路径 / 版本 / SHA-256，逐条对应**已发布**制品；draft 不入选）。说明文案（逐字）：「已发布 SOUL/AGENTS/Skills 内联进版本快照，随配置下发生效于对话 system_prompt；回滚配置版本即回滚 Profile。」内联写回版本快照后，版本 `body_sha256`/etag 同步刷新。

![发布结果 · Profile 内联 manifest](manual_assets/profile_inline_publish_manifest.png)

> **灰度发布（分组作用域）**：分组模板的已发布版本另有「灰度发布 vN」对话框：「灰度使用已发布版本：先试点（pilot）单个 Runtime，确认后逐步扩大（advance）至全组。」可选「试点 Runtime」（缺省自动选择组内首个可用 Runtime），面板显示阶段/状态/已应用 n/m/试点/停止原因。

### 3.7 第 5 步：确认 applied（已应用）

发布后版本状态沿 `已发布 → 应用中 → 已应用` 收敛。点页头「刷新」更新列表：

![已应用（列表绿色标签）](manual_assets/applied_list.png)
![刷新后状态](manual_assets/applied_after_refresh.png)

- 「已应用」（绿色）= Runtime 已实际载入该版本（desired 与 applied 对账一致）。
- 收敛时间取决于 reconcile 周期与心跳：R5 实测渠道变更约 12 秒下发完成（见 FAQ「发布后多久生效」）。
- 在 Runtime 详情「配置」tab 可核对期望版本/已应用版本与字段级生效值：

![Runtime 侧 diff 与生效值核对](manual_assets/runtime_diff_effective.png)

- **生效配置中的 Profile**：生效配置含 `body.profile` 时，「配置」tab 追加「Profile 内联（body.profile，发布期生成）」面板，如实呈现 manifest（类型 / 制品路径 / 版本 / SHA-256）与拼装字符数。profile 在三级继承（全局 → 分组 → Runtime 覆盖）中**整段替换**：取最高含 profile 层的整段，不做字段级深合并；所有层都没有 profile 时生效配置不含该键。

![生效配置 · Profile 内联 manifest](manual_assets/profile_effective_manifest.png)

### 3.8 回滚

两个入口：页头「配置回滚」按钮，或已发布生命周期版本行的「回滚」。弹出「配置回滚（Runtime 级）」对话框：

![回滚对话框](manual_assets/rollback_dialog.png)

- 「目标 Runtime」（必填）、「目标版本」（必填，下拉显示 `vN 模板名（变更说明）`；**只有已发布生命周期的版本可作目标**：已发布/应用中/已应用/应用失败/已回滚）。
- 「回滚原因」（必填，占位符「审计必填」）。

![回滚原因已填写](manual_assets/rollback_filled.png)

点「确认回滚」后对话框内出现「回滚 Job 进度」面板（阶段：排队中 → 已接受 → 进行中 → 健康检查 → 成功）。**回滚配置版本即回滚 Profile**：内联的 SOUL/AGENTS/Skills 落在版本快照里，回到旧版本即恢复旧人设（9.3）。

![回滚 Job 进行中](manual_assets/rollback_job.png)
![回滚 Job 成功](manual_assets/rollback_job_done.png)

回滚完成后，被回滚的版本显示橙色「已回滚」标签：

![已回滚状态](manual_assets/rolled_back_status.png)

> **「已回滚」含义**：该版本曾是期望配置，现已被回滚操作恢复为其他目标版本并重新应用；它本身仍是「已发布版本」，之后还可以再次作为回滚/灰度目标（状态机 `rolled_back → applying`）。回滚是 **Runtime 级**操作：一次只回滚一个 Runtime。

### 3.9 「去配置」跳转（作用域预筛）

Runtime 详情「配置」tab 的「去配置」按钮 → 跳转到配置发布中心并携带 `?scope_type=runtime&scope_id=…`，页面顶部出现预筛横幅（逐字）：

> 「已预筛 ×× 作用域的模板（来自 Runtime 详情「去配置」）。」+「清除预筛」链接。

![去配置预筛跳转](manual_assets/goto_config_prefilter.png)

预筛生效时：模板卡只展示该作用域模板；新建版本对话框明示「已预筛 ××：新建版本仅可选择该作用域的模板，不会绑定其他作用域（如全局默认）的模板。」；0 模板时给出「该作用域暂无模板」+「先创建模板」引导（3.3）。

---

## 4. Provider 与密钥

### 4.1 Provider 预设管理

入口：配置中心 → 模型 Provider。页面说明：「OpenAI 兼容模型端点预设；API Key 通过 Secret 引用，只写不读回（CFG-003 / SEC-004）」。

![Provider 管理页](manual_assets/providers.png)

- 列表列：名称 / 模型 ID / Base URL / 上下文窗口 / API Key（「Secret 已配置」徽章或未配置）/ 更新时间 / 操作（测试 / 编辑 / 删除）。支持「按名称 / 模型 / 地址搜索」。
- 「新建 Provider」/「编辑 Provider」对话框字段：名称（例如 qwen-flash-prod）、API 类型（OpenAI 兼容 / 自定义适配器）、Base URL、模型 ID（「从发现的模型中选择，或直接输入模型 ID 后回车」）、**API Key Secret**（「选择 Secret 引用」，可留空）、上下文窗口、最大输出 tokens、Temperature、思考模式（低 / 中 / 高）、流式输出、请求超时、extra_params（「可选 JSON 对象（值仅限字符串/数字/布尔），例如 {"top_k": 20}」）。
- **API Key 只以 Secret 引用形式保存，页面与接口都不接触明文**；无密钥的本地模型把「API Key Secret」留空即可。
- 行操作「测试」可验证端点连通性；预设建好后，在配置版本 body 中用「插入 provider 段」引用（3.2）。

### 4.2 密钥（Secret）创建

入口：系统管理 → 密钥管理。

![密钥管理页](manual_assets/secrets_page.png)

点「新建 Secret」，对话框顶部警告（逐字）：**「明文仅在创建时提交一次，之后任何接口都不会返回」**。

![新建 Secret 对话框](manual_assets/new_secret_dialog.png)

- 「名称」（必填）：例如 qwen-api-key。
- 「密钥值」（必填）：1 ~ 8192 字符（无最小长度限制）。输入 `[REDACTED]`。
- 提示：「无密钥的本地模型无需创建 Secret：在 Provider 表单将 API Key Secret 留空即可」。

创建成功提示：**「Secret 已创建（明文不会再次展示）」**。列表中「值」列永远显示掩码，**任何页面/接口都无法查看已保存的密钥值**——这是设计如此（SEC-004），不是故障。

![Secret 已创建](manual_assets/secret_created.png)

### 4.3 引用明细（删除前必看）

列表行可展开，展示两类引用来源：

- **显式绑定**：Provider / MCP / Channel 等资源的 `secret_ref_id` 绑定；
- **配置引用（referrers）**：配置 body 中的 `api_key_ref` 等引用（与后端删除守卫同源）。

![引用明细展开](manual_assets/secret_refs_expanded.png)

判定规则（页面如实展示）：

- 两个来源**都成功返回且皆空**，才显示「无引用，可安全删除」；
- 有引用：显示引用明细（资源类型 / 资源 ID）+ 409 警示「该密钥仍被引用，删除将被服务端拒绝（409）；请先解除绑定/引用」；
- 任一查询失败：fail-closed 显示「未知」（「引用查询失败，无法确认是否可安全删除」），**绝不宣称可安全删除**。

### 4.4 删除保护（409 文案含义）

点行操作「删除」→ 确认框（逐字）：「确认删除 Secret「××」？被 Provider / MCP / Channel 等引用时将拒绝删除。」

![删除确认](manual_assets/secret_delete_confirm.png)

若密钥仍被引用，服务端返回 **409 SECRET_IN_USE**，页面提示（逐字）：

> **「密钥仍被 Provider / MCP / 通道引用，先解除引用再删除」**

![409 删除保护](manual_assets/secret_delete_409.png)

处理办法：按 4.3 的引用明细，先到对应 Provider/MCP/Channel 或配置版本中解除引用（换绑其他密钥或删除引用方），再回来删除。

### 4.5 轮换（只换不读回）

行操作「轮换」打开「轮换 Secret：××」对话框，说明（逐字）：**「只换不读回：无法查看旧值，输入新值后立即生效」**。输入「新密钥值（1 ~ 8192 字符，无最小长度限制）」提交即可；引用该密钥的资源无需改绑定。

---

## 5. 企微 Channel

### 5.1 创建 Channel

入口：配置中心 → 企微 Channel → 「新建 Channel」。

![企微 Channel 列表](manual_assets/channels_page.png)

> **通道总数上限 16**（与生效配置 channels.maxItems 同源）。达到上限时「新建 Channel」禁用，提示「通道数量已达上限 16，请先删除不再使用的通道」。

「新建 Channel」/「编辑 Channel」对话框主要字段：

![Channel 编辑对话框](manual_assets/channel_edit_dialog.png)

| 字段 | 说明 |
|---|---|
| 名称 | 如 wecom-finance |
| 类型 | 企业微信（wecom）/ Web（web）/ CLI（cli）/ 其他（other） |
| 归属 Runtime | 见下方自动归属规则 |
| Bot ID | 「企微智能机器人 Bot ID」（测试环境示例值已脱敏） |
| Bot Secret 引用 | 「选择密钥（可留空）」；页面明示「密钥只经 SecretRef 引用，页面不接触明文（SEC-004）。」 |
| 长连接地址 | `ws://…`；占位示例「ws://mock-wecom:8091/ws（留空=不做长连接，仅出站）」。生产企微长连接为 `wss://openws.work.weixin.qq.com`（R5 实测） |
| 出站地址 | 「http/https://host/path（留空走长连接内出站）」 |
| 用户白名单 / 群白名单 | 每行一个 ID（如 zhang.san / finance-group-01） |
| 群聊 @ 要求 | 群聊是否需 @ 触发 |
| 写操作审批 | 「写操作必须人工审批」/「写操作免审批（谨慎）」 |
| 确认消息 | 「收到，正在处理…（留空不回复确认）」 |
| 消息策略 | 去重窗口（秒）/ 单段最大字符 / 心跳间隔（秒）/ 重连退避上限（秒）/ 密钥环境变量（FA_WECOM_BOT_SECRET） |

**归属 Runtime 自动规则**（下拉「自动」项与提示随 Runtime 数量变化，逐字）：

- 0 个 Runtime：「自动（当前无 Runtime，归属留空）」；提示「当前没有已注册 Runtime：归属留空合法（历史形态），登记 Runtime 后可再指定。」
- 恰好 1 个：「自动（归属 ××）」；提示「恰好 1 个 Runtime：留空将自动归属到「××」。」
- 多个：「自动（多 Runtime 时不可用，须显式选择）」；提示「存在多个 Runtime：必须显式选择归属（同一 bot_id 只允许一个 Runtime 建连，后端 400 CHANNEL_RUNTIME_REQUIRED）。」

保存成功提示「Channel 已更新」（编辑）/创建成功。

![Channel 已保存](manual_assets/channel_saved.png)

### 5.2 连接状态怎么读

- 列表「连接状态」列展示的是**密钥/策略配置态**（如「已配置密钥」），**不展示长连接运行态**（验收记录的 P3 观察项，见附录 A）。
- 运行态需查看通道状态详情（R5 实测字段）：`connected=true`、`subscribed=true`、`long_connection=wss://openws.work.weixin.qq.com`、`connected_since=…`。

![通道状态详情](manual_assets/channel_status.png)

### 5.3 渠道如何下发到 Runtime

渠道登记并绑定 Runtime 后，**无需在配置 body 手填 channels**：生效配置按 Runtime 归属自动下发已登记渠道（3.0 核心概念）。修改长连接地址等渠道字段后，保存 Channel 并发布新配置版本，Runtime 侧经 reconcile 收敛（R5 实测约 12 秒：心跳归零重连、Mock 网关 clients 0→1）。

### 5.4 用户侧回执（企业微信里看到什么）

R5 真实旅程实测文案：

- 入站确认：**「已收到，正在处理」**。
- 涉及写操作时追加：**「该任务涉及写操作，需人工审批（approval_id=…）」**，随后进入第 6 章审批流程。
- 审批通过后执行并回执；拒绝时回执见 6.4。

---

## 6. 写审批

### 6.1 入口与列表

入口：企微 Channel 列表 → 行操作「审批」→ 该通道的「写操作审批」页。页面说明（逐字）：

> 「通道写任务人工审批（WC-006）：批准后由 Runtime 执行且只执行一次；拒绝不执行业务写。执行失败的审批可再次批准重试；终态（已执行/已拒绝）不可翻转。」

![待审批列表](manual_assets/approvals_pending.png)

列表列：审批 ID / 用户 / 会话 / 写任务内容 / 状态 / 提交时间 / 决策人 / 时间 / 操作。支持按状态筛选与「刷新」；「返回通道列表」回到渠道页。

状态标签（五态）：

| 状态码 | 显示 | 含义 |
|---|---|---|
| `pending` | 待审批 | 等待人工决策 |
| `approved` | 已批准 | 已批准，Runtime 领取执行中 |
| `executed` | 已执行 | 写操作已执行（终态） |
| `rejected` | 已拒绝 | 已拒绝，未执行业务写（终态） |
| `failed` | 执行失败 | 执行失败（claim 已释放），**可再次批准重试** |

### 6.2 批准

`pending` 行点「批准」→ 确认框「批准写审批」，内容（逐字格式）：

> 「确认批准该写任务？
> 用户 ×× · 会话 ××
> 内容：××」

![批准确认](manual_assets/approve_confirm.png)

点「批准」提交。批准后由 Runtime 执行且**只执行一次**；成功执行后状态变为「已执行」，并记录决策人与时间。

![已批准 → 已执行](manual_assets/approved_executed.png)

`failed` 行的按钮为「重试批准」（MAJOR-01 修复语义：失败后 claim 释放，可再次批准）。重复批准已执行的审批不会重复执行（幂等重放，提示 info 级消息）。

### 6.3 拒绝

仅 `pending` 可拒绝。点「拒绝」→ 确认框「拒绝写审批」→ 点「拒绝」。状态变为「已拒绝」，**不执行任何业务写**。

![拒绝确认](manual_assets/reject_confirm.png)
![已拒绝状态](manual_assets/rejected_status.png)

### 6.4 用户侧回执与终态规则

- 拒绝后用户在企业微信收到回执（R5 实测逐字格式）：

  > **「审批已拒绝」：本次写操作未执行，未产生任何业务变更。任务摘要：××；审批人：××；审批单号：××**

- **终态不可翻转**：「已执行」「已拒绝」行的操作列显示「终态」，无决策按钮；对已决策审批再次决策会被服务端拒绝（409 ALREADY_DECIDED）。
- 权限：决策需要全局范围的 `channels:write`。无权限时页面明示「批准/拒绝按钮已禁用；如需决策请联系管理员授予全局范围的 channels:write 权限。」

---

## 7. 测试中心

入口：测试中心 → Agent 测试（L1～L5）。先选择 Runtime，下方展示该 Runtime 的测试记录（级别 / 模式 / 状态 / 结果摘要 / TTFT / TTFV / 创建时间 / 操作）。

![测试中心](manual_assets/tests_page.png)

### 7.1 测试级别含义

| 级别 | 名称 | 验证什么 |
|---|---|---|
| L1 | 健康检查 | Runtime 进程/健康端点存活（不消耗模型配额） |
| L2 | Provider | 模型端点连通与首 token 时延（TTFT） |
| L3 | MCP | MCP 连接与工具调用（使用 Runtime 已配置的 MCP 连接，服务端解析） |
| L4 | Agent E2E | 端到端 Agent 任务（含工具轮数、TTFT/TTFV、token 用量） |
| L5 | 发布冒烟 | 发布后冒烟检查（菜单标称 L1～L5；R4/R5 验收实测覆盖 L1～L4） |

### 7.2 发起测试

点「发起测试」，对话框字段：

![发起测试对话框](manual_assets/launch_test_dialog.png)

- 「Runtime」（必填）、「测试级别」（L1～L5）。
- 「Runner 模式」：Direct / Fast Tool / Complex。
- 「提示词」：测试输入。
- 「工具策略」：只读工具 / 写工具 Mock（测试中的写工具走 Mock，不产生真实业务写）。
- 「MCP 连接」：提示「L3 使用 Runtime 已配置的 MCP 连接（服务端解析），无需在此指定服务器。」
- 「Profile」：可选，按 profile_id 引用（第 9 章）。这是**测试运行**的临时人设引用；要让 Profile 在**生产对话**中生效，请走配置发布中心「插入 profile 引用」→ 发布内联（3.2/9.3）。
- 「超时（秒）」：默认 40，契约上限 300（超出会被截断）。
- 「保存 Transcript」：隔离测试会话（TEST-001），不影响生产会话。

提交前二次确认「发起测试确认」（逐字）：

> 「将在 Runtime 上发起 {级别} 测试（{模式}，工具策略：{策略}）。测试会消耗模型配额，确认发起？」

点「发起」执行（写操作自动附 Idempotency-Key，防重复发起）。

### 7.3 结果解读

记录行点详情打开「测试详情」抽屉：状态（如「测试通过 · 结束原因 stop」）、TTFT（首 token 时延）/ TTFV（首有效输出时延）、模型调用次数、工具轮数、Prompt tokens / Completion tokens、总耗时、停止原因、Trace / 明细、错误列表；可「保存 Transcript」。

结束原因标签：正常完成（complete）/ 预算耗尽（budget_exhausted）/ 未完成（incomplete）/ 已取消（cancelled）/ 超时（timeout）/ 错误（error）/ MCP 未配置（mcp_not_configured）/ MCP 错误（mcp_error）。

R5 实测（mock-llm 环境，数字仅供链路参考）：L1 健康检查通过（0 ms）；L2 Provider TTFT 14 ms；L3 MCP 通过；L4 Agent E2E TTFT/TTFV 14 ms。

![L1～L4 测试记录](manual_assets/l1_l4_results.png)

---

## 8. 运维操作

### 8.1 操作入口与风险确认

高风险操作（重启 / 重建 / 升级 / 停止 / 镜像回滚）入口：

- Runtime 列表：行操作「重启」「重建」，勾选后「批量重启（n）」；
- Runtime 详情：「重启 Runtime」「重建 Runtime」。

点击后弹出「确认执行：××」对话框（宽 560px）：

![重启风险确认对话框](manual_assets/restart_risk_dialog.png)

- 高风险操作显示红色警告条 **「高风险操作 · 不可逆影响」**，影响说明逐字如下：

| 操作 | 影响说明（页面原文） |
|---|---|
| 重启 | 重启会中断该 Runtime 上所有在途会话与任务；健康检查通过后才标记成功。 |
| 停止 | 停止后 Runtime 将不可用，直到再次启动；在途任务会失败。 |
| 重建 | 容器重建会先排空在途任务，再销毁当前容器并按原配置重建（保留数据卷）；本地未持久化状态将丢失，健康检查失败时自动回滚原容器。 |
| 升级 | 升级会拉取新镜像并重建容器，期间服务中断；失败时可能需要镜像回滚。 |
| 镜像回滚 | 镜像回滚会重建容器到旧版本，期间服务中断。 |
| 配置应用 | 配置应用按变更类型可能触发热加载 / 组件重启 / 容器重建。 |
| 配置回滚 | 配置回滚将把期望配置恢复到目标版本并重新应用。 |

- 描述项：Runtime / Node / 在途任务数。在途任务显示「n 个在途任务将被中断」或「0（无在途任务）」；**未上报时显式显示「未知」，不会假装为 0**。
- 「原因」**必填**（空白无法提交，审计要求）；「宽限期（秒）」默认 30（0～600）。

![原因已填写](manual_assets/restart_reason_filled.png)

提交后提示「重启任务已创建」/「重建任务已创建」，并可在对话框/运维中心跟踪 Job 进度。

![重启结果](manual_assets/restart_result.png)

### 8.2 运维操作中心（Job 状态解读）

入口：运维中心 → 运维操作中心。列表列：类型 / 目标 / 状态 / 阶段 / 发起人 / 创建时间 / 操作（「详情」）。

![运维操作中心](manual_assets/operations_page.png)

操作类型标签：配置应用 / 配置回滚 / 重启 / 启动 / 停止 / 容器重建 / 升级 / 镜像回滚。

Job 状态（与后端状态机同源）：

| 状态码 | 显示 | 含义 |
|---|---|---|
| `queued` | 排队中 | 已创建，等待 Node 领取 |
| `accepted` | 已接受 | Node 已领取 |
| `running` | 进行中 | 执行中 |
| `succeeded` | 成功 | 终态 |
| `failed` | 失败 | 终态（详情含错误信息） |
| `timed_out` | 超时 | 终态 |
| `cancelled` | 已取消 | 终态 |
| `unknown` | 未知 | 失联，需对账 |
| `reconcile_required` | 待对账 | 等待与 Node 对账确认真实结果 |

阶段（Job 进度面板）：排队中 → 已接受 → 进行中 → 排空在途 → 健康检查 → 收尾 → 完成（按操作类型裁剪）。配置回滚的 Job 进度示例见 3.8。

### 8.3 重建实测与当前限制（重要）

R5 真实旅程实测：重建对话框 → 必填原因 → 提交成功创建 Job → **Job 最终失败**。

![重建对话框](manual_assets/recreate_dialog.png)
![重建已提交](manual_assets/recreate_submitted.png)
![操作列表中的重建 Job](manual_assets/operations_recreate_list.png)

**原因与定性**：测试环境 Node 的 Docker API（TLS）**未启用**，Node Supervisor 无法执行容器动作，因此重启/重建等容器操作被拒绝执行——**这是当前环境的预期限制，不是 UI 或流程缺陷**。UI 入口、风险确认、必填原因、Job 跟踪链路均已验收可用。

**启用办法**：按部署指南 `04_node_supervisor.md` / `08_operations.md` 为 Node 配置 Docker TLS 接入后，容器操作方可真实执行。启用前请勿把「重建失败」当作配置问题排查。

---

## 9. Profile 编辑器

入口：配置中心 → Profile / SOUL / Skill。页面标题「Agent Profile 编辑器」，说明：「SOUL / AGENTS / Skill 文档：Markdown 编辑、预览、版本 Diff；草稿不影响线上（CFG-003/007）」。

![Profile 编辑器](manual_assets/profiles.png)

### 9.1 界面结构

- 左侧「Profile 列表」：每个 Profile 显示名称、线上版本徽章（如 v1）。点「新建 Profile」创建。
- 右侧编辑卡：
  - 文档类型 tab：**SOUL（人格）/ AGENTS（行为约定）/ Skill（技能文档）**；右上角显示「线上版本：vN」。
  - 版本下拉（如「v1（已发布）· SOUL.md」）+ 状态徽章。
  - 按钮：「编辑」「预览」「版本 Diff」「保存为新草稿」。
  - 「文档路径」（如 SOUL.md）+ Markdown 编辑区。
  - 版本元信息行（逐字示例）：「当前查看 v1 · sha256 ×× · ××（已发布版本只读，编辑请保存为新草稿）」。
  - 版本历史表：版本 / 状态 / 路径 / sha256 / 创建时间 / 操作（查看）。

### 9.2 版本管理规则

- **已发布版本只读**：要修改内容，编辑后「保存为新草稿」，草稿不影响线上；发布后形成新版本。
- 「版本 Diff」对比任意两个版本的 Markdown 差异。
- **Profile 经配置版本内联生效于对话**：配置 schema 已放开 `profile` 键（引用形态 `profile_id`/`slug`）。在配置发布中心「插入 profile 引用」并**发布配置版本**后，Console 把该 Profile 已发布的 SOUL/AGENTS/Skills 内联进版本快照 `body.profile`，随配置下发注入对话 system_prompt（完整流程见 9.3）。引导编辑器另提供「复制 profile_id」供测试运行引用（7.2）。

### 9.3 发布后经配置版本内联注入对话（生效流程）

Profile 制品发布 ≠ 对话生效。完整链路：

1. **编辑并发布制品**：在本编辑器维护 SOUL.md / AGENTS.md / `skills/<name>/SKILL.md`，「保存为新草稿」→ 发布制品（只有 **published** 制品会被内联；draft 不入选，同路径多版本取最新已发布）。
2. **配置版本插入引用**：配置发布中心 → 新建/编辑版本 → 「从资源插入 → Profile 引用」→「插入 profile 引用」，body 得到 `{ "profile": { "profile_id": "prof-xxx" } }`（3.2）。
3. **校验**：schema 之外做 Profile 预检——引用不存在 / 没有任何已发布制品 / 手写 documents / 拼装超 65536 字符，都会以 `profile: …` 错误拒绝（3.4）。
4. **发布内联**：发布配置版本时，Console 生成内联块写回版本快照：`profile_id / profile_slug / profile_name / manifest / documents / assembled_sha256 / prompt_chars / prompt_limit`。manifest 逐条记 `kind / path / version / sha256`，sha256 与制品内容不符会 409 拒绝内联。发布结果面板如实展示 manifest（3.6）。
5. **下发注入对话**：配置经 reconcile 收敛到 Runtime 后，runtime 按 **SOUL → AGENTS → 各 SKILL**（同类按路径升序）拼装 system_prompt，段间以 `---` 分隔行隔开，每段带 `<!-- profile: KIND path vN sha256=… -->` 标记行；企微等通道对话的模型请求首条 system 消息即该内容。USER/MEMORY 制品不注入。
6. **模型自述行（provider 段生成）**：system_prompt 末尾固定追加一行模型自述，由生效配置 `provider` 段实时生成（换模型/换供应商不改代码）：「你当前使用 {供应商标签} 的 {model}（endpoint {base_url}）；被问到用什么模型时如实回答这个标识。」供应商标签取 Provider 预设 vendor（llama.cpp (OpenAI 兼容) / vLLM (OpenAI 兼容) / Strata / OpenAI 兼容通用端点 / 通用 OpenAI 兼容）；未配置 profile 时也会注入该自述行。
7. **超长策略**：发布校验期拒绝（400 PROFILE_PROMPT_TOO_LONG，上限 65536 字符，含自述行）；运行期兜底截断文档段但**保留完整自述行**，并附「…[profile 超出 65536 字符上限，已截断]」标记。
8. **回滚**：内联落在配置版本快照里——Console 回滚到旧配置版本（3.8）或 runtime 回退 last_good，Profile 都随之回滚，旧人设内容不残留。

---

## 10. 常见问题 FAQ

**Q1：版本显示「已回滚」是什么意思？是失败了吗？**
不是失败。「已回滚」= 该版本曾是期望配置，后来通过「配置回滚（Runtime 级）」把期望配置恢复到了另一个目标版本并重新应用。它仍是已发布生命周期的版本，之后还可再次作为回滚/灰度目标。真正的失败态是红色「应用失败」（failed），可在详情看错误并重试或回滚。（见 3.8）

**Q2：发布后多久生效？为什么列表还是「已发布」？**
发布只是把版本设为期望配置；实际下发经 reconcile 通道收敛，状态沿「已发布 → 应用中 → 已应用」变化，点「刷新」查看。收敛时间取决于 reconcile 周期与心跳，R5 实测渠道变更约 12 秒。概览页统计是本地聚合采样（各取前 100 条，非实时推送），以列表/详情刷新结果为准。（见 3.7）

**Q3：密钥删不掉，提示 409 怎么办？**
409 SECRET_IN_USE =「密钥仍被 Provider / MCP / 通道引用，先解除引用再删除」。展开密钥行查看引用明细（显式绑定 + 配置引用），到对应资源解除引用后再删。引用查询失败时显示「未知」，此时不要强行删除。（见 4.3/4.4）

**Q4：重启/重建提交后 Job 失败，提示容器操作被拒绝？**
测试环境 Node Docker API（TLS）未启用时，容器动作被拒绝属**预期限制**。UI 流程本身已验收可用；按部署指南 04/08 启用 Docker TLS 后方可真实执行。（见 8.3）

**Q5：注册 Token 关了对话框/过期了怎么办？**
Token 仅显示一次，关闭后任何接口不再返回。向导未结束时可点「重新打开凭证窗口」；凭证过期（默认 1 小时，以对话框倒计时为准）后无法找回，需重新发起注册流程。请务必在关闭前勾选保存确认。（见 2.2）

**Q6：为什么我看不到某些菜单/按钮？**
菜单按角色过滤（展示层），服务端才是权限权威。例如写审批决策需要全局 `channels:write`；「用户与角色」「密钥管理」等系统管理菜单需要相应权限。越权访问会进入 403 页。需要权限请联系系统管理员。（见 1.2）

**Q7：通道建到第 17 个时按钮灰了？**
通道总数上限 16（与生效配置 channels.maxItems 同源）。删除不再使用的通道后再新建。（见 5.1）

**Q8：Channel 列表「连接状态」显示「已配置密钥」，是连上了吗？**
不是。该列展示密钥/策略**配置态**；长连接**运行态**（connected/subscribed/long_connection/connected_since）要看通道状态详情。（见 5.2，附录 A P3 项）

**Q9：写审批的「批准/拒绝」按钮为什么禁用？**
当前账号缺少全局范围的 channels:write 权限，页面会明示「批准/拒绝按钮已禁用；如需决策请联系管理员授予全局范围的 channels:write 权限。」另注意终态（已执行/已拒绝）行本就无决策按钮（显示「终态」）。（见 6.4）

**Q10：能自己改密码吗？**
暂不能。「修改密码」对话框明示后端能力未就绪：请联系系统管理员在「用户与角色」中「重置口令」（至少 12 个字符）。（见 1.1/1.2）

**Q11：配置 body 里能手填 channels 或插入 Profile 吗？**
channels 不能手填：按 Runtime 归属自动下发，手填会被剔除。Profile **可以且应当**经 body 引用：`profile` 是合法顶层键，用「插入 profile 引用」写入 `{ "profile": { "profile_id": … } }`，发布配置版本时自动内联已发布 SOUL/AGENTS/Skills 并生效于对话（9.3）；但**不接受手写 documents/manifest**（内联只能由发布期生成）。「复制 profile_id」用于测试运行引用（7.2）。（见 3.2/3.6/9.3）

**Q12：「去配置」跳过来后为什么选不了全局模板？**
这是作用域预筛保护：从 Runtime 详情「去配置」进入时，只能选该 Runtime 作用域的模板，防止误改全局/其他作用域配置。确需其他作用域，点「清除预筛」。（见 3.9）

---

## 11. 附录

### A. 已知限制（如实说明，均为验收记录在案项）

| # | 限制 | 影响与对策 |
|---|---|---|
| A1 | 测试环境模型为 **mock-llm** | L2/L4 的 TTFT/TTFV（如 14 ms）是 Mock 数值，仅证明链路通，不代表真实模型性能；生产接入真实 Provider 后需重测 |
| A2 | **Node Docker API（TLS）未启用** | 重启/重建/升级等容器动作被拒绝执行属预期；按部署指南 04/08 启用（见 8.3） |
| A3 | 作用域角色绑定（grants）UI 未就绪 | 无 /users/{id}/grants 端点；角色当前全局生效，按 Runtime/分组授权需后端对齐 |
| A4 | 自助修改密码未就绪 | 管理员在「用户与角色」重置口令 |
| A5 | 用户列表不返回角色绑定 | UserOut 无 roles/grants 字段；角色绑定仅本人 /auth/me 可见 |
| A6 | 角色绑定编辑未就绪 | UserPatch 无 roles 字段；调整角色需后端对齐后操作 |
| A7 | 概览页为本地聚合 | 无 /overview 聚合端点；runtimes/nodes/operations/config-versions 各取前 100 条采样，非实时推送，用「刷新」更新 |
| A8 | Channel 列表「连接状态」列为配置态（P3 观察项） | 运行态看通道状态详情（connected/subscribed 等） |
| A9 | 注册凭证对话框不返回部署命令 | lean 契约不伪造命令；接入命令格式见部署指南 06 |

### B. 运维注意

- **热库必须本地盘**：Console SQLite 主库（WAL）位于持久卷（如 `/data/flash_agent_console.db`），**必须本地盘，禁止网络共享盘**（部署指南 00/09：WAL 在网络盘上会损坏/锁异常；出现数据库锁问题先把 `/data` 换回本地盘）。
- **mock-mcp 升级纪律**：测试环境 MCP 为 Mock 服务（`mocks/mock_mcp.py`，复用 Console 镜像，端口 8091，提供只读 + 写工具与审批校验）。升级/重启 mock-mcp 会中断 L3 测试与写审批演示链路；变更前确认无在途测试/审批，变更后先跑 L3 冒烟再恢复业务演示。生产环境应替换为真实 MCP Server（http 传输），并重新核对工具风险级与白名单。
- **reconcile 收敛**：配置/渠道变更不是即时推送，观察窗口参考 R5 实测约 12 秒；长时间不收敛先查 Runtime 心跳与 Node 在线状态，再查操作 Job 是否 failed。
- **备份与审计**：系统管理 → 审计与备份可查看审计事件（事件 ID/时间/操作者/动作/目标/结果/来源 IP/请求 ID + detail JSON）；**审计事件不可修改或删除（SEC-005）**。备份操作需 backups:write 权限。
- **凭据时效**：注册 Token 默认 1 小时过期；会话 12 小时过期；Runtime 凭证默认 90 天（后端 ttl_days=90），到期前按部署指南轮换。

### C. 凭据安全纪律

1. 密钥值、口令、Token 一律不出现在文档、聊天、日志、截图中；本手册统一 `[REDACTED]`。
2. Secret **只写不读回**：创建/轮换后无法查看旧值；不要试图从接口「找回」密钥。
3. 注册 Token **仅显示一次**：立即复制到安全位置（密码管理器），不要贴进公共渠道。
4. 配置 body 只放 `api_key_ref` 等**引用**，严禁把密钥明文写进 body/模板/变更说明。
5. 删除密钥前先查引用明细（4.3）；引用查询失败显示「未知」时禁止删除。
6. 最小权限：日常操作用 runtime_admin/config_editor/tester 等角色，system_admin 仅用于管理操作；写审批决策权限（全局 channels:write）按需授予。
7. 测试环境账号（如 qa_tester）口令仅存于受控的 `secret/test.env`，不随交付包分发；交付包中所有示例身份均为占位。

### D. 截图索引（68 张，全部位于 docs/manual_assets/）

| 章节 | 文件 | 来源 |
|---|---|---|
| 1 | login.png / overview.png | 编写时只读补拍（2026-11-24） |
| 1/3 | nav_config_menu.png | test_r4/j1/01 |
| 2 | runtime_list.png / runtime_detail.png / runtime_config_tab.png / runtime_config_effective.png | test_r4/j1/16～19 |
| 2/8 | runtime_list_recreate_entry.png / runtime_detail_recreate_entry.png | test_r5/r5_3_recreate/01、06 |
| 3 | config_publish_center.png / new_template_dialog.png / template_scope_runtime.png / insert_guide_open.png / provider_preset_options.png / provider_inserted.png / template_created.png / new_version_dialog.png / version_body_filled.png / draft_created.png / validate_result.png / diff_preview.png / publish_dialog.png / published.png / goto_config_prefilter.png | test_r4/j1/02～14、20 |
| 3 | publish_preview_r5.png / applied_list.png / applied_after_refresh.png / compare_dialog.png / compare_dropdown.png / rollback_dialog.png / rollback_filled.png / rollback_job.png / rollback_job_done.png / rolled_back_status.png | test_r5/r5_2_config/02～11 |
| 3 | runtime_diff_effective.png | def017_fe/09 |
| 3 | o3_base_loaded.png | 前端 r4_fe/03 |
| 3 | empty_scope_guidance.png | 前端 def017_fe_m1/01 |
| 3 | version_provider_profile_insert.png | 前端 def017_fe/04 |
| 3/9 | profile_insert_ref.png / profile_inline_publish_manifest.png / profile_effective_manifest.png | t_0977225d 冒烟补拍（2026-11-24，mock 契约镜像 dev 构建） |
| 4 | providers.png | 编写时只读补拍 |
| 4 | secrets_page.png / new_secret_dialog.png / secret_created.png | test_r4/j3/01～03 |
| 4 | secret_refs_expanded.png / secret_delete_confirm.png / secret_delete_409.png | test_r5/r5_4_regression/02～04 |
| 5 | channels_page.png / channel_saved.png | test_r4/j2/01、05 |
| 5 | channel_edit_dialog.png / channel_status.png | test_r5/r5_4_regression/11、10 |
| 6 | approvals_pending.png / reject_confirm.png / rejected_status.png / approve_confirm.png / approved_executed.png | test_r5/r5_1_wecom/07～09、12、13 |
| 7 | tests_page.png / launch_test_dialog.png / l1_l4_results.png | test_r5/r5_4_regression/05、07、09 |
| 8 | operations_page.png / restart_risk_dialog.png / restart_reason_filled.png / restart_result.png | test_r4/j5/01～04 |
| 8 | recreate_dialog.png / recreate_submitted.png / operations_recreate_list.png | test_r5/r5_3_recreate/02、04、05 |
| 9 | profiles.png | 编写时只读补拍 |

### E. 参考文档

- `docs/FlashAgent_Deployment_Guide_v1.0.tar.gz` → `deployment/README.md`、`00_overview.md`（架构/端口/数据卷）、`01_prerequisites.md`、`02_console.md`、`03_frontend.md`、`04_node_supervisor.md`（Docker TLS）、`05_runtime.md`、`06_registration_walkthrough.md`（注册接入命令）、`07_config_secrets.md`、`08_operations.md`、`09_troubleshooting.md`、`10_security_checklist.md`。
- `docs/FlashAgent_Requirements_v1.0.md`（FA-PRD-SRS-001，需求基线；角色见 §3.1）。
- 验收证据：`docs/evidence/test_r4/`（R4 旅程 j1～j5）、`docs/evidence/test_r5/`（R5 旅程 r5_1～r5_4，含 notes.md 逐步记录）、前端仓库 `docs/evidence/r4_fe/`、`def017_fe/`、`def017_fe_m1/`。

---

*本手册由前端开发工程师基于已验收的真实 Console UI（前端 HEAD 7ff84af）与 R4/R5 真实旅程证据编写；所有按钮/字段/提示文案经源码与部署环境双重核对。发现文案与实际 UI 不符时，以实际 UI 为准并请反馈修订。*

*2026-11-24 修订（t_0977225d，Profile 生效口径对齐）：后端 t_e8b3677c 放开 `body.profile` 并实现发布期内联 + 通道 system_prompt 注入。本手册第 3 章（body 六键、Profile 引用插入、校验预检、发布 manifest、生效配置整段替换、回滚即回滚 Profile）、第 7.2（测试引用与生产内联的区分）、第 9 章（新增 9.3 生效流程与模型自述行说明）、FAQ Q11 已按真实 UI/后端行为重写；原「Profile 不属于配置 body / 插入会被拒绝」口径作废。新增截图 3 张见附录 D。*
