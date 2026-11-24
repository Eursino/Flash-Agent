# Profile 口径对齐（t_e8b3677c / t_0977225d / t_8b04c039）— 前端归档

日期：2026-11-24（UTC）
代码提交：`2141b9c` `feat(ui): Profile 生效口径对齐 body.profile（t_e8b3677c 契约放开）`（main，未 push）
归档提交：本目录（docs(evidence)）

## 背景

后端 t_e8b3677c 放开配置 `body.profile`：发布配置版本时 Console 把 Profile **已发布**的
SOUL/AGENTS/Skills 内联进版本快照（manifest 逐条记 `kind/path/version/sha256`），随配置下发
注入对话 system_prompt；回滚配置版本即回滚 Profile。前端原「Profile 不属于配置 body /
插入会被拒绝」口径作废，本卡完成 UI 文案 / schema 帮助 / mock 同源镜像 / 手册修订与测试。

## 代码提交内容（8 文件，+948/-28）

| 文件 | 改动 |
|---|---|
| src/components/ConfigBodyEditor.vue | schema 帮助新增 profile 段；「插入 profile 引用」写入 `{ profile: { profile_id } }`（旧 profile_ref 假键作废）；内联生效口径文案 |
| src/views/ConfigPublishView.vue | 发布成功后展示 Profile 内联 manifest 面板（名称/拼装字符数/manifest 表） |
| src/views/RuntimeDetailView.vue | 生效配置追加 Profile 内联面板；**hunk 级提交**：仅本卡 5 hunk（+58），SEC-007 在途 4 hunk 排除（工作区保留不动） |
| src/mocks/handlers/config.ts | validate 预检 + publish 内联，与后端同源镜像（未发布/手写/超限拒绝） |
| src/utils/profileInline.ts | 新增：发布期内联纯函数镜像（profile_inline_service / profile_prompt / providers 逐字同源） |
| tests/profileInline.test.ts | 新增 15 用例（拼装/自述行/截断/整段替换 + 真实 MSW 发布链路 8 例） |
| tests/configPublishDef017.test.ts | Profile 插入用例改写为新口径（body.profile 引用 + 内联文案断言） |
| tests/configSchemaValidation.test.ts | 五键→六键用例改写 + profile 说明断言 |

类型（ConfigProfileBlock/ProfileManifestEntry）与 PROFILE_SCHEMA 已先行入库（HEAD 2a24c0d 之前），本卡不重复提交。

## 三门禁（纯状态复跑 @ 2141b9c，2026-11-24 08:5x UTC）

前序 gate_*.log（06:44）早于最终测试改写（06:48），不可引用 → 在 head_check worktree
（detached @ 2141b9c，node_modules 符号链接主仓）全量重跑。worktree 无 gitignore 的 `.env`，
`VITE_DEMO_PASSWORD` 以进程环境变量从主树 `.env` 注入（值不落日志）。

| 门禁 | 命令 | 结果 | 日志 |
|---|---|---|---|
| 类型+构建 | `npm run build`（vue-tsc --noEmit && vite build） | rc=0，✓ built in 31.89s | gate_build.txt |
| Lint | `npm run lint`（eslint .） | rc=0，0 errors 0 warnings | gate_lint.txt |
| 全量测试 | `npx vitest run` | 22/23 文件过；**454 过 / 2 失败（外部）** | gate_test.txt |
| 本卡定向 | 3 文件 --reporter=verbose | **97/97 全过**（profileInline 15 + def017 23 + schemaValidation 59） | gate_card_tests.txt |

### 2 个外部失败（与本卡无关，干净 HEAD 实证）

`tests/channelContract.test.ts` ×2（wecom.allowed_users 等 description 漂移：
docs/contracts/openapi.json 与生成类型不同步）。同一失败在**未含本卡改动**的干净 HEAD
798b05f 上复现（head_channel_clean_798b05f.txt：2 failed | 13 passed），本卡提交不触及
channelContract / openapi / 生成类型。归属契约/渠道 lane，不在本卡修复。

## 浏览器冒烟检查点（前序 t_0977225d 真实 Mock 环境执行，3/3 PASS）

| # | 检查点 | 截图 |
|---|---|---|
| 1 | 版本编辑「插入 profile 引用」→ body.profile 引用 + 内联生效提示 | profile_insert_ref.png |
| 2 | 发布成功对话框 Profile 内联 manifest 面板（kind/path/version/sha256） | profile_inline_publish_manifest.png |
| 3 | Runtime 详情生效配置 Profile 内联面板 | profile_effective_manifest.png |

截图与 docs/manual_assets/ 交付件 sha256 逐一相同（fd2a5cde… / 73a3dca7… / 7991c3c1…）。

## 手册修订

交付件：`/opt/data/projects/flash-agent/docs/FlashAgent_User_Manual_v1.0.md`（项目级 docs
不在任何 git 仓库内，无法直接提交）。修订内容：3 章 body 六键 / Profile 引用插入 / 校验预检 /
发布 manifest / 生效配置整段替换 / 回滚即回滚 Profile，7.2 测试引用与生产内联区分，
9.3 生效流程（新增），FAQ Q11，文末修订说明；新增 3 截图入附录 D 与 manual_assets/。

 git 记录：
- `FlashAgent_User_Manual_v1.0_snapshot.md` — 修订后手册全文快照（图片相对路径指向交付目录
  manual_assets/，本目录仅含 3 张新增截图；完整 65 张见交付路径）。
- `manual_revision.patch` — 相对修订前版本（FlashAgent_User_Manual_v1.0.tar.gz 内原件，
  2026-11-24 03:02）的 unified diff（135 行）。

## 复现

```bash
cd frontend/flash-agent-frontend
npm run build && npm run lint
npx vitest run   # 需 .env（VITE_DEMO_PASSWORD）；channelContract ×2 为已知外部漂移
npx vitest run tests/profileInline.test.ts tests/configPublishDef017.test.ts tests/configSchemaValidation.test.ts
```
