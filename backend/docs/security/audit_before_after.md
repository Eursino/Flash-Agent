# SEC-005：写操作审计 before/after hash 口径

> 本文由 `scripts/audit/gen_audit_matrix.py` 从源码 AST 生成（勿手改表格，改代码后重跑）。

需求：操作日志含 `actor / action / target / before hash / after hash / IP / request_id / result`。
补证轮审计结论：「字段齐全，但 `before_sha256`/`after_sha256` 多为 null」——本文定义**不再有
null 的口径**，并把每个写端点接到哪条审计、如何取前后态固定下来。

## 口径

| 场景 | `before` | `after` | 说明 |
|---|---|---|---|
| 创建 / 首次登记 / 首次签发 | `{"exists": false}`（`NO_PRIOR_VALUE`） | 资源快照 | 无旧值不是「省略」，而是显式语义快照 |
| 更新（PATCH/PUT） | 变更前快照 | 变更后快照 | 前后哈希必须不同（相同即视为没抓到变更） |
| 删除 / 注销 / 解绑 | 删除前快照 | `{"exists": false}`（`NO_POST_VALUE`） | 目标已不存在 |
| 命令（登录/登出/校验/发布/应用/对账/发现/发送/审批…） | 迁移前状态 | 迁移后状态 | 没有「资源新增/删除」，但有明确的状态迁移 |
| 失败 / 拒绝 | 决策前状态 | 拒绝后的状态与错误码 | 失败路径同样必须留痕并提交 |

- 哈希：`sha256(json.dumps(value, ensure_ascii=False, sort_keys=True))`，由
  `console/services/audit_service.py::content_hash` 统一计算。
- **敏感值永不进审计**：密钥明文/密文、设备明文凭证、会话 token 一律不落；只记元数据
  （name / key_version / credential_id / fingerprint）。
- 失败路径（`ApiError` 抛出前）的审计必须显式 `db.commit()`，否则依赖层 rollback 会把它丢掉。
- 新加写端点要求：至少一条 `record_audit(...)`，且显式给 `before=`/`after=`
  （`tests/test_sec005_audit_before_after.py::test_no_record_audit_site_omits_before_after`
  会在漏项时失败）。

## 逐端点矩阵

