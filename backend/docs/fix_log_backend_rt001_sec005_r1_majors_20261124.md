# 修复说明：RT-001 MAJOR-1（热更新绕过关键字段校验）+ SEC-005 MAJOR-2（channel 失败无审计）R1

| 项 | 值 |
|---|---|
| 卡片 | `t_d5636d12`（[修复] FlashAgent 后端 - RT-001 热更新校验+SEC-005 失败审计） |
| 依据 | `docs/code_review_report_rt001_sec005_r1.md`（本批 2 条 MAJOR + 1 条他卡 MAJOR） |
| 基线 | `main` @ `c3cb947`（RT-001/SEC-005 主体 `8e522e0` + 收尾 `bec7a2c` 均已在 main） |
| 改动范围 | 只改本卡两条 MAJOR 的闭环缺口；MINOR/他卡问题不动（见 §4） |
| 验证 | 隔离 worktree 全量：**982 例 / 980 passed / 0 failed / 2 skipped**（623.4s，exit 0） |

---

## 1. MAJOR-1（RT-001）：关键字段校验只在启动期生效，热更新通道可绕过

### 1.1 根因

审查实测：`shared/protocols/config_schema.py` 的 `required` 只有 `["schema_version", "runner"]`，
**`provider` 不是必填**；模板/版本层用 `partial=True` 校验（递归去掉 required，这是三级继承
需要的），发布与 `CONFIG_FETCH` 用的「完整配置」校验因此也放过了缺 `provider` 的 body；
Runtime 热应用侧只跑契约 Schema。于是：缺 `provider` 的配置在启动期会被
`runtime.startup_validation` 拒绝，但同一条配置经正常业务通道（版本 → 发布 → apply →
CONFIG_FETCH → 热应用）就能生效，执行时静默回落 `FA_PROVIDER_BASE_URL`/内置默认 —— 正是
G-01/RT-001 要消灭的行为，只是从「启动」搬到了「热更新」。

### 1.2 修复：同一校验口径，四处闭环 + 单一实现

1. **契约（`shared/protocols/config_schema.py`）**
   - `RUNTIME_CONFIG_SCHEMA.required` 增加 `provider`；
   - 新增 `critical_config_errors()` / `schema_errors()` / `config_errors()`：**关键字段清单 +
     契约 Schema 的唯一实现**（原来是 `runtime/startup_validation.py` 私有实现，Console 无法复用，
     正是口径分叉的根源）。
2. **Runtime 启动期（`runtime/startup_validation.py`）**
   - `critical_field_errors()` / `schema_errors()` / `config_errors()` 改为委托共享实现，
     对外名字与错误文案保持不变（既有 `test_rt001_startup_schema.py` 13 例全绿）。
3. **Console 校验/下发（`console/services/config_service.py`、`console/api/routes/config_m2.py`）**
   - `validate_config_body(partial=False)`（有效配置口径）改用共享 `config_errors()`，
     `validate_effective_config()` 因此与 Runtime 启动期**逐字同源**；
   - `config:apply` 在 `set_desired()` 之后、同一事务里复核有效配置：非法 → `400 CONFIG_INVALID`
     并整笔回滚（desired 不前进、不留 `config_apply` 操作）；`CONFIG_FETCH` 原有 409 前置检查
     现在能真正拦住缺 provider 的配置（不再把坏 body 发给 Runtime）；
   - `publish_version` 增加「发布后有效配置**新增**错误即拒绝发布」：发布前对受影响 Runtime
     记基线错误集，发布后复核差集 → 非空即 `400 CONFIG_INVALID`。用「新增错误」而不是
     「是否有错误」，保证三级继承里合法的增量层（以及历史已不合法的无关数据）不会被误伤/误堵。
