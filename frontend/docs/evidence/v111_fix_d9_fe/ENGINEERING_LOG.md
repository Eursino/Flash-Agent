# [v1.1.1][FIX-D9-FE] 通道用户白名单「留空=允许所有人」工程日志

- **任务**：t_606b3823（frontend_dev）
- **分支**：`v1.1.1/fix-d9-fe`，基线 frontend main **25b96e8**
- **修复提交**：**cf39e48**（7 文件，+347/-26；哈希见 git log，未 push）
- **证据提交**：本目录（哈希见 git log）
- **需求出处**：`docs/requirements_v1.1.1.md` D9 —— 人类裁决 2026-11-27，明确覆盖原
  AUD-004/需求 §6.4「禁止默认任意用户」fail-closed 默认（安全权衡已告知，人类选 B）。
- **后端对位卡**：FIX-D9（t_54400bc3，backend_dev，运行中）——`runtime/channels/wecom.py`
  入站放行语义 + Console 契约/审计由该卡落地；本卡只做前端，禁触碰后端。

## 1. 根因

D9 的前端缺陷是**文案误导**，不是写端行为缺陷：

1. 通道编辑表单用户白名单提示、页面描述、列表 tooltip 三处均写「留空 = 未配置
   （fail-closed）：拒绝全部入站，回复『通道未配置允许用户，请联系管理员』。生产必须显式配置」，
   与人类裁决后的新语义（留空=允许所有人）直接矛盾，会诱导管理员做不必要的强制配置。
2. `channelContract.ts` 镜像与 FE 契约快照（`tests/contract-snapshot/openapi.json`）的
   `allowed_users.description` 同为旧 fail-closed 文案；MSW settings-schema 经
   `resources.ts` 复用 `channelContract` 单源，旧文案随之透出到 mock API。
3. **必填校验核查：不存在**。写端自 M-1 起就接受显式空列表（normalize 只校验条目形状、
   不注入默认值），`validateChannelForm` 对 `allowed_users: []` / 未提交均返回无错误，
   ChannelView 表单 rules 无 allowed_users 必填项。故「如有必填校验放开」一项无需代码改动，
   由回归守卫用例③固化（基线即 GREEN）。
4. 运行期「空=拒全部入站」是后端 `wecom.py` 行为，前端 MSW 无独立入站消息过滤模拟；
   FE 侧 MSW 镜像范围 = settings-schema 契约 description（单源自动同步）+ 写端接受 `[]`
   并原样落库（用例 C③ 以真实 MSW × 真实 client 实证）。入站放行语义本身由后端卡证伪。

## 2. 修复清单（cf39e48）

| 文件 | 改动 |
| --- | --- |
| `src/views/ChannelView.vue` | 页面描述 / 编辑表单提示（新增 `data-test="allowed-users-hint"`）/ 列表 tooltip 三处改「留空=允许所有人；添加用户=仅白名单内用户可访问」；空白名单 tooltip 兜底文案「未配置（拒绝全部入站）」→「允许所有人」；头注释同步 |
| `src/utils/channelContract.ts` | `allowed_users.description` 改新语义（wecom/web/other 三类型共用单源）；模块语义注释同步；**形状约束不动**（default `[]`、max_items 500、item ≤128、不 trim） |
| `src/utils/validation.ts` | 仅注释同步（无必填校验可放开，行为不变） |
| `tests/contract-snapshot/openapi.json` | FE 契约快照 `allowed_users.description` 同步（wecom/web/other × 外层/schema 内层共 6 处） |
| `tests/channelContract.test.ts` | 护栏头注释记录 D9 快照刷新缘由；用例标题语义同步 |
| `tests/validation.test.ts` | 用例标题语义同步（断言行为不变） |
| `tests/channelWhitelistD9.test.ts` | **新增** 9 例证伪回归（详见 §3） |

**契约同步口径**：FE 快照按人类裁决先行刷新；monorepo 权威契约
`docs/contracts/openapi.json` 仍为旧文案（后端 FIX-D9 运行中，本卡禁触碰），
合入时由契约同步流程对齐。漂移护栏读 **FE 仓内快照**（N-7 起不依赖仓库外可变路径），
本卡内「镜像 ≡ 快照」逐键一致继续强制。`src/` 全量 grep 旧误导文案
（拒绝全部入站 / 未配置允许用户 / 生产必须显式配置 / 未配置（fail-closed））= **0 残留**。

## 3. 证伪 A/B（baseline_ab_25b96e8.txt）

同一测试文件 `tests/channelWhitelistD9.test.ts`（9 例）：

