# 修复说明：R6 后端缺陷（灰度哈希 P1 + DryRun P2 + 注册命令 P3 + fast_tool 上限 P3）

- 修复卡：`t_d0dc3ffd`（[v1.1][R6-BE]）
- 缺陷来源：`docs/test_report_r6_final.md` §5.1（R6-P1-1）、§5.2（R6-P2-2）、§5.3（R6-P3-2/P3-3）
- 基线：backend `main` = `a272f0c`（W4-3c 合入后 HEAD）
- 修复分支：`v1.1/r6-be`（隔离 worktree `/opt/data/profiles/backend_dev/cache/scratch/r6-be`，未 push、未改 main）
- 日期：2026-11-26

---

## 0. 结论摘要

| 编号 | 级别 | 状态 | 效果断言（证伪用例） |
|---|---|---|---|
| R6-P1-1 灰度健康观察哈希口径 | P1（功能级阻断） | **已修复** | 带通道 Runtime 灰度推进 → `expanding`（基线 `stopped/PILOT_UNHEALTHY`） |
| R6-P2-2 DryRun/变更分类 channels 伪差异 | P2 | **已修复（同根）** | 再应用已应用版本 → `hot_reload` + `changed_paths=[]` |
| R6-P3-2 注册向导无部署命令 | P3 | **已修复** | `POST /runtimes/{id}/enrollment` 返回可直接执行的 `deployment.command`（令牌内联、已转义） |
| R6-P3-3 发布放行越过运行期硬上限 | P3 | **已修复** | `fast_tool 4/3` 校验 `valid=false`（`MODE_CEILING_EXCEEDED`），发布 409 |

新增证伪用例 15 条（`tests/test_r6_be_p1_p2_hash_basis.py` 4 条 +
`tests/test_r6_be_p3_enroll_and_ceiling.py` 11 条）。**基线 A/B**（同一批用例在
`a272f0c` 与新树上跑）：基线 **10 failed / 5 passed**，新树 **15 passed**（见
`docs/evidence/v11_r6_be/baseline_red.log` / `targeted_green.log`）。

PG 全量矩阵：见 §5。凭据泄漏：0（见 §6）。

---

## 1. R6-P1-1 / R6-P2-2（同根）：两套「生效配置」口径

### 缺陷机制

「某个 Runtime 的生效配置」由两部分组成：三级继承（模板 body）+ 按 Runtime 归属注入的
组织级段（`profile` 整段、`channels`）。`config_service.effective_config_detail`（以及设备
下发 / `desired_manifest.sha256` / `drift_service`）用的是**两者合并后**的 body；而：

- `canary_service._health_observation` 用 `config_service.config_for_version()` —— 只有三级
  继承，不含 `channels`/`profile` → 期望 sha256（`e5d3cf67…`）与设备上报的 manifest
  哈希（`33c825d6…`）必然不等 → 已挂通道的 Runtime 灰度**必然** `sha_mismatch` →
  `PILOT_UNHEALTHY` 停车；
- `config_service.classify_preview` 的 `current` 取 `effective_config()`（含 channels），
  `target` 却只解析配置层（不含）→ 再应用已应用版本恒报 `component_restart` +
  `changed_paths=["channels"]` 伪差异（R6 现场 `rt-1` / `r6-rt-a`）。

`drift_service` 用 `desired_manifest` 判 `has_drift=false`、灰度判 `sha_mismatch`，两处自相
矛盾 —— 这正是「同根两个露出点」。

### 修复（统一为 manifest 口径，只留一个拼装点）

`console/services/config_service.py`：

1. 新增 `apply_runtime_sections(db, runtime_id, layers, body)`：把 `profile`（整段生效）与
   按归属注入的 `channels` 并入配置层解析结果。**这是「生效配置」的唯一拼装点**；
   `effective_config_detail` 改为调用它（行为不变）。
2. 新增 `effective_config_for_version(db, runtime_id, version_id)`：`config_for_version` +
   `apply_runtime_sections` → 「若应用该版本」的**完整生效配置**；其 `body_sha256` 与
   设备上报、`desired_manifest.sha256`、`config:reconcile` 完全同源。
   `config_for_version` 保持「纯配置层」语义（`prepare_last_good_probe` /
   `runner_policy_service` 只读 `provider`/`runner` 段，不走组织级段，避免心跳热路径多查表）。
