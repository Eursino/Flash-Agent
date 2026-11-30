# v1.3.1 WECOM-SECRET-REF：企微 BotSecret 改 SecretRef 动态注入（方案乙）

来源：`t_7a966914`（人类确认根因 + 方案乙）。

- 分支：`v1.3.1/wecom-secret-ref`（基线 `origin/main@79e1dcb`；独立 worktree；未 push、未改 main）
- 提交：代码+用例+契约 `620d899`；本证据包+工程日志见后续 commit
- 范围：Console 通道 schema / CONFIG_FETCH 注入与审计 / Runtime 凭据解析与通道收敛；
  **未改** node provisioning `ENV_KEYS` 白名单、未改容器 env、未重启容器

## 0. 根因（已核实）

1. `runtime/channels/manager.py::_resolve_secret` 只按 `secret_env` 从**容器 env** 读值；
2. `shared/protocols/provisioning.py::ENV_KEYS` 白名单仅 9 键、无 `FA_WECOM_*` →
   node 自动 provisioning 出的容器永远拿不到 bot secret → 长连接
   `SECRET_ENV_MISSING` 恒离线；
3. 方案甲（secret 静态塞进容器 env）每加通道都要重启容器，被人类否决。

## 1. 方案乙落实点

| 层 | 文件 | 变更 |
|---|---|---|
| 契约 | `shared/protocols/channel_schema.py` | 企微 settings 新增 `bot_secret_ref`（string，maxLength 128，`secret_reference=true`，默认 `""`）；`secret_env` 保留 |
| Runtime 配置 | `runtime/channels/wecom.py` | `WeComConfig.bot_secret_ref` + `from_settings` 读取 |
| Runtime 凭据 | `runtime/channels/manager.py` | `_resolve_secret` 优先 `bot_secret_ref` → `runtime.secret_ref.resolve_api_key(ref, store.secret_values())`；fail-closed（`SECRET_REF_UNRESOLVED:<ref>`，**绝不**回落 secret_env）；仅无 ref 时回落 `secret_env` |
| Runtime 动态生效 | `runtime/channels/manager.py` | 通道差量指纹并入**凭据指纹**（sha256 截断、不可逆）：同 settings 下密钥轮换/缺失→命中都会 `_stop`+`_start` 重建长连接；同凭据幂等不重建。**注意传播面（审查 MINOR-1）**：「新值到达」以 `CONFIG_FETCH` 为准 —— Console 点「轮换」本身不产生下发，需发布/下发一次配置；本行描述的是**值已变化后** Runtime 的行为 |
| Console 注入 | `console/services/secret_injection.py` | `collect_channel_secret_refs()` + `collect_runtime_secret_refs()`（provider ∪ channel）；`runtime_secret_values`/`unresolved_refs` 改用全集 → CONFIG_FETCH `secrets` map 同口径注入 |
| Console 校验 | `console/services/config_service.py` | `secret_ref_issues` 增 channel ref：不存在→`SECRET_REF_NOT_FOUND`、解不开→`SECRET_REF_DECRYPT_FAILED`（消息以 `bot_secret_ref:` 开头，含 ref 不含明文） |
| Console 写入 | `console/services/resource_service.py` | 通道 create/update 时 `bot_secret_ref` 必须指向真实密钥，否则 400 `SECRET_REF_NOT_FOUND`（引用可填名称或 id） |
| Console 审计 | `console/control/handlers.py` | CONFIG_FETCH 注入逐 ref 写 `secret.inject`（`actor_type=runtime`、`after={ref,source=config_fetch,runtime_id}`、`detail.key_version`；无明文；SEC-005 before/after 显式） |
| Console 边界 | `console/api/routes/runtime_self.py` | `provider-secrets:resolve` 放行集合加入 channel settings ref（仍只放行生效配置引用过的名字） |
| 契约/文档 | `docs/contracts/openapi.json`、`docs/deployment/07_config_secrets.md` | 重导 112 paths（两份 md5 一致）；部署指南 §4.1/§4.2 增 `bot_secret_ref` 解析顺序与 fail-closed 口径（三副本 md5 一致） |

