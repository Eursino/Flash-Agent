# vision 分支合并 main — 集成报告（t_bfff3703）

日期：2026-11-24（UTC）
执行：frontend_dev
仓库：/opt/data/projects/flash-agent/frontend/flash-agent-frontend
约束：**禁 push**（全程仅本地合并/提交）；容器用后即清；禁止伪造。

## 1. 合并事实

| 项 | 值 |
|---|---|
| main 起点 | 80dff28（含 M-09/Profile/契约/企微预填，干净树） |
| 被合并分支 | t_70312917（b78f551 feat(ui) + 6e9eac5 docs(evidence)，R1 审查通过） |
| merge-base | 798b05ff6771a400cb0cd0e7d30ae8d6923b4fa7 |
| 合并提交 | **a4fd323**（--no-ff，父 80dff28 + 6e9eac5） |
| vision 侧规模 | 29 files, +3141/-10 |
| channelContract.ts | vision 分支零改动（diff 行数=0），合并后与 main HEAD 逐字节一致（git diff HEAD 行数=0），**以 main 为准守约** |

## 2. 冲突解决（4 文件，全部按「保双方并集」）

1. **src/components/ConfigBodyEditor.vue**
   - SCHEMA_HELP：基线 3 段（runner/provider/tools）+ main profile 段 + vision vision/providers 段 = **6 段并集**。
   - el-alert 顶层键文案：取七键版「schema_version / runner / provider / providers / profile / tools / channels（additionalProperties:false）」，语义覆盖 main 六键版且与合并后 configSchema.ts 一致。
2. **src/views/RuntimeDetailView.vue**
   - imports/computed 并集：main 的 HighRiskConfirmDialog + effectiveProfile/profileManifest 与 vision 的 visionContract 6 导出 + visionRoute/mainModelName 共存。
   - 配置 tab：Profile manifest 表与 vision 告警面板同时渲染（冒烟截图 05a/05b 证实）。
3. **tests/configPublishDef017.test.ts**
   - 用例名与断言改七键串；示例按钮断言 `toBe(6)`（基线 3 + profile 1 + vision/providers 2；4/5 均非并集，依 merge-base SCHEMA_HELP 实际条目推导）。
4. **tests/configSchemaValidation.test.ts**
   - CONFIG_BODY_GUIDE 8 键并集断言，键序严格对齐自动合并后的 configSchema.ts（schema_version/runner/provider/provider.vision/profile/tools/channels/providers）；保留 main「内联进 body.profile」与 vision「不支持图片输入」「看图走视觉模型」desc 断言。

自动合并成功（无冲突）：src/api/types.ts、src/mocks/db.ts、src/views/ChannelView.vue、src/utils/configSchema.ts 等。
残留检查：src/ tests/ 无冲突标记（grep rc=1）；无 stale「六个键/五个键/toBe(4)/toBe(5)」。

## 3. 三门禁（合并提交 a4fd323 上重跑，日志见本目录）

| 门禁 | 命令 | 结果 |
|---|---|---|
| vitest 全量 | npm run test | **rc=0，Test Files 29 passed (29)，Tests 592 passed (592)**（18.36s） |
| 构建+类型 | npm run build（vue-tsc --noEmit && vite build） | **rc=0**，✓ built in 12.60s（仅 chunk>500kB 提示） |
| ESLint | npm run lint（eslint .） | **rc=0**，零警告 |

592 = main 基线 514 + vision 新增 78（两侧数字相减推得；逐文件新增用例数未单独比对）。
测试日志含 jsdom `connect ECONNREFUSED 127.0.0.1:3000` 噪声（XHR 栈），未导致任何用例失败。

## 4. 浏览器冒烟（vite dev :5173，VITE_USE_MOCK=true，MSW SW 就绪）

登录 usr-admin 后逐旅程执行，全程 window error/unhandledrejection 钩子收集：**JS 错误 0**。

| # | 旅程 | 结果 | 证据 |
|---|---|---|---|
| 1 | Provider 页 vision 能力说明（「视觉能力（图片输入）不是预设字段」+ providers 指引） | ✅ | 01_provider_vision_note.png |
| 2 | 配置编辑器并集：七键告警 + SCHEMA_HELP 6 段（runner/provider/profile/provider.vision/providers/tools）+ 6 个「插入此示例段」按钮 + VisionRouteEditor 渲染（启用开关/max_images=4/max_bytes=10485760/具名 Provider≤8 项/新增 Provider） | ✅ | 02_config_editor_union.png、02a_schema_help_sections.png、02b_vision_editor.png |
| 3 | body 写入 profile 引用（prof-finance，JSON textarea 合法编辑路径） | ✅ | 03_editor_profile_ref.png |
| 4 | 完整发布链：tpl-rt-fin01 新建草稿 v4（change_summary 必填校验生效）→ 保存（If-Match）→ 校验 validated → 发布 published | ✅ | 04_publish_done.png |
| 5 | Runtime 详情（rt-fin-01）配置 tab：vision fail-closed 面板（「该模型不支持图片输入（mock-small）」+ 企微回执原文 + provider.vision 指引）与 Profile 内联面板**共存**；manifest 3 行（SOUL.md v1 8f111155d945… / AGENTS.md v1 745291ef5976… / skills/invoice-lookup/SKILL.md v1 03992e9df905…）；继承链 公司默认 v2 → 财务组模板 v2 → Runtime 覆盖 v4；拼装提示词 920/65536 字符 | ✅ | 05a_runtime_vision_panel.png、05b_runtime_profile_panel.png |
| 6 | Channel 列表 vision 列显示「不支持图片输入」（chan-wecom 绑定 rt-fin-01 生效配置） | ✅ | 06_channel_list_vision.png |
| 7 | 新建 Channel 企微创建预填：类型=企业微信（wecom），长连接地址**实际值** wss://openws.work.weixin.qq.com（非占位符），密钥环境变量 FA_WECOM_BOT_SECRET，vision 未知提示 + 白名单 fail-closed 文案均在 | ✅ | 07_channel_create_wecom_prefill.png、07a_wecom_prefill_field.png |

冒烟备注：
- 已发布版本行无「编辑」按钮（版本不可变，正确行为）；编辑器截图用 v5 草稿（未发布）。
- Profile 下拉插入按钮路径由 DEF-017/profileInline 单测覆盖（592 内）；浏览器侧用 textarea 直接编辑走真实 保存→校验→发布→内联 管线。
- 冒烟产生的 mock 状态（v2~v5 草稿/发布）仅在内存 MSW，页面重载即重置，不落仓库。

## 5. 收尾

- dev server 进程树（775→783→889→890）已 kill，端口 5173 验证释放（curl 000）。
- **未 push**：main 领先 origin/main（合并前 13 + 合并提交 + 证据提交）。
- 截图 12 张 + 三门禁日志 + 本报告归档于本目录，随证据提交入仓。