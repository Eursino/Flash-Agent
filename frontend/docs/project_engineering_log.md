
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
