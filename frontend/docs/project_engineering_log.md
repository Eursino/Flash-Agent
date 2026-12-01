
## 2026-11-25 W2-6 Skill 资源化前端（SKILL-006）
- 分支 v1.1/w2-5；commits d8ffa13 → b885f8c → 0549fd9 → a009b54（基线 d68c06c）
- 契约一致：OpenAPI 108 paths @ sha256 247b6eff…（docs/contracts 与 tests/contract-snapshot 双份一致）；publish 请求体 ConfigVersionPublish.acknowledge_privileged_skills；挂载 GET/PUT /api/v1/profiles/{id}/skills（PUT maxItems 64）
- 数据层：profileInline.ts 绑定解析镜像（latest=最大已发布版、pinned 仅 published；D3 legacy 残留 validate fail-closed + publish 409 SKILL_LEGACY_BACKFILL_REQUIRED；merge 路径冲突 409 SKILL_PATH_CONFLICT；privileged_ack_digest=sha256 排序 skill/version/manifest 三元组）；ConfigBody.profile.skill_files wire；MSW publish ack 门禁 409 SKILL_PRIVILEGED_ACK_REQUIRED（写前拒绝）+ configSkillSnapshots 冻结 + configPrivilegedAcks 三列（Console 内部，不进 wire，ADR-002）；validate errors/issues 双写（MINOR-2）
- UI：ProfileEditorView SKILL 页签改「绑定技能」面板（多选挂载/上下移排序 sort_order=(idx+1)*10/版本模式 latest|pinned 懒加载已发布版/启停/卸载确认/legacy 回填提示）；ConfigPublishView privileged 二次确认对话框（列 slug+版本+风险，取消即中止，确认后带 acknowledge_privileged_skills=true 重发）+ legacy 409 回填引导
- 三门禁：vitest 635 passed (635)（新增 D3 拒绝、privileged ack 门禁两用例；原 5 处 legacy 断言按 D3 对齐）；vue-tsc --noEmit + vite build ✓；eslint ✓（no-control-regex 两处为逐字镜像后端校验的豁免）
- 环境备注：worktree 缺 .env 致 DEMO_PASSWORD 未定义（49 例假失败）→ 软链主仓 .env/.env.production（未跟踪，不入库）
- 禁做项遵守：未做浏览器旅程自验（归 W2-7）

## 2026-11-26 R6-FE-1 local_exec 契约同步 + Runtime 标签 UI（R6-P2-1 / R6-P3-1）
- 分支 v1.1/r6-fe；commit 9dec068（基线 main@9fa5613，未 push）；卡 t_e031891d
- R6-P2-1 定性：tools.local_exec schema 已在 main（07a5803，R6 报告基线 77230ed 早于该修复）；本卡补齐 CONFIG_BODY_GUIDE.tools 引导文案/示例 + ConfigBody.tools.local_exec wire 类型 + 三层证伪用例 tests/configSchemaLocalExec.test.ts（schema 单元：local_exec:true accept / 非布尔 reject / 未知键仍 reject，防「放宽 additionalProperties」式假修复；py 快照 tools 键集文本镜像；MSW POST /config-versions→:validate 全链路 valid:true）
- R6-P3-1：新建 src/api/modules/runtime-tags.ts（normalizeTags/sortTags/validateTag 逐字镜像 fleet.py::_normalize_tags：空白压缩→非空→≤32 字符→字符集 [\w .:+-]（JS \p{L}\p{N}_ /u 含 CJK）→大小写去重保首个写法→≤20 个；get/replace/remove/vocabulary/listByTags 5 端点，?tag= 重复键 AND）；RuntimeDetailView 概览页标签面板（查看/草稿编辑 PUT 覆盖/单标签 DELETE 确认框/点击标签跳列表 ?tag=；编辑门禁 runtimes:write，viewer 只读）；RuntimeListView 服务端标签过滤（routeTags→listByTags、watch query.tag 重置分页、筛选芯片、标签列点击追加；keyword/status/group 仍当前页本地过滤并在页描述明示）
- MSW：resources.ts 4 条 tags handlers（GET/PUT/DELETE /runtimes/{id}/tags + GET /runtime-tags 聚合）+ 列表 ?tag= AND（大小写不敏感、逗号多值等价）+ 详情/列表出参注入 tags；db.ts 种子标签（生产/金融/客服/dev/灰度）+ resetRuntimeTags；PUT 21 个→422（pydantic max_length=20 先于规范化，TOO_MANY_TAGS 为纵深防御）
- 契约同步：FE OpenAPI 快照 247b6eff→37ea0d87（仅补 BackupOut.backup_format/db_dialect/server_version 三个 anyOf[string,null]，上游后加未同步）；三副本（docs/contracts、后端副本、FE 快照）sha256 一致 37ea0d87…；openapi.d.ts 重生成（+6 行）；contract-routes 144 路由不变；/runtime-tags 登记 mockListEnvelope 列表守卫（19 端点+logs）
- 三门禁：vitest 702 passed (702)（37 文件；基线 main@9fa5613 实测 646，+56：local_exec 证伪 10 + 标签 API 31 + 组件 14 + 列表守卫 1）；vite build ✓（12.2s）；eslint ✓（修 1 处 no-useless-escape：字符集尾 - 无需转义）；vue-tsc --noEmit ✓
- 测试坑记录：①el-input inheritAttrs:false → data-test 落内层 input，选择器须 input[data-test=…]；②el-tag 内置 Transition，jsdom 无 transitionend → 删除后 DOM 残留，面板 el-tag 加 disable-transitions；③详情页挂载需 opsHandlers（GET /operations?runtime_id=…）；④MSW guarded resolver 第二参不可显式窄化注解（逆变 TS2345），沿用无注解解构
- 范围遵守：R6-P3-2/P3-3 属第二批（待后端契约），本卡未做；禁 push/禁改 main 遵守