3. 新增 `applied_effective_body(db, runtime_id)` 作变更分类基线：设备回报的
   `applied_config_json` 优先（真实生效内容，应用后新挂通道仍会被比出来）；没有回报时用
   「已应用版本 + 当前组织级段」重建，绝不再拿裸版本 body 与完整生效配置比较。
4. `classify_preview` 重写：`current = effective_config()`、`target =
   effective_config_for_version()`、`previous = applied_effective_body()`，删掉原先
   手抄的一份 layer 替换逻辑（与 `config_for_version` 重复且口径不同）。

`console/services/canary_service.py`：`_health_observation` 与 `_diff_record` 改用
`effective_config_for_version`（失败差异里不再出现 `channels: applied=[…], desired=null`
伪差异）。

> 口径选择：报告给了「以 manifest 有效配置为基准」与「两侧排除 channels」两条路。选前者是
> 因为设备回报的 sha256 本身就是 manifest 口径，排除 channels 会让「期望值」无法与设备值
> 比较（灰度健康观察的 fail-closed 断言 `sha_unreported` 也会失去意义）。

### 证伪用例（`tests/test_r6_be_p1_p2_hash_basis.py`）

| 用例 | 基线 | 修复后 |
|---|---|---|
| `test_canary_pilot_healthy_on_channel_bound_runtime` | `stopped/PILOT_UNHEALTHY` | `expanding`，`effective_config_sha256.ok=True` 且 `expected == value == desired_manifest.sha256` |
| `test_dry_run_reapply_applied_version_on_channel_runtime_is_noop` | `component_restart` / `["channels"]` | `hot_reload` / `[]` / `reasons=["配置无变化"]`，`current_sha256 == target_sha256 == manifest.sha256` |
| `test_dry_run_reports_real_changes_not_channels` | 含 channels 伪差异 | 只报 `runner.max_visible_tools` |
| `test_canary_pilot_healthy_on_channelless_runtime`（对照） | 通过 | 通过（无回归） |

---

## 2. R6-P3-2：注册向导返回部署命令

### 缺陷
UI 承诺「复制后在目标 Node 执行部署命令」，但 `POST /runtimes/{id}/enrollment`（及
`/nodes/{id}/enrollment`）只回令牌，前端只能降级成「后端未返回部署命令」的硬编码提示。

### 修复
- 新增 `shared/protocols/enrollment.py`：`DeploymentCommand` 契约 + `runtime_deployment_command()`
  / `node_deployment_command()` 构建器。命令与
  `docs/deployment/05_runtime.md` §3.3、`04_node_supervisor.md` §3.3 的 `docker run` 逐项
  对应（`FA_RUNTIME_ID`/`FA_ENROLLMENT_TOKEN`/`FA_RUNTIME_STATE_DIR=/data`/三个 Label/卷 +
  uid 10001 属主修正）。所有用户可控值经 `shlex.quote` 转义（注册名里的 `$(…)` 不会变成
  shell 注入）；`FA_RUNTIME_INTERNAL_TOKEN` / `FA_NODE_ACTION_TOKEN` 用
  `$(openssl rand -hex 32)` 在目标主机现场生成，Console 不下发设备口令。
- `console/api/schemas.py`：`EnrollmentOut.deployment: DeploymentCommandOut | None`（新字段，
  旧消费方不读不受影响）。
- `console/api/routes/fleet.py`：签发令牌的两个路由填 `deployment`；审计 detail 不变
  （只记 token_id/expires_at，**不落令牌、不落命令**）。
- `console/config.py`：`FA_DEPLOYMENT_CONSOLE_URL`（默认 `http://console:8000`）、
  `FA_DEPLOYMENT_RUNTIME_IMAGE`、`FA_DEPLOYMENT_NODE_IMAGE`、`FA_DEPLOYMENT_NETWORK`、
  `FA_DEPLOYMENT_RUNTIME_CONTAINER`。
