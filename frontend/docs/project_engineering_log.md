
## 2026-11-25 W2-6 Skill 资源化前端（SKILL-006）
- 分支 v1.1/w2-5；commits d8ffa13 → b885f8c → 0549fd9 → a009b54（基线 d68c06c）
- 契约一致：OpenAPI 108 paths @ sha256 247b6eff…（docs/contracts 与 tests/contract-snapshot 双份一致）；publish 请求体 ConfigVersionPublish.acknowledge_privileged_skills；挂载 GET/PUT /api/v1/profiles/{id}/skills（PUT maxItems 64）
- 数据层：profileInline.ts 绑定解析镜像（latest=最大已发布版、pinned 仅 published；D3 legacy 残留 validate fail-closed + publish 409 SKILL_LEGACY_BACKFILL_REQUIRED；merge 路径冲突 409 SKILL_PATH_CONFLICT；privileged_ack_digest=sha256 排序 skill/version/manifest 三元组）；ConfigBody.profile.skill_files wire；MSW publish ack 门禁 409 SKILL_PRIVILEGED_ACK_REQUIRED（写前拒绝）+ configSkillSnapshots 冻结 + configPrivilegedAcks 三列（Console 内部，不进 wire，ADR-002）；validate errors/issues 双写（MINOR-2）
- UI：ProfileEditorView SKILL 页签改「绑定技能」面板（多选挂载/上下移排序 sort_order=(idx+1)*10/版本模式 latest|pinned 懒加载已发布版/启停/卸载确认/legacy 回填提示）；ConfigPublishView privileged 二次确认对话框（列 slug+版本+风险，取消即中止，确认后带 acknowledge_privileged_skills=true 重发）+ legacy 409 回填引导
- 三门禁：vitest 635 passed (635)（新增 D3 拒绝、privileged ack 门禁两用例；原 5 处 legacy 断言按 D3 对齐）；vue-tsc --noEmit + vite build ✓；eslint ✓（no-control-regex 两处为逐字镜像后端校验的豁免）
- 环境备注：worktree 缺 .env 致 DEMO_PASSWORD 未定义（49 例假失败）→ 软链主仓 .env/.env.production（未跟踪，不入库）
- 禁做项遵守：未做浏览器旅程自验（归 W2-7）