## 2026-11-26 R6-FE-2 注册命令消费 + fast_tool 上限拦截 + 五 MINOR 清账（主体）／R6-FE-2b 门禁收尾
- 分支 v1.1/r6-fe-2；主体 commits 8d8c44c → 398e3f6 → 40ea230 → f9bd422（基线 main@0c266e8，未 push）；卡 t_dd3611e6（主体，迭代预算耗尽归档）→ t_970f433c（收尾，本条目）；收尾检查点哈希见 git log
- 契约同步（8d8c44c）：FE OpenAPI 快照 37ea0d87→6b385779（108 paths，enrollment deployment 段 + apply/rollback warnings）+ wire 类型；三副本（monorepo docs/contracts、后端 flash-agent-backend/docs/contracts、FE tests/contract-snapshot）sha256 实测一致 6b385779813e1cd1cf52319ed284f1ffcff3da961df4d39948a11f936c9cde13，paths 均 108（收尾复核实测，证据 contract_check.txt）
- P3-2（398e3f6）：TokenOnceDialog/RuntimeRegisterView 消费 /runtimes|/nodes/{id}/enrollment 返回的 deployment 命令字段，移除硬编码降级提示；命令展示/复制，无命令兜底；MSW 镜像（f9bd422）shlex.quote/容器名同源派生（fa-runtime-<shortId>，rt-dev-01→fa-runtime-rtdev01）/ttl 3600/审计只记 token_id
- P3-3（398e3f6+f9bd422）：发布前 MODE_CEILING_EXCEEDED 拦截（镜像 MODE_LIMITS fast_tool max_model_calls=2/max_tool_rounds=1，与后端 409 一致）+ validate/publish 双门 + apply/rollback warnings 展示
- 五 MINOR 清账（40ea230）：SCHEMA_HELP 由 CONFIG_BODY_GUIDE 派生单源 + runner 示例对齐 2/1（原 8/2 越界误导）；normalizeTags 空白压缩逐字对齐 Python str.isspace() 集（含 U+001C–U+001F/U+0085，不含 BOM，探针 codepoints 归档 python-whitespace.json）；删冗余 load()；el-tag 键盘可达；MSW 四窄差对齐（含 DELETE tag 匹配两侧同用 sqliteLower ASCII 口径——JS toLowerCase 会让 'Ä' 误匹配 'ä'，收尾修复 resources.ts 该处）
- 收尾门禁（本卡实跑，最终树）：vitest 702 passed (702)（37 文件，rc=0）——上轮 701/702 唯一失败 configPublishDef017（SCHEMA_HELP 派生后标题/示例断言未对齐）已修并复验全绿；vue-tsc --noEmit rc=0；vite build rc=0（12.57s）；eslint rc=0（收尾修 3 处：PY_WHITESPACE no-control-regex 按仓库惯例加豁免注释×1、enrollmentCommand 模板字符串多余 \" 转义×2，语义不变）
- 证据归档：docs/evidence/r6_fe_2/（vitest_full/vue_tsc/vite_build/eslint 日志 .txt + contract_check.txt + enrollment-deployment.golden.json/python-whitespace.json 探针 golden，原 tests/fixtures 未跟踪件移入）
- 范围遵守：收尾卡仅门禁验证+日志+检查点，未重做主体；禁 push/禁改 main 遵守