明文边界：配置体/版本快照/导出/日志/快照/审计只出现**引用名**；明文只在 CONFIG_FETCH
一次性 `secrets` 字段交付，Runtime 落 0600 `secrets.json`。

## 2. 证伪（基线红 → 修复绿）

用例：`tests/test_v131_wecom_secret_ref.py`（11 例）。

| 用例 | 基线 `79e1dcb` | 修复 `620d899` |
|---|---|---|
| `test_bot_secret_ref_connects_without_container_env`（无容器 env、ref 注入真连上） | FAILED | passed |
| `test_multiple_channels_resolve_their_own_refs`（多通道各自 ref） | FAILED | passed |
| `test_secret_rotation_rebuilds_connection_with_new_value`（轮换重建 + 幂等不重建） | FAILED | passed |
| `test_unresolved_ref_fails_closed_and_never_falls_back_to_env`（fail-closed） | FAILED | passed |
| `test_legacy_secret_env_still_works_without_ref`（旧 secret_env 兼容） | passed | passed（兼容不回退） |
| `test_injected_secrets_file_is_0600` | passed | passed（既有基础设施） |
| `test_channel_contract_exposes_bot_secret_ref`（schema + OpenAPI 契约） | FAILED | passed |
| `test_runtime_self_allowed_refs_cover_channel_settings` | FAILED | passed |
| `test_config_fetch_injects_channel_bot_secret_and_audits`（注入 + 审计 + 无明文） | FAILED | passed |
| `test_config_fetch_rejects_unresolved_channel_ref`（发布/下发 fail-closed） | FAILED | passed |
| `test_channel_write_rejects_unknown_bot_secret_ref`（写入侧 400） | FAILED | passed |

```
基线 79e1dcb（文件拷入基线 worktree）：9 failed, 2 passed
修复 620d899                          ：11 passed
```

原始日志：`raw/baseline.log`、`raw/after.log`。

## 3. 定向回归（PG）

```
tests/test_wecom_runtime_wiring.py tests/test_channels_scope_limits.py
tests/test_wecom_creation_defaults.py tests/test_def_pv001_provider_secret_ref.py
tests/test_sec005_audit_before_after.py tests/test_openapi_contract_sync.py
tests/test_def001_rollback_body.py tests/test_v131_wecom_secret_ref.py
→ 103 passed, 1 skipped, 0 failed（raw/targeted.log）
```

## 4. 全量 PG 矩阵（唯一发布基线）

```
FA_TEST_DB_DIALECT=postgres -m "not sqlite_only"（192.168.112.55，每用例独立 schema）
2550 passed, 8 skipped, 0 failed, 0 errors in 1542.47s（2558 collected；warnings 1）
MATRIX_EXIT=0
```

原始日志：`raw/pg_matrix.log`、`raw/postgres_matrix.xml`（junit：`errors=0 failures=0
skipped=8 tests=2558`）。

## 5. 契约 md5

```
openapi（112 paths，仓库副本 == 项目级副本）
  5ef05f3b4c8754ff8b73ceb9e9dcf3af

部署指南 07_config_secrets.md 三副本（后端仓库 / 项目 docs / 前端 docs）
  c55ffdcef07cf8889a371f31ffdf8276
```

原始输出：`raw/contract.log`。前端 `contract-snapshot/openapi.json` 属 FE 仓库快照，
按分工由前端卡刷新（见工程日志「已知边界」）。

## 6. 凭据真实值 0

`docs/evidence/v131_wecom_secret_ref/scripts/leak_check.py`：从 `secret/*.env` 取 6 个
口令真值，扫描本卡全部改动文件 + 本 README，`hits=0 verdict=NONE`（raw/leak_check.log）。
用例里的 `wecom-bot-secret-REAL-VALUE` 是**测试假值**，断言范围内不得出现在快照/日志/审计。

## 7. 工程日志

见 `docs/fix_log_backend_v131_wecom_secret_ref_20261130.md`。
