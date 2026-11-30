# 工程日志：v1.3.1 WECOM-SECRET-REF（t_7a966914）

## 时间线（2026-11-30）

- 08:55 从 `origin/main@79e1dcb` 建独立 worktree + 分支 `v1.3.1/wecom-secret-ref`
  （未动 main；主工作目录正处于兄弟卡的合并冲突态，全程未触碰）。
- 09:00 核实根因：`runtime/channels/manager.py::_resolve_secret` 仅读容器 env；
  `shared/protocols/provisioning.py::ENV_KEYS` 无 `FA_WECOM_*`。
- 09:05 复用既有 SecretRef 基础设施（`runtime/secret_ref.py` +
  `runtime/config_store.py::secret_values` + `console/services/secret_injection.py`），
  确定方案乙落点：通道 settings `bot_secret_ref` ↔ CONFIG_FETCH `secrets` map。
- 09:20 Runtime 改造完成：ref 优先 / fail-closed / 旧 secret_env 回落；通道收敛指纹
  并入凭据指纹（覆盖「同 settings 轮换密钥」）。
- 09:25 Console 改造完成：注入全集、审计、发布/写入校验、provider-secrets 放行集合。
- 09:35 新增证伪矩阵 11 例；首轮单测 11 passed。
- 09:40 基线 A/B：把用例拷入 `79e1dcb` 的 detached worktree → 9 failed / 2 passed；
  修复树 11 passed（未修复前的两条为既有基础设施属性：secret_env 兼容、0600 落盘）。
- 09:42 定向回归 8 个相关套件：103 passed / 1 skipped / 0 failed。
- 09:45 契约重导：112 paths，仓库副本 + 项目级副本 md5 `5ef05f3b…`；部署指南 07
  三副本（后端仓库 / 项目 docs / 前端 docs）md5 `c55ffdce…`。
- 09:50 凭据扫描：secret_values=6 / hits=0 / verdict=NONE。
- 09:52 检查点 commit `620d899`（只 add 本卡 13 个路径；`var/` 未入库）。
- 09:55 全量 PG 矩阵（`-m "not sqlite_only"`，独立 schema/用例）→ 见证据 README §4。

## 关键决策

1. **不复用通道行上的 `secret_ref_id` 绑定**：本卡契约明确要求在 channel settings 单一
   契约源新增 `bot_secret_ref`（前端表单/OpenAPI 同源）；旧绑定保持「仅展示名称」语义，
   避免同一通道出现两个凭据来源说不清。
2. **指纹并入凭据哈希而不是每次 apply 都重建**：`_settings_fingerprint` 语义保持不变，
   新增 `_credential_fingerprint`（sha256 截断、不可逆、不进日志），只有凭据真的变了
   才 `_stop`+`_start`；否则每次 CONFIG_FETCH 都会打断长连接。
3. **审计口径**：CONFIG_FETCH 注入写 `secret.inject`（runtime 身份，ref/来源/key_version），
   与 `provider-secrets:resolve` 的 `secret.resolve` 区分；两处均无明文。
4. **不碰 provisioning `ENV_KEYS`**：方案乙的前提就是容器 env 零变更；白名单保持 9 键。
5. **发布侧也 fail-closed**：`secret_ref_issues` 把不存在的 channel ref 变成
   `CONFIG_INVALID`（409），与 provider 引用同口径，避免「配了不生效」上线。

## 已知边界

- 「轮换即时生效」的实现边界是**下一次 CONFIG_FETCH 注入**：本卡证明注入值变化后
  Runtime 会重建连接（指纹生效）；密钥轮换本身不产生新配置版本，触发下次 CONFIG_FETCH
  仍是 Console 既有发布/下发流程（未在本卡新增主动推送，避免扩大范围）。
- `channel.secret_ref_id` 旧绑定未自动迁移为 `bot_secret_ref`；迁移策略与前端表单由
  后续卡片处理（本卡不静默改写用户配置）。
- 前端 `tests/contract-snapshot/openapi.json` 属 FE 仓库自有快照（111 paths），
  按分工由前端卡刷新；后端本卡只保证仓库副本与项目级副本一致。