## 2026-11-30 · v1.3.1 F3-P1-FE（t_25c04358）审批中心卡片来源展示 + 长连接断开标识

- 分支 `v1.3.1/f3-card-fe`（worktree `.worktrees/t_5d371058`，基线 main 8c3bc32 未动）：5cb673a（检查点1：契约+类型+文案+mock 同源）→ 570f590（检查点2：审批中心/决策框 UI）→ e590529（检查点3：通道页/工作台接线 + 10 证伪用例）
- 契约同步：真源 `.worktrees/t_a034411f/docs/contracts/openapi.json`（后端 v1.3.1/f3-card-fix @ 79e1dcb）整文件复制受控快照，md5 三方严格相等 **69798ce300af010d79151a426721ba30**（112 paths）；`npm run generate:api-types` / `generate:contract` 重生成（生成物零手改；card_* 经 ChannelApprovalOut extra="allow" 索引签名承载，FE 交叉类型显式化）；唯一契约增量 require_four_eyes 文案逐字镜像（护栏 channelContract 证伪自撰文案后按契约打印修正）
- 审批中心（ChannelApprovalsView）：决策来源列（wecom_card 企微卡片审批 / wecom_command 企微文本指令 / Console 审批）+ 决策人 userid（decided_actor）+ 卡片状态 9 态标签（含四眼自批拒绝 self_forbidden danger「四眼拒绝」，审批单保持待审批）+ 卡片时效列（pyRound 银行家舍入窗口文案「约 N 分钟内有效 / 已过期」，离线附「企微离线，卡片点击可能丢失；请在此决策」）；全状态历史可查（与 P0 wecom_command 并列）
- 长连接断开醒目标识（取证约束4：离线期间卡片点击不补投）：新增 useWecomConnection composable + WecomConnectionBanner（GET /channels/{id}/status → card_attention 五态消费；offline/kicked error 级横幅，重连刷新即恢复；端点失败 warning「状态未知」不臆造告警）；审批页横幅 + 决策框 decision-offline-hint；通道页（ChannelView）页面级横幅 + 行内连接状态 danger/success 标签（B-09 更新：wecom 走 /status 运行态，非 wecom 保持 secret_configured 推导）；统一 inbox（ApprovalWorkbenchView）来源/卡片态/决策人 userid 接线
- mock 同源：approvalOut 26 对外键（AUD/MAJOR-1 五键 map 克隆 + card_recipients 排序）；新增种子 apr-wecom-006（wecom_card executed，li.si）/ apr-wecom-007（四眼自批拒绝，zhang.san，decided_at=null 仍 pending）；chan-wecom settings 补 approval_card_enabled/business_write/require_four_eyes；wecomConnections 运行态镜像 manager._describe/_card_attention/_effective_status（MINOR-07）；新增 GET /channels/:id/status handler（channels:read 403 / 404 CHANNEL_NOT_FOUND / 503 CHANNEL_RUNTIME_OFFLINE / 504 CHANNEL_COMMAND_TIMEOUT，data 含 channel+channels 镜像 runtime/service.py state 动作）
- 证伪（tests/wecomCardP1.test.ts，10 用例，不 import F3 新增模块）：基线 8c3bc32 detached worktree RED（1 file failed / 10 skipped，wecomConnections 导出缺失）→ 修复分支 10/10 GREEN；覆盖卡片来源/四眼自批态/离线横幅/重连恢复/kicked 变体/通道页横幅/时效文案/在线不臆造告警
- 门禁（最终树实跑，证据 docs/evidence/v131_f3_fe/）：**vitest 61 文件 1115 passed (1115)**（基线 1105 + 新增 10，rc=0）；vue-tsc --noEmit + vite build rc=0（14.63s）；eslint 0 errors / 8 warnings（全部为 ProfileEditorView/RuntimeDetailView 既有告警，本卡未触碰，按规范不顺手改）
- EP pitfall 记录：el-alert 默认插槽会吞掉 :description —— 横幅详情改为插槽内显式 <p> 渲染（证伪用例「不会补投」断言红→绿发现）
- 纪律：检查点 commit×3；只 add 本卡路径；未 push、main 未动；基线证伪临时 worktree 用后即清

