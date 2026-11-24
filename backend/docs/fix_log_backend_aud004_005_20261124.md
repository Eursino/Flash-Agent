# 修复日志：AUD-004 白名单 fail-closed + AUD-005 degraded 配置自愈（2026-11-24）

- 卡片：`t_a9a16bb2`（后端 / P1）
- 审计来源：`docs/requirements_coverage_audit.md` AUD-004 / AUD-005（§0 缺口表、§E1b 实测）
- 需求条款：`FlashAgent_Requirements_v1.0` §6.4「Channel / allow_from：身份格式校验，**禁止默认任意用户**」；
  §7 配置中心「坏配置不得让设备永久卡死」
- 工作目录：`backend/flash-agent-backend`

## 1. 根因

| 编号 | 根因（修复前代码） | 效果 |
|---|---|---|
| AUD-004 | `runtime/channels/wecom.py::WeComChannel._allowed`：`if self.config.allowed_users and user not in ...` —— 空列表短路为「放行」 | 未配置白名单的通道，任何企微用户消息都被完整处理（ack + 模型调用） |
| AUD-005 | `console/control/plane.py::ControlPlane._collect_config_pushes`：`db.query(Runtime).filter(Runtime.status == "online")` | 一份坏配置把 Runtime 打成 `degraded` 后，Console 不再下发任何配置；发布修复版本 / rollback / reapply 全都到不了设备 → 不自愈死锁，只能人工改库 |

## 2. 修复

### 2.1 AUD-004：空白名单 = 未配置 = fail-closed（`runtime/channels/wecom.py`）

- 新增 `ALLOWED_USERS_UNCONFIGURED_NOTICE = "通道未配置允许用户，请联系管理员"`。
- `_allowed()` 先规整白名单（去空白、丢弃空白条目）：
  - **空** → `(False, "ALLOWED_USERS_UNCONFIGURED")`；
  - 非空且用户未登记 → `(False, "USER_NOT_ALLOWED")`（**既有语义不变**）。
- `handle()` 对 `ALLOWED_USERS_UNCONFIGURED` **如实回执**（`status="rejected"`，`segments=[通知]`，
  按 `max_segment_chars` 分段），并只打一条 WARNING（含通道名，避免被扫描时刷屏）。
  非空名单下未登记用户仍然是「静默忽略」（0 回执 0 模型调用），与审计 WC-003 的既有证据一致。

> 为什么不在「通道创建时强制必填」：创建期强校验会让既有通道/既有 API 客户端（以及大量用例）
> 立刻 400，并使「先建通道、再配白名单」的运维流程不可用；而安全结论由 **Runtime fail-closed**
> 保证——配置为空时无论谁创建、库里有几条通道，入站一律拒绝。契约描述同步改为 fail-closed，
> 前端/运维据 `GET /api/v1/channels/settings-schema` 即可看到「留空 = 拒绝全部入站」。

### 2.2 AUD-005：degraded 也下发配置（`console/control/plane.py`）

```python
runtimes = db.query(Runtime).filter(Runtime.status.in_(["online", "degraded"])).all()
```

- `degraded` 的 Runtime 控制连接仍在（真正断连的已被同一次 tick 的 `_sweep_offline` 置 `offline`），
  因此修复版本可达 → 设备应用后 `mark_applied` 把状态写回 `online`，形成自愈闭环。
- `offline` 仍不下发（设备收不到命令，下发只会制造 ACK 超时与重试噪音）。
- 对 degraded 的下发额外打一条 INFO（runtime / desired / applied），自愈尝试可追溯。

### 2.3 契约（`shared/protocols/channel_schema.py` + OpenAPI 契约副本）

- `allowed_users` 描述：「留空 = 未配置（fail-closed）：拒绝全部入站并回执…绝不放行任意用户（需求 §6.4）」。
- 重新导出 `docs/contracts/openapi.json`（仓库副本 + 项目级 `../../docs/contracts/openapi.json`），
  `tests/test_openapi_contract_sync.py` 两处副本均通过。

## 3. 效果级验证（非 mock 被测函数）

### 3.1 AUD-004

| 用例 | 断言 |
|---|---|
| `tests/test_wecom_channel.py::test_empty_whitelist_fails_closed_with_honest_receipt` | 空白名单 → `status=rejected`、`reason=ALLOWED_USERS_UNCONFIGURED`、回执文案精确匹配、**runner 调用次数 = 0** |
| `tests/test_wecom_channel.py::test_whitespace_only_whitelist_is_treated_as_unconfigured` | 只有空白的条目等同未配置 |
| `tests/test_wecom_channel.py::test_non_empty_whitelist_semantics_unchanged` | 非空白名单：未登记用户 0 回执 0 模型调用；登记用户正常处理 |
| `tests/test_wecom_runtime_wiring.py::test_empty_allowed_users_rejects_inbound_over_long_connection` | **真实长连接协议链**（aibot 回调注入 → ChannelManager → WeComChannel → 原 req_id 回包，企微网关为协议级 Mock）：空白名单下用户只收到「通道未配置允许用户，请联系管理员」，runner 0 调用，`rejected=[]` |