- **A 基线 RED**：隔离 worktree `t_606b3823_base`（detached 25b96e8，node_modules/.env
  软链主仓）→ **6 failed | 3 passed**。失败原因逐条为文案/契约语义断言失败
  （如 tooltip 期望「用户：允许所有人」实得「未配置（拒绝全部入站）」），非环境墙。
  3 个基线即绿的是写端回归守卫（③④：写端行为本就正确，仅文案误导）。
- **B 修复 GREEN**：修复提交 cf39e48 上复跑 → **9 passed (9)**。

用例矩阵：

| # | 类别 | 断言 | 基线 |
| --- | --- | --- | --- |
| A① | 证伪 | 真实 MSW × 真实 client：wecom/web/other settings-schema description 新语义、旧文案清零；形状约束（default []/max_items 500）不变；cli 无白名单键 | RED |
| A① | 证伪 | CHANNEL_SETTINGS_CONTRACT 镜像单元同源新语义 | RED |
| B② | 证伪 | 页面描述新语义、旧误导清零 | RED |
| B② | 证伪 | 编辑表单提示逐字「留空=允许所有人；添加用户=仅白名单内用户可访问」 | RED |
| B② | 证伪 | 空白名单通道列表 tooltip =「用户：允许所有人；群：不限制」 | RED |
| B④ | 守卫 | 非空白名单 tooltip 不变（zhang.san, li.si / finance-group-01） | GREEN |
| C③ | 守卫 | UI 编辑清空 → 保存成功 → PATCH 落库 [] → tooltip 转「允许所有人」 | GREEN |
| C③ | 守卫 | API 创建空白名单：MSW 接受并落库 []（读回一致） | GREEN |
| C③ | 守卫 | validateChannelForm 空/未提交白名单无必填错误；非空仍走条目形状校验 | GREEN |

挂载范式与 runtimeDetailView.test.ts 一致：createApp + 真实路由 + 真实登录 + 真实 MSW
（auth/resources/config/ops/admin/device 全域 handler，onUnhandledRequest:'error'）；
种子通道深快照 beforeEach/afterEach 还原，避免跨用例污染。

## 4. 三门禁数字（全部在提交树 cf39e48 新鲜实跑）

| 门禁 | 基线 25b96e8 | 修复 cf39e48 | 证据 |
| --- | --- | --- | --- |
| vitest 全量 | **724 passed (724)**，38 文件，rc=0（纯基线，D9 套件临时排除） | **733 passed (733)**，39 文件，rc=0（+9 全绿） | baseline_vitest_full.txt / gate_vitest_full.txt |
| build（vue-tsc --noEmit && vite build） | — | **rc=0**：vue-tsc 0 错误 + vite 1828 modules / 18.23s | gate_build.txt |
| eslint | 0 errors / 8 warnings | **rc=0，0 errors / 8 warnings**（与基线逐条一致：ProfileEditorView.vue ×4、RuntimeDetailView.vue ×4，均非本卡文件，无新增告警） | baseline_eslint.txt / gate_eslint.txt |

「全 0」口径：vitest 0 failed、build/vue-tsc 0 error、eslint 0 error。
8 条 warning 为基线既有（vue/multiline-html-element-content-newline），不在本卡范围，
基线/修复两侧日志逐条一致，未新增。

## 5. 安全策略变更记录（审计标注）

- **变更**：企微通道用户白名单默认语义 fail-closed（空=拒全部入站）→ **默认放行**
  （空=允许所有人；非空=仅白名单）。
- **授权**：人类裁决 2026-11-27（requirements_v1.1.1.md D9），安全权衡已告知，
  明确覆盖 AUD-004/需求 §6.4。非工程师自行放宽。
- **不变项**：白名单条目形状约束（≤128 字符、≤500 项、不 trim）；allowed_groups
  空=不限制群；高危审批 approvers 限制（F3，不在本卡）；require_mention 等其它闸门。
- 后端侧策略变更审计由 FIX-D9（t_54400bc3）记录。

## 6. 纪律与过程

- 只 add 本卡路径（7 文件）；未 push；main 未动；未触碰后端仓库/monorepo 契约。
- **崩溃恢复**：前次 run（448）rate_limited 中断，遗留未提交 WIP 于隔离 worktree
  t_606b3823。本 run 逐文件审查 diff 后接管：核对受测文件最终 mtime（03:39:54–03:42:48）
  早于全部前次门禁日志（03:43–03:45），确认无「改写后未复跑」残留；随后提交 cf39e48，
  并在提交树**全部复跑**三门禁 + D9 单套件取新鲜证据（本目录 gate_* 与 A/B B 侧均为
  提交后实跑，不盲引前次日志）。
- 基线全量基数 724 为本次对基线隔离 worktree 实测（不引用旧卡过期总数）。
- 检查点：修复 commit（cf39e48）→ 门禁复跑 → 证据 commit，逐段落盘。