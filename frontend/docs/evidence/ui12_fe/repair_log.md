# M-09 FE 契约镜像同步修复日志（t_e5d35f5e 精准接力）

日期：2026-11-24（UTC）
执行：frontend_dev
前序：t_d8199fa0（M-09 FE 主体，HEAD=7891187 时 build/lint 绿，vitest 473/475）
本卡起点 HEAD：0db6fbc（SEC-007 配套 a5bd65e/f2ccac4 与部署文档 a43f850/0db6fbc 已先行落库）

## 1. 症状

`tests/channelContract.test.ts`（channelContract ≡ OpenAPI x-channel-settings-contract 逐键漂移护栏）2 例失败：

1. `每个类型的键集 / 类型 / 默认值 / 范围 / deprecated 标记一致`
   —— `wecom.allowed_users.description` 漂移（web/other 复用同一 spec，同源漂移；测试在首个 mismatch 即中止）。
2. `settings-schema 响应镜像与内联契约深度相等（含 JSON Schema 片段）`
   —— 除上述 description 外，后端契约新增 `creation_defaults` 段（4 个通道类型均有），FE payload 未输出。

修复前失败留档：`vitest_before.txt`（2 failed | 13 passed，含完整 diff）。

## 2. 权威契约核对（终端直读，防 stale）

- 权威源：`backend/flash-agent-backend/docs/contracts/openapi.json`
  md5 = `f75af13c05ea2c1f20a9278c54f5cb0e`
- monorepo 根副本 `docs/contracts/openapi.json`（护栏测试实际读取路径）md5 逐字节一致。
- 契约快照：`contract_backend_snapshot.json`（x-channel-settings-contract 全文，md5 = `c1e519aae8b4fa1d51932ad1e058537a`）。
- 后端单源语义核对：`shared/protocols/channel_schema.py`
  - `allowed_users` description 改为 fail-closed 口径（需求 §6.4）：留空 = 未配置，运行期拒绝全部入站并回执「通道未配置允许用户，请联系管理员」。
  - 新增**两层默认值**：`default/defaults` = 运行期合并语义（"" 有含义）；`creation_default/creation_defaults` = 创建期默认层，仅 Console 新建表单预填，不参与运行期合并、服务端创建不自动注入。
  - `creation_default` 显式声明仅 2 键：`wecom.long_connection_url = WECOM_OFFICIAL_LONG_CONNECTION_URL`（wss://openws.work.weixin.qq.com）、`wecom.outbound_url = ""`（显式写空）；其余键回落运行期 default（`channel_settings_creation_defaults`）。
  - `channel_settings_contract()` 每类型输出 `{keys, defaults, creation_defaults}`。

## 3. 修复内容（仅 src/utils/channelContract.ts，+38/-3）

1. `WECOM_KEYS.allowed_users.description` 逐字同步 fail-closed 文案（web/other 经共享引用自动同步；JSON Schema 片段 description 由 specJsonSchema 同源带出）。
2. `ChannelSettingSpec` 增 `creation_default?: unknown`（undefined ≡ 后端 CREATION_DEFAULT_UNSET 哨兵）。
3. 新增导出常量 `WECOM_OFFICIAL_LONG_CONNECTION_URL`（镜像后端单源，注释注明漂移护栏强制同步）。
4. `wecom.long_connection_url` 增 `creation_default: WECOM_OFFICIAL_LONG_CONNECTION_URL`；`wecom.outbound_url` 增显式 `creation_default: ''`。运行期 `default` 均不变（"" 语义不受影响）。
5. 新增 `channelCreationDefaults()`（镜像 `channel_settings_creation_defaults`：运行期默认叠加创建期覆盖，数组深拷贝）。
6. `channelSettingsSchemaPayload()` 每类型增 `creation_defaults` 段（mock GET /channels/settings-schema 经 resources.ts 复用自动同步）。
7. 模块头注释更新：allowed_users fail-closed 语义 + 两层默认值文档（原「空列表 = 不限制（非 fail-closed）」表述已过时）。

未动：normalize/coerce 写入端语义（后端未变，13 例行为测试原样通过）、ChannelView 表单逻辑、M-09 主体、并行卡在途文件。
备注：ChannelView 新建表单目前以 `channelDefaults`（运行期层）初始化；后端意图是新建预填用 `creation_defaults`（企微官方网关免手填）。属 UI 行为变更，超出本收尾卡范围，未实施——如需跟进建议另开卡。

## 4. 三门禁（本卡工作树 = HEAD 0db6fbc + 仅本卡单文件改动，纯状态）

| 门禁 | 命令 | 结果 | 证据 |
| --- | --- | --- | --- |
| vitest 全量 | `npm test` | rc=0，**507/507 过**（27 文件；含本卡修复的 2 例；总数较前序 475 增长系并行卡 SEC-007 等新增测试） | vitest_full.txt |
| build | `npm run build`（vue-tsc --noEmit + vite build） | rc=0（chunk >500kB 为既有体积提示，非错误） | build.txt |
| lint | `npm run lint` | rc=0，0 errors / 4 warnings | lint.txt |

lint 4 warnings 均为 `src/views/RunnerPolicyView.vue`（M-09 主体文件）既有 vue/multiline-html-element-content-newline 提示：经 git stash 对照，HEAD 无本卡改动时同样 4 条，非本卡引入。

## 5. 提交口径

- 仅 add 本卡路径：`src/utils/channelContract.ts` + `docs/evidence/ui12_fe/`；禁 git add -A；未 push。
- 证据日志按仓库惯例 `.txt` 入库（.gitignore 排除 *.log）。
- 提交哈希见 git log（本文件不自我引用归档 commit）。