4. **Runtime 热应用（`runtime/control_client.py`）**
   - `_apply_desired()` 的 CONFIG_FETCH body 校验从「只跑契约 Schema」改为共享 `config_errors()`；
     不合法即 `ConfigApplyError("CONFIG_SCHEMA_INVALID", …)` → 回 `CONFIG_FAILED`，
     `applied` / `last_good` 都不动（不再靠 Schema 漏检后静默回落）。

> 口径说明：`partial=True`（模板/版本草稿）仍然只做类型/枚举/范围校验，`provider` 可以由更高
> 优先层继承 —— 三级继承语义不变；**「能不能真正应用」**（启动、发布、apply、下发、热应用）
> 一律走 `config_errors()` 的完整口径。

### 1.3 效果证据（`tests/test_rt001_sec005_r1_majors.py`）

| 用例 | 断言的真实效果 |
|---|---|
| `test_draft_without_provider_is_still_valid_but_cannot_drop_a_live_provider` | 草稿层 `validate` 仍 200 `valid=true`（继承语义不变）；把**已有 provider 的层**删掉后发布 → **400 `CONFIG_INVALID`**，错误含 `provider`；版本仍是 `validated`、desired 不指向它、有效配置保持合法 |
| `test_apply_rejects_version_whose_effective_config_lacks_provider` | 唯一层就缺 provider 的已发布版本 → `POST /runtimes/{id}/config:apply` **400 `CONFIG_INVALID`**，`details.errors` 含 provider；desired 指针未推进、无 `config_apply` 操作残留 |
| `test_config_fetch_never_delivers_body_without_provider` | 真实 `handlers._handle_config_fetch` → **409 `CONFIG_INVALID`**（坏 body 不会下发到 Runtime） |
| `test_runtime_hot_apply_rejects_body_missing_provider` | 真实 `RuntimeControlClient._apply_desired`：CONFIG_FETCH 回来的缺 provider body → **`CONFIG_SCHEMA_INVALID`**，`applied`/`last_good` 仍是 v1，`last_error` 含原因，回报 `CONFIG_FAILED`，`applied_count == 0`（无静默成功） |

**反证（证明用例真的抓 bug）**：把本卡 6 个产品文件回到基线 `c3cb947` 后重跑本文件 →
**7 failed / 1 passed**（唯一通过的是「成功路径审计不变」的回归门用例）；恢复修复后 8 passed。

---

## 2. MAJOR-2（SEC-005）：channel send/connect/test 失败路径完全不落审计

### 2.1 根因

`console/api/routes/resources.py` 的 `_dispatch_channel_command()` 在离线（503）/超时（504）/
Runtime 拒绝（502）时直接 `raise ApiError`，三个端点的 `_audit(...)` 都在成功之后 → 失败/越权
尝试无任何痕迹；而 `docs/security/audit_before_after.md` 口径明写「失败 / 拒绝同样必须留痕并提交」，
同文件 `channel.approve` 也已实现失败审计（`try/except` + 显式 `commit`）→ 口径不一致。

### 2.2 修复

- 新增 `_channel_command_before(action, channel)`：失败行与成功行**共用同一 before 快照**
  （`{"sent|tested|connected": false, channel_type, enabled}`），便于按哈希对比同一次尝试。
- 新增 `_audit_channel_command_failure(...)`：写 `channel.{send|connect|test}` 行，
  `outcome="failure"`，`before` = 动作未发生快照，`after` = `{runtime_id, error_code, reason}`，
  `detail` = `{channel_id, channel_name, action, error_code, reason}`（**错误码 + 原因**都有）；
  请求以异常结束时依赖层会 rollback，因此**显式 `db.commit()`** 后由调用方 re-raise
  （与 `channel.approve` 同一做法）。
- `channel_connect` / `channel_test` / `channel_send` 三处 dispatch 包 `try/except ApiError`，
  离线/超时/Runtime 拒绝全部落审计；成功路径行为与 payload 完全不变。

### 2.3 效果证据（同一测试文件）