## 2026-12-01 · v1.3.3 FE-CONTRACT-SYNC（t_1f199678）vendor 枚举 +deepseek 契约同步

- 分支 `v1.3.3/fe-contract-sync`（独立 worktree `.worktrees/t_1f199678`，基线 main **3a1ac5f** 未动、未 push）：检查点 **91ec357**（契约同步 + FE 接线 + 测试，16 文件）→ 证据 commit（本日志 + 证据包，哈希见 git log）
- 契约同步：权威源 monorepo `docs/contracts/openapi.json` == 后端 main@**f8b7aa3**（v1.3.2 deepseek 工具调用修复合入产物），整文件复制受控快照，md5 三方严格相等 **ca218ae74894f8341e0cb12b3715c01e**（113 paths / 150 routes，schema-only）。增量恰 2 处：`ProviderPresetCreate` / `ProviderPresetPatch` 的 `options.vendor` 枚举 +`deepseek`（序：strata 之后、openai_compatible 之前，逐字镜像 BE `VENDORS=('llama_cpp','vllm','strata','deepseek','openai_compatible','generic')`）；`tests/contract-snapshot/config_schema.py` 快照同批同步（+VENDORS import、硬编码 5 值→`list(VENDORS)`）；`generate:api-types` 重生成 openapi.d.ts（deepseek 0→2 处）、`generate:contract` 150 routes 无变化（生成物零手改）
- FE 接线（8 处）：`configSchema.ts` VENDOR_ENUM + vendor 错误文案枚举列表（4 处）、`api/types.ts` vendor 联合 ×2、`profileInline.ts` deepseek 标签 'DeepSeek' + detect hints `['deepseek', ['api.deepseek.com', 'deepseek-']]`、`ConfigBodyEditor.vue` / `VisionRouteEditor.vue` / `MemorySessionView.vue` vendor 选项列表、`mocks/db.ts` 种子预设 DeepSeek-Chat（纯文本）（deepseek-chat，reasoning_effort none）
- 测试：既有 4 文件期望同步（feAlignContract md5 锚点、configSchemaValidation vendor 枚举、profileInline、`golden_vision.json` 用 BE f8b7aa3 真函数探针重算——36/21/14 输入集仅 1 条目变化，保持无 EOF 换行）；新增 `tests/feContractSyncDeepseek.test.ts` **14 用例**（枚举序镜像 / normalize_vendor 对拍含 `DEEP-SEEK→generic`（BE 无别名表，期望以真函数探针为准）/ golden 错误串逐字 / 预设插入链路 / EP placeholder 定位）
- 门禁（最终树实跑，证据 `docs/evidence/fe_contract_sync/`）：**vitest 65 文件 1167 passed (1167)**（基线 1153 + 新增 14，rc=0）；vue-tsc --noEmit rc=0；vite build rc=0（13.12s）；eslint **0 errors / 8 warnings**（全部基线既有 ProfileEditorView/RuntimeDetailView multiline 告警，按规范不顺手改；本卡新增 2 处 vue/one-component-per-file 已按仓库 `createApp(SFC, props)` 直传范式消除）
- 浏览器抽查（MSW 演示登录，真实表单 DOM 事件驱动）：`/config-publish` 编辑草稿对话框 →「从资源插入」预设下拉含 **DeepSeek-Chat（纯文本）（deepseek-chat）**（4 预设），选中插入后 body 含 `"vendor": "deepseek"`；「新增 provider 行」vendor 下拉 6 值含 **deepseek**；3 张截图逐张 vision 核验 + md5 互异（screenshot_md5.txt）
- 环境备注：worktree `.env` 仅本地未跟踪（演示口令，不入库，提交前运行时敏感值扫描 ALL CLEAN）；EP 2.14 真实浏览器下拉由 **click** 触发（select2.mjs onClick/toggleMenu，与 jsdom mousedown 口径不同）；headless rAF 停摆致 popper 卡在 enter-from（opacity 0 / scaleY 0）——截图前强制过渡终态，属环境现象非代码缺陷
- 纪律：检查点 commit；只 add 本卡路径；禁 push/禁改 main 遵守；BE 探针 worktree（f8b7aa3 detached）用后即清；范围严格 schema-only（`mocks/handlers/resources.ts` vendor 推导未动）
