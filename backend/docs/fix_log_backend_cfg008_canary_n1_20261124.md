# 修复日志 — CFG-008 灰度 R2 MAJOR-N1（活跃灰度期发布新版本绕门控）

- 修复卡：`t_9fe5e7eb`（[修复] FlashAgent 后端 - 灰度活跃期发新版绕门控）
- 上游：灰度 R2 审查 `docs/code_review_report_canary_r2.md`（`review/cfg008-be-r2`，
  approved=false，新 MAJOR-N1；被审分支 `t_0e7e20d6` @ `3c3f481`）
- 分支：`t_0e7e20d6`（本地提交，未 push）；工作目录
  `/opt/data/projects/flash-agent/backend/flash-agent-backend`（worktree
  `/opt/data/projects/flash-agent/.worktrees/t_0e7e20d6`）

## 1. 缺陷

`console/control/plane.py:_canary_confined` 旧实现按**版本**匹配门控：
只有 `entry["config_version_id"] == runtime.desired_version_id` 才判「不许下发」。
灰度目标是 v2 时，对同一模板发布 **v3**（`publish_version` 把 desired 扇到全机队）
→ 未确认成员 desired 变 v3 → 与灰度 `config_version_id=v2` 不再匹配 → 门控直接放行
→ **整机队（含未确认成员）都被下发**，爆炸半径重新变成全机队；随后 `advance` 还会
因 `applied_version_id != v2` 空等到 `MEMBER_APPLY_TIMEOUT`。

审查亲跑证据（T13，纯产品 HTTP，4 台）：灰度 pending、下发面原本只有试点 → 发布 v3 后
`affected=4`、desired 全 v3、真实 `_collect_config_pushes` 下发面 = **4 台**。

## 2. 语义（择一落地，明示）

**活跃灰度期间，拒绝向灰度成员发布另一个版本（409 `CANARY_ACTIVE_FOR_GROUP`）。**
- 与 `create_canary` 的「同组活跃灰度唯一」同口径：要发布就先推进完成或 `abort` 灰度；
  不做静默「部分发布」（publish 200 但成员没收到，且已发布版本无法再次发布 → 永远补不上），
  也不自动取消他人的灰度。
- 同一目标版本的重复下发（`target_version_id == 灰度目标版本`）不算绕过，放行：
  下发面本来就由批次门控收敛到「试点 + 已确认批次」。
- 判定在**任何写操作之前**完成：被拒的发布不会把版本置 `published`、不改任何 Runtime 的
  `desired`，`details` 带 `canary_id` / `group_id` / `canary_status` /
  `canary_config_version_id` / `publish_config_version_id` / 冲突 `runtime_ids`。
- 系统引导（公司默认模板懒初始化）不受门禁阻塞：`publish_version(..., enforce_canary_guard=False)`，
  这不是运维发布动作，且下发面仍由控制面批次门控收敛。

**同时把门控本身从「按版本」改成「按成员」（根因层兜底）**：活跃灰度的成员只要不在
「试点 + 已确认批次」里，desired 指向**任何**版本都不下发。这样 `config:apply`、
分组批量发布等其它改写 desired 的路径也绕不过去 —— 拒绝只是入口语义，效果由门控保证。

## 3. 改动