| 用例 | 断言 |
|---|---|
| `test_channel_send_failure_is_audited` | FakeHub 回 `CHANNEL_SEND_FAILED` → 端点 **502**；`channel.send` 审计行 `outcome=failure`、actor/ip/request_id 齐全、before/after 双哈希非空且不同、`detail.error_code` + `detail.reason` 命中 |
| `test_channel_connect_and_test_failure_are_audited` | connect/test 各自 502 → 对应 action 的失败行存在且带错误码/原因 |
| `test_channel_offline_failure_is_audited` | Runtime 离线（503 `CHANNEL_RUNTIME_OFFLINE`，在审计之前抛出的路径）→ 失败行存在 |
| `test_channel_command_success_still_audits_success` | 成功路径仍是 `outcome=success` + 双哈希（回归门，反证时该用例必须仍绿） |

反证同上：回到基线代码后该文件 3 个失败路径用例全红。

---

## 3. 全量回归（隔离 worktree @ 本卡分支）

```
tests/ 全量：982 例 → 980 passed / 0 failed / 2 skipped / exit 0（623.4s，-o addopts=""，junitxml 权威计数）
SKIP 1: tests/test_fs_guard.py — 平台相关跳过（64 位平台无法复现符号位问题）
SKIP 2: tests/test_openapi_contract_sync.py — 项目级契约副本 /opt/data/profiles/backend_dev/cache/docs/contracts/openapi.json
        在隔离 worktree 下不在预期位置（报告 INFO-7 的路径可移植性问题）；仓库内副本已实测通过（本卡未改任何路由/响应模型）
```

本卡修正的一处**契约收紧连带夹具**：`tests/test_wecom_runtime_wiring.py::test_effective_config_schema_accepts_channels`
的 body 是「有效配置」示例但缺 `provider`；`provider` 变必填后该断言按新契约失败，夹具补
`provider`（测试意图是「channels 段被 Schema 接受」，与 provider 必填无关）。这是本卡契约变更的
直接后果，如实计入本卡改动。

---

## 4. 不在本卡范围（记录归属）

| 编号 | 内容 | 归属 |
|---|---|---|
| MAJOR-3 | `a951a0e` 新增 `/runtimes/self/provider-secrets:resolve` 未重导 OpenAPI 契约 | 他卡 DEF-PV001-01（`t_23ff5633`）；main 上 `7a79085` 已重导，本卡全量 `test_openapi_contract_sync` 绿 |
| MINOR-1 | 坏缓存被当「无配置」静默 env 引导、`corrupt_recovered` 不上报 | RT-001 健壮性跟进卡（未在本卡动，避免扩大改动面） |
| MINOR-2 | 启动门只覆盖 `/v1/execute`、`/v1/compare` | RT-001 防御纵深跟进卡 |
| MINOR-3/4/5 | channel 命令类 before 语义、`NO_PRIOR_VALUE`/`NO_POST_VALUE` 同值、导出哈希链口径 | SEC-005 语义跟进卡 |
| MINOR-6 | SEC-005 效果级用例未覆盖 channel 端点、静态扫描未拒绝字面量 `None` | **本卡部分覆盖**：channel send/connect/test（成功+失败）已加入效果级用例（`tests/test_rt001_sec005_r1_majors.py`）；静态扫描增强未做 |

---

## 5. 变更文件

```
shared/protocols/config_schema.py        provider 必填 + critical/schema/config_errors 单一实现
runtime/startup_validation.py            委托共享实现（名字/文案不变）
console/services/config_service.py       有效配置口径同源 + 发布新增错误即拒
console/api/routes/config_m2.py          config:apply 推进 desired 前复核
runtime/control_client.py                热应用用同一口径拒收缺关键字段配置
console/api/routes/resources.py          channel send/connect/test 失败审计
tests/test_rt001_sec005_r1_majors.py     8 个效果级用例（反证 7 红的来源）
tests/test_wecom_runtime_wiring.py       有效配置夹具补 provider（契约收紧连带）
```