| 方法 | 端点 | 处理函数 | 审计 action | before | after |
|---|---|---|---|---|---|
| POST | `/auth/login` | `login` | auth.login | ✓ | ✓ |
| POST | `/auth/logout` | `logout` | auth.logout | ✓ | ✓ |
| POST | `/runtimes/{runtime_id}/config:apply` | `apply_config` | backup.create<br>config.apply.request<br>config.template.create<br>config.version.create<br>config.version.publish<br>config.version.validate<br>confirmation.consume<br>confirmation.denied<br>operation.create<br>operation.upgrade_skip_backup | ✓ | ✓ |
| POST | `/runtimes/{runtime_id}/config:rollback` | `rollback_config` | backup.create<br>config.rollback.request<br>config.template.create<br>config.version.create<br>config.version.publish<br>config.version.validate<br>confirmation.consume<br>confirmation.denied<br>operation.create<br>operation.upgrade_skip_backup | ✓ | ✓ |
| POST | `/config-templates` | `create_template` | config.template.create | ✓ | ✓ |
| PATCH | `/config-templates/{template_id}` | `patch_template` | config.template.update | ✓ | ✓ |
| DELETE | `/config-templates/{template_id}` | `delete_template` | config.template.delete | ✓ | ✓ |
| POST | `/config-versions` | `create_version` | config.version.create | ✓ | ✓ |
| PATCH | `/config-versions/{version_id}` | `patch_version` | config.version.update | ✓ | ✓ |
| POST | `/config-versions/{version_id}/validate` | `validate_version` | config.version.validate | ✓ | ✓ |
| POST | `/config-versions/{version_id}/publish` | `publish_version` | config.version.publish | ✓ | ✓ |
| POST | `/confirmations` | `create_confirmation` | confirmation.create | ✓ | ✓ |
| POST | `/confirmations/{confirmation_id}/confirm` | `confirm_confirmation` | confirmation.confirm | ✓ | ✓ |
| POST | `/enroll/runtime` | `enroll_runtime` | config.template.create<br>config.version.create<br>config.version.publish<br>config.version.validate<br>runtime.enroll | ✓ | ✓ |
| POST | `/enroll/node` | `enroll_node` | node.enroll | ✓ | ✓ |
| POST | `/devices/rotate` | `rotate_device` | device.credential.rotate | ✓ | ✓ |
| POST | `/nodes` | `create_node` | node.create | ✓ | ✓ |
| POST | `/runtimes` | `create_runtime` | runtime.create | ✓ | ✓ |
| PUT | `/runtimes/{runtime_id}/tags` | `replace_runtime_tags` | runtime.tags.update | ✓ | ✓ |
| DELETE | `/runtimes/{runtime_id}/tags/{tag}` | `delete_runtime_tag` | runtime.tags.delete | ✓ | ✓ |
| DELETE | `/runtimes/{runtime_id}` | `revoke_runtime` | runtime.revoke | ✓ | ✓ |
| POST | `/nodes/{node_id}/enrollment` | `issue_node_enrollment` | node.enrollment.issue | ✓ | ✓ |
| POST | `/runtimes/{runtime_id}/enrollment` | `issue_enrollment` | runtime.enrollment.issue | ✓ | ✓ |
| POST | `/runtimes/{runtime_id}/config:correct` | `correct_drift` | config.template.create<br>config.version.create<br>config.version.publish<br>config.version.validate<br>（动态，见 _audit 调用） | ✓ | ✓ |
| POST | `/maintenance/metrics:purge` | `purge_metrics` | metrics.purge | ✓ | ✓ |
| POST | `/runtime-groups` | `create_group` | （动态，见 _audit 调用） | ✓ | ✓ |
| DELETE | `/runtime-groups/{group_id}` | `delete_group` | （动态，见 _audit 调用） | ✓ | ✓ |
| POST | `/runtime-groups/{group_id}/members` | `add_members` | （动态，见 _audit 调用） | ✓ | ✓ |
| DELETE | `/runtime-groups/{group_id}/members` | `remove_members` | （动态，见 _audit 调用） | ✓ | ✓ |
| POST | `/runtime-groups/{group_id}/publish` | `batch_publish` | config.template.create<br>config.version.create<br>config.version.publish<br>config.version.validate<br>（动态，见 _audit 调用） | ✓ | ✓ |
| POST | `/runtime-groups/{group_id}/canary` | `create_canary` | config.template.create<br>config.version.create<br>config.version.publish<br>config.version.validate<br>（动态，见 _audit 调用） | ✓ | ✓ |
| POST | `/canary/{canary_id}/advance` | `advance_canary` | config.template.create<br>config.version.create<br>config.version.publish<br>config.version.validate<br>（动态，见 _audit 调用） | ✓ | ✓ |
| POST | `/config-import` | `import_config` | config.template.create<br>confirmation.consume<br>confirmation.denied<br>（动态，见 _audit 调用） | ✓ | ✓ |
| POST | `/runtimes/{runtime_id}/tests` | `create_test` | test.run.create | ✓ | ✓ |
| POST | `/operations/{operation_id}/reconcile` | `reconcile_operation` | operation.reconcile.request | ✓ | ✓ |
| POST | `/runtimes/{runtime_id}/operations` | `create_operation` | backup.create<br>confirmation.consume<br>confirmation.denied<br>operation.create<br>operation.upgrade_skip_backup | ✓ | ✓ |
| POST | `/backups` | `create_backup` | backup.create | ✓ | ✓ |
| POST | `/profiles` | `create_profile` | （动态，见 _audit 调用） | ✓ | ✓ |
| PATCH | `/profiles/{profile_id}` | `patch_profile` | （动态，见 _audit 调用） | ✓ | ✓ |
| DELETE | `/profiles/{profile_id}` | `delete_profile` | （动态，见 _audit 调用） | ✓ | ✓ |
| POST | `/profiles/{profile_id}/artifacts` | `create_artifact` | （动态，见 _audit 调用） | ✓ | ✓ |
| POST | `/profiles/{profile_id}/artifacts/{artifact_id}:publish` | `publish_artifact` | （动态，见 _audit 调用） | ✓ | ✓ |
| POST | `/provider-presets/discover-models` | `discover_provider_models` | provider.preset.discover_models | ✓ | ✓ |
| POST | `/provider-presets` | `create_provider_preset` | （动态，见 _audit 调用） | ✓ | ✓ |
| PATCH | `/provider-presets/{preset_id}` | `patch_provider_preset` | （动态，见 _audit 调用） | ✓ | ✓ |
| DELETE | `/provider-presets/{preset_id}` | `delete_provider_preset` | （动态，见 _audit 调用） | ✓ | ✓ |
| POST | `/mcp-servers` | `create_mcp_server` | confirmation.consume<br>confirmation.denied<br>（动态，见 _audit 调用） | ✓ | ✓ |
| PATCH | `/mcp-servers/{server_id}` | `patch_mcp_server` | confirmation.consume<br>confirmation.denied<br>（动态，见 _audit 调用） | ✓ | ✓ |
| DELETE | `/mcp-servers/{server_id}` | `delete_mcp_server` | confirmation.denied<br>（动态，见 _audit 调用） | ✓ | ✓ |
| POST | `/mcp-servers/{server_id}/discover` | `discover_mcp_tools` | （动态，见 _audit 调用） | ✓ | ✓ |
| POST | `/channels` | `create_channel` | （动态，见 _audit 调用） | ✓ | ✓ |
| PATCH | `/channels/{channel_id}` | `patch_channel` | （动态，见 _audit 调用） | ✓ | ✓ |
| DELETE | `/channels/{channel_id}` | `delete_channel` | （动态，见 _audit 调用） | ✓ | ✓ |
| POST | `/channels/{channel_id}/connect` | `channel_connect` | （动态，见 _audit 调用） | ✓ | ✓ |
| POST | `/channels/{channel_id}/test` | `channel_test` | （动态，见 _audit 调用） | ✓ | ✓ |
| POST | `/channels/{channel_id}/send` | `channel_send` | （动态，见 _audit 调用） | ✓ | ✓ |
| POST | `/channels/{channel_id}/approve` | `channel_approve` | （动态，见 _audit 调用） | ✓ | ✓ |
| PUT | `/runner-policy` | `put_runner_policy` | config.template.create<br>config.version.create<br>config.version.publish<br>config.version.validate<br>runner.policy.draft | ✓ | ✓ |
| POST | `/runner-policy/publish` | `publish_runner_policy` | config.template.create<br>config.version.create<br>config.version.publish<br>config.version.validate<br>runner.policy.publish | ✓ | ✓ |
| POST | `/runner-policy/test` | `test_runner_policy` | config.template.create<br>config.version.create<br>config.version.publish<br>config.version.validate<br>runner.policy.test | ✓ | ✓ |
| POST | `/secrets` | `create_secret` | （动态，见 _audit 调用） | ✓ | ✓ |
| POST | `/secrets/{secret_id}/rotate` | `rotate_secret` | confirmation.consume<br>confirmation.denied<br>（动态，见 _audit 调用） | ✓ | ✓ |
| POST | `/secrets/{secret_id}:reveal` | `reveal_secret` | （动态，见 _audit 调用） | ✓ | ✓ |
| DELETE | `/secrets/{secret_id}` | `delete_secret` | confirmation.consume<br>confirmation.denied<br>（动态，见 _audit 调用） | ✓ | ✓ |
| POST | `/secrets:rekey` | `rekey_secrets` | confirmation.consume<br>confirmation.denied<br>（动态，见 _audit 调用） | ✓ | ✓ |
| POST | `/secret-bindings` | `create_binding` | （动态，见 _audit 调用） | ✓ | ✓ |
| DELETE | `/secret-bindings/{binding_id}` | `delete_binding` | （动态，见 _audit 调用） | ✓ | ✓ |
| POST | `/runtimes/{runtime_id}/tests/cases/{case_id}` | `run_test_case` | test.case.run.create | ✓ | ✓ |
| POST | `/users` | `create_user` | user.create | ✓ | ✓ |
| PATCH | `/users/{user_id}` | `patch_user` | user.update | ✓ | ✓ |

共 70 个写端点。