| 文件 | 改动 |
|---|---|
| `console/control/plane.py` | `_canary_confined`：删掉「版本号不等就跳过」的匹配，改成按成员门控（成员不在 `allowed` 即不下发），docstring 写明 MAJOR-N1 与爆炸半径口径 |
| `console/services/canary_service.py` | `dispatch_confinement`：docstring 改为「按成员」，条目补 `group_id` / `status`；新增 `guard_publish_targets()`（409 `CANARY_ACTIVE_FOR_GROUP`，跳过同版本）；模块 docstring 更新；`typing` 引入 `Iterable` |
| `console/services/config_service.py` | `publish_version`：先算发布影响面（新helper `_publish_targets()`，口径 = 模板范围 + 三级继承优先级，与原来的扇出循环逐字同条件）→ 判灰度冲突（409，写前拦截）→ 再内联 profile / 置 published / 扇出；新增 `enforce_canary_guard` 参数（仅系统引导传 False） |
| `console/api/routes/groups.py` | `POST /runtime-groups/{gid}/publish`（批量发布）同样调 `guard_publish_targets` |
| `docs/deployment/08_operations.md` §2.6 | 灰度运维语义：正确参数（`config_version_id`/`pilot_runtime_id`/`batch_size`、`abort`）、活跃期 409 语义、按成员门控、发布→建灰度的 tick 窗口 |
| `tests/test_cfg008_canary_rollout.py` | 新增效果用例 `test_publish_new_version_during_canary_is_rejected`；`test_canary_create_idempotency_and_active_uniqueness` 把「另一个版本」的发布移到建灰度之前（原用例在灰度活跃期发布，新语义下就该 409，与本用例目的无关） |

被拒发布**不写审计**：与既有 409（`VERSION_NOT_VALIDATED` / `CANARY_ALREADY_ACTIVE`）口径一致；
如需「拒绝尝试」留痕另开卡（涉及在服务层显式提交审计行，超出本次修复面）。

## 4. 效果用例（真实链路，不断言状态字符串）

`test_publish_new_version_during_canary_is_rejected`（`tests/test_cfg008_canary_rollout.py`）：

1. 4 台全机队：v1 已应用 → 发布 v2（灰度目标）→ 再发布 `other` → 建灰度（试点 ids[0]）：
   desired = {试点: v2, 其余: v1}，真实 `_collect_config_pushes` 下发面 = **{试点}**。
2. 灰度活跃期发布**新版本 v4** → **409 `CANARY_ACTIVE_FOR_GROUP`**（details 断言
   canary_id / group_id / 目标版本 v2 / 发布版本 v4 / 冲突 runtimes = 全 4 台）；
   v4 仍是 `validated`（未被置 published）；4 台 desired **一个都没变**；非试点不在下发面。
3. 同一灰度下 `POST /runtime-groups/{gid}/publish` 发 `other` → 同样 409，desired 不变。
4. 兜底（门控按成员）：`POST /runtimes/{ids[2]}/config:apply` 指向**另一个已发布版本**
   `other` → 202、desired 确实变成 `other`，但**不下发**（`ids[2]` 不在下发面内）。
5. 对照/不回归：`abort` 灰度后**同一台立刻进下发面**（证明只有活跃灰度时被挡），
   再发布 v4 → 200、`affected` ⊇ 全机队、desired 全 = v4。

**变异检验**（证明用例断言的是效果、不是状态字符串）：
- 把 `_canary_confined` 改回「版本号不等则跳过」→ 用例在步骤 4 失败
  （`ids[2]` 被下发：`assert '<id>' not in {'<id>'}`）；
- 把 `guard_publish_targets` 改成直接 `return` → 用例在步骤 2 失败（publish 返回 200 + published）。
两处变异都已还原（`grep MUTATION-PROBE` 0 命中）。

## 5. 回归

- 定向：`test_cfg008_canary_rollout.py + test_groups_canary.py + test_db_schema.py`
  → **34 passed**（含新用例；原 33 例不变）。
- 配置/发布/策略/继承相关定向：`test_config_center / test_ui12_runner_policy /
  test_def013_fleet_config_status / test_def017_effective_first_hit_race /
  test_def017_template_crud / test_write_gate_config` + 上述灰度三文件 → **113 passed**。
- 全量 pytest（该分支，重定向只读 tail，`-o addopts="" --junitxml` 取权威计数）：
  见 `docs/evidence/cfg008_canary_n1_fix_20261124.md` §3（与 R2 基线失败集合逐条比对）。
- 契约：未改任何路由的方法/路径/请求体/响应体，仅新增一种 409 错误码（错误响应不在
  OpenAPI schema 内枚举），因此未重导出 `docs/contracts/openapi.json`
  （`test_openapi_contract_sync` 结果见证据 §3）。