- 契约：`scripts/export_openapi.py` 重新导出（仓库副本 + 项目级副本，108 paths）。

### 证伪用例（`tests/test_r6_be_p3_enroll_and_ceiling.py`）
命令含 id/name/token/console_url/label/卷/属主修正；Node 命令含 `FA_NODE_*` 与
`uvicorn node.service:app`；恶意注册名被转义；审计不含令牌/命令；OpenAPI 里有
`EnrollmentOut.deployment` 与 `DeploymentCommandOut`。

---

## 3. R6-P3-3：发布校验对齐运行期硬上限

### 缺陷
`runtime/modes.py::ModePolicy.clamp()` 会把预算夹到 `HARD_LIMITS`（fast_tool 2/1、direct 1/0），
但发布校验只查 Schema 范围（`max_model_calls` 1..64）→ 发布 4/3 通过，运行期偷偷夹成 2/1，
UI 显示与实际执行不一致（「假装生效」）。R6 自己的配置（4/3/180）即处于该状态。

### 修复
- `config_service.mode_ceiling_issues(body)`：版本 body **自身声明** `runner.mode` 时，把
  `max_model_calls` / `max_tool_rounds` 与 `shared.protocols.runner_policy.MODE_LIMITS`
  （运行期 `HARD_LIMITS` 的同一份数据）比较，越界产出 `MODE_CEILING_EXCEEDED`
  （与 UI-12 `PUT /runner-policy` 同码）。
- `validate_version`：追加这些 issue → `valid=false`（版本不会进 `validated`，因而不可发布）。
- `publish_version`：**第二道门**在任何写操作之前再判一次 → 409 `MODE_CEILING_EXCEEDED`
  （覆盖升级前已 `validated` 的存量版本）。
- 选择「拒绝」而非「夹取」：夹取会悄悄改掉用户发布的 body，且与
  `shared/protocols/runner_policy.py` 既有文档结论（「Console 写入侧若不拒绝越界值…
  校验必须与运行期同源」）冲突。
- 口径限制（已写入 docstring）：只看单层 body 里同时出现的 `mode` + 预算；模式来自继承层
  时不在单层误判，仍由运行期 `clamp()` 兜底（UI 发布整份 body，恒命中）。

### 证伪用例
`fast_tool 4/3` → `valid=false` 且两条 issue 的 `details.field` 为两个预算字段；未通过校验
则发布 409 `VERSION_NOT_VALIDATED`；存量 `validated` 越界版本发布 409 `MODE_CEILING_EXCEEDED`
且状态保持 `validated`；`fast_tool 2/1`、`direct 1/0`、`complex 6/4` 均正常发布。

### 既有用例的取值调整（保持各自断言意图，仅换合法值）
`1/2` 互换（原来用 3/4/5/6/7/9 只是为了「与默认 2 不同」）：
`test_control_protocol`、`test_def001_rollback_body`、`test_def006r_rollback_operation`、
`test_def013_fleet_config_status`、`test_config_center`、`test_audit_aud004_005`、
`test_aud004_005_review_r1_fixes`、`test_cfg008_canary_rollout`（`prepare_fleet`
`old/new` 由 `2/9` → `1/2`，`n1` 用例 9/5/7 → 2/1/2）、`test_info06_noop_rollback`、
`test_n11_health_wiring`、`test_review_r2_fixes`。

---

## 4. 契约与文档
- `docs/contracts/openapi.json`（仓库副本）+ 项目级 `docs/contracts/openapi.json`：重新导出，
  108 paths；新增 `DeploymentCommandOut`、`EnrollmentOut.deployment`。
- `docs/deployment/05_runtime.md` §3.2、`docs/deployment/04_node_supervisor.md` §3.2：
  说明 `deployment` 段与 `FA_DEPLOYMENT_*` 覆盖项。

## 5. 验证（真实命令与数字）
见 `docs/evidence/v11_r6_be/README.md`（基线 A/B、定向用例、PG 全量矩阵、凭据扫描）。

## 6. 凭据零泄漏
证据目录不含令牌/口令；用例断言签发审计 detail 不含令牌明文与命令；本次所有证据日志
均来自 pytest 输出（无凭据回显）。
