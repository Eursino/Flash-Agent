# CFG-008 灰度 R2 MAJOR-N1 修复证据（活跃灰度期发新版本绕门控）

- 修复卡：`t_9fe5e7eb`；上游 `docs/code_review_report_canary_r2.md`（approved=false，MAJOR-N1）
- 分支：`t_0e7e20d6`；修复提交 **`7e45a07`**（父：`3c3f481` = R2 被审树），未 push
- 工作树：`/opt/data/projects/flash-agent/.worktrees/t_0e7e20d6`（worktree 无 .venv）
- 解释器：`/opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python`
  （`PYTHONPATH=$PWD … -m pytest -o addopts=""`；`addopts` 已含 `-q`，再叠 `-q` 会吞掉计数行）
- 全量输出重定向到日志后只读 tail；权威计数取自 `--junitxml`

## 1. 缺陷复现（修复前的语义）

R2 亲跑 T13（4 台，纯产品 HTTP）在 `3c3f481` 上：

```
PROBE T13 publish_v3_mid_canary True desired_all_v3 True dispatch 4 != pilot_only True
```

本卡在 `7e45a07` 上跑同一形态的用例（`test_publish_new_version_during_canary_is_rejected`
步骤 2）：发布 v4 → **409**，`affected` 不再产生，4 台 desired 与灰度前逐台相同。

## 2. 实现 → 效果断言

| 项 | 实现 | 效果断言（真实链路） |
|---|---|---|
| 入口语义：活跃灰度期拒绝向灰度成员发布另一个版本 | `canary_service.guard_publish_targets()`（409 `CANARY_ACTIVE_FOR_GROUP`）+ `config_service.publish_version` 在**任何写之前**调用（影响面由 `_publish_targets()` 按「模板范围 + 三级继承优先级」算出）+ 分组批量发布路由同样调用 | 发布 v4 → 409，`details` = `{canary_id, group_id, canary_status, canary_config_version_id=v2, publish_config_version_id=v4, runtime_ids=全 4 台}`；`ConfigVersion(v4).status == "validated"`（未被置 published）；4 台 desired **逐台不变**；`POST /runtime-groups/{gid}/publish`（另一个版本）同样 409 且 desired 不变 |
| 根因兜底：门控按**成员**而不是按版本 | `console/control/plane.py:_canary_confined` 删掉 `config_version_id == desired_version_id` 的匹配；`canary_service.dispatch_confinement` 条目补 `group_id`/`status` | 灰度活跃期把未确认成员 `config:apply` 指向**另一个已发布版本** `other` → 202、desired 确实变 `other`，但该机**不在**真实 `_collect_config_pushes` 下发面内 |
| 门禁只作用于活跃期（不回归） | 门控数据源 = `ACTIVE_CANARY_STATUSES` | 同一台在 `abort` 灰度后**立刻**进入下发面；随后发布 v4 → 200、`affected_runtime_ids` ⊇ 全机队、desired 全 = v4 |

**变异检验**（证明用例断言的是效果而非状态字符串）：

| 变异 | 期望 | 实测 |
|---|---|---|
| `_canary_confined` 改回「版本号不等即跳过」 | 用例在步骤 4 失败 | `AssertionError: assert '<id>' not in {'<id>'}`（`ids[2]` 被下发）→ FAILED |
| `guard_publish_targets` 改成直接 `return` | 用例在步骤 2 失败 | publish 返回 200 且 v4 被置 published → `assert 409 == 200` 位置 FAILED |

两处变异均已还原（`grep -rn "MUTATION-PROBE" console tests` → 0 命中）。

## 3. 回归

### 3.1 定向
```
tests/test_cfg008_canary_rollout.py tests/test_groups_canary.py tests/test_db_schema.py
    → 34 passed, 1 warning in 35.21s        （R2 基线为 33 passed；+1 = 本卡新用例）
tests/test_config_center.py tests/test_ui12_runner_policy.py tests/test_def013_fleet_config_status.py
tests/test_def017_effective_first_hit_race.py tests/test_def017_template_crud.py
tests/test_write_gate_config.py（另加上述灰度三文件）
    → 113 passed, 1 warning in 110.98s
```

### 3.2 全量（该分支 `7e45a07`，日志 `/tmp/full_n1.log`，junit `/tmp/full_n1.xml`）
```
17 failed, 913 passed, 1 skipped, 1 warning in 627.84s (0:10:27)
junit 权威计数：collected=931 passed=913 failed=17 errors=0 skipped=1
```
与 R2 基线（`3c3f481`，审查亲跑：`912 passed / 2 skipped / 16 failed`，收集 930）比对：

- **+1 收集 / +1 passed** = 本卡新增用例 `test_publish_new_version_during_canary_is_rejected`。
- **16 条失败与 R2 清单逐条同名**（runtime 侧既有失败，非本卡引入）：
  `test_bug_r3_001_provider_failure`×1、`test_fr012_no_duplicate_write`×4、
  `test_fr013_dry_run_compare`×4、`test_m08_m11_contract`×1、
  `test_rt001_startup_schema`×5、`test_wecom_runtime_wiring`×1。
- **第 17 条 = `test_openapi_contract_sync[项目级副本]`**：R2 是在
  `/opt/data/profiles/backend_reviewer/cache/scratch/cfg008-r2` 里跑的，
  `ROOT.parents[1]/docs/contracts/openapi.json` 不存在 → **skip**；本卡 worktree 在
  `/opt/data/projects/flash-agent/.worktrees/`，`parents[1]` 正好是项目根 → 该参数**会跑**，
  于是撞上 R2 MINOR-N4 已记录的**项目级副本漂移**（被并行卡覆盖），变失败。

  **基线归因（实测，不靠推断）**：另开 `git worktree add --detach
  /opt/data/projects/flash-agent/.worktrees/base-n1 3c3f481`（同路径深度，保证
  `parents[1]` 解析到同一份项目级副本），跑
  `tests/test_openapi_contract_sync.py` →
  ```
  FAILED …[/opt/data/projects/flash-agent/docs/contracts/openapi.json]
  1 failed, 1 passed  （仓库内副本 passed）
  ```
  即**无 patch 的基线树同样红**，与本卡改动无关；且两棵树上仓库内副本都 passed，
  说明 live spec 未因本卡改动而变化（本卡未动任何路由的方法/路径/请求体/响应体，
  只新增一个 409 错误码，而错误响应不在 OpenAPI schema 内枚举）。
  基线 worktree 已用 `git worktree remove --force` 删除。

### 3.3 静态门禁
- SEC-005（`record_audit` 调用点必须显式 `before`/`after`）：本卡未新增审计调用点，
  相关静态用例在全量中 passed。
- 契约同步：仓库内副本 passed；项目级副本失败已在上文归因为基线同红。

## 4. 清理

- 未启动任何容器/服务（本卡全部为本地 pytest）。
- 仅新建并已删除基线对照 worktree `/opt/data/projects/flash-agent/.worktrees/base-n1`。
- 未 push；未 `git add -A`（只 add 本卡 7 个路径）；worktree 内 `var/`（pytest 运行时
  DB 残渣，未跟踪）未提交。