### 3.2 AUD-005

`tests/test_audit_aud004_005.py::test_degraded_runtime_receives_fix_and_converges_online`
走真实控制面链路（真实 DB / 真实 Envelope / Hub + ControlPlane + handlers，设备侧用进程内
FakeWebSocket 驱动）：

1. 基线版本已应用（`online`）；
2. 坏配置应用后心跳上报 `components.channels=error` → Console 置 `degraded`；
3. 发布修复版本 → `plane.tick()` 必须下发 `CONFIG_DESIRED(修复版本)`（修复前永不出现）；
4. 设备按双阶段协议 `CONFIG_FETCH → CONFIG_PREPARED → CONFIG_APPLIED`（哈希 = 合并后有效配置哈希）；
5. 收敛断言：`status=online`、`applied=desired=修复版本`、`assignment=in_sync`、版本终态 `applied`；
6. 稳态断言：再 tick 不重复下发。

边界：`test_offline_runtime_still_gets_no_config_push` —— `offline` Runtime 不产生 config 下发，
`desired/applied` 保持分离（不假装成功）。

### 3.3 回归前失败证据（证明用例有效）

在隔离 worktree 中把两处修复临时还原后运行：

```
FAILED tests/test_audit_aud004_005.py::test_degraded_runtime_receives_fix_and_converges_online
  AssertionError: 等待消息超时，已收到: ['WELCOME', 'ACK']   # 修复版本永不送达 = 死锁
FAILED tests/test_wecom_channel.py::test_empty_whitelist_fails_closed_with_honest_receipt
  AssertionError: assert 'replied' == 'rejected'           # 空白名单仍处理消息 = fail-open
2 failed
```

原始 JUnit：`docs/evidence/aud004_005/regression_before_fix.xml`

## 4. 全量 pytest

隔离 worktree（`HEAD cea4d88` + 本卡改动，避免与其他卡的在途修改互相干扰）：

```
735 passed, 2 skipped, 0 failed in 292.93s
```

- JUnit：`docs/evidence/aud004_005/full_suite_after_fix.xml`
- 2 skipped = 项目级契约副本（`../../docs/contracts/openapi.json`）在 worktree 路径下不存在；
  在共享仓库内该文件已重新导出，`tests/test_openapi_contract_sync.py` **2 passed**。
- HEAD 基线为 729 passed；本卡新增 6 个用例（3 白名单通道层 + 1 白名单长连接 + 2 配置自愈）→ 735。

## 5. 兼容性与影响面

- **语义变化（有意）**：`allowed_users` 为空/全空白 → 拒绝全部入站并回执。此前是放行所有人。
- **语义不变**：非空白名单的放行/拒绝、`allowed_groups` 空白语义、写审批、分段、去重、出站全部不变。
- **用例适配**：4 个既有用例原先用 `allowed_users=[]` 作为「不限制」的便捷写法，现显式登记被测用户
  （`tests/test_bug_r3_001_provider_failure.py`、`tests/test_bug_r4_002_rejection_receipt.py`、
  `tests/test_profile_injection.py`），断言语义未放宽。
- **运维提示**：已部署环境若有通道未配置白名单，升级后该通道会开始回执「通道未配置允许用户，请联系管理员」，
  属预期 fail-closed；在 Console 通道设置里登记允许用户即可恢复。

## 6. 并发协作说明（共享仓库）

本卡执行期间，同一工作树内另有卡片在改 `runtime/{service,flash_runner,mcp_client,runner_factory,tool_runtime,types,channels/runner_result}.py`、
`runtime/channels/wecom.py`（AUD-001/002/003 通道工具链路），其文件处于在途未提交状态。

- 本卡**只提交本卡路径**；`runtime/channels/wecom.py` 通过「HEAD + 本卡 hunk」单独立索引提交，
  未夹带他卡改动（提交后 `git show HEAD:runtime/channels/wecom.py` 不含他卡的 `ChannelRunContext` 等改动）。
- 全量 pytest 在隔离 worktree 取干净结论（共享树内 `runtime.service` 被他卡改到一半，import 即报错，与本卡无关）。
