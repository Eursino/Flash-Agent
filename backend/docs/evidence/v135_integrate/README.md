# v1.3.5 INTEGRATE 证据包（后端四修复并存）

**结论**：四个 v1.3.5 后端修复分支以 `--no-ff` 合入 `v1.3.5/integrate`，**文本冲突 0 处**；
按「四修复并存」口径逐条复核了语义交叉点（详见 §2），新增**交集用例** 4 条并用 4 组变异
证明其鉴别力（§3）；统一重导契约三副本一致（§4）；定向回归 168 passed / 0 failed。

PG 全量矩阵：**第 1 轮（共享测试主机 192.168.112.55）2726 passed / 8 skipped / 1 failed**，
唯一红经三件套归因为**并发瞬时 503**（非本卡回归，§6.1）；为取 0 failed 启动的第 2 轮在 ~39%
时该主机**网络不可达**（`No route to host`），成批 ERROR 后终止（§6.2）。随后改用**本机临时
PG16 容器**（`pgvector/pgvector:pg16`，已建 `vector` 扩展）跑**全量真矩阵**：
**2727 passed / 8 skipped / 0 failed（1292.14s）**（§6.3）。三轮总数完全对齐
（2735 = 2727 + 0 + 8），即第 1 轮唯一红在替代环境复跑为绿，确证其为环境抖动。
**部署/发布前仍建议在共享测试主机恢复后补跑一轮以对齐既有基线**（本卡已标注为待补）。

分支：`v1.3.5/integrate`（基 `33d0040` = `origin/main`，本地 `main` 仍 `602775a` 陈旧，
未 push、未改 main，由 lead 核验后 FF 推送）。

## 1. 合并记录

| # | 合并提交 | 来源 | 带入 |
|---|---|---|---|
| 1 | `e0dc48d` | `c69d126`（`v1.3.5/local-exec-toggle`，基 `04a6bd6`） | ② `local_exec {enabled,auto_approve}` + 审计 `auto_approved`；同时带入 ① `04a6bd6` |
| 2 | `35a6e0a` | `da61ce5`（`v1.3.5/conversation-approval`，基 `639a19a`） | ④ 会话者审批（`card_recipients` / `resolve_approver`）+ ③ 技能物化/动词/卡片可观测 |
| 3 | `ad1cfff` | 本卡 | 交集用例 `tests/test_v135_integrate_intersections.py`（4 例） |

- 四分支祖先断言：`git merge-base --is-ancestor {04a6bd6,c69d126,639a19a,da61ce5} HEAD` 全部 OK。
- `git log --oneline 33d0040..HEAD` 含两链全部 10 个提交（无提交丢失）。
- 全树无 `<<<<<<<` / `>>>>>>>` 残留。

## 2. 冲突裁决记录（文本 0 处；语义 4 条）

**两次 `git merge --no-ff` 均无文本冲突**。按 lead 口径「保留全部四修复语义」，不做取舍；
但「零冲突 ≠ 语义正确」，逐条复核了交叉点：

| # | 交叉点 | 合并后语义 | 证据 |
|---|---|---|---|
| S1 | `config_schema.py`：①`default_runtime_config()` 省略 `tools.allowed` × ②`local_exec` 对象化 schema/解析 | 两者并存：默认 body 无 `allowed` 键（=不限制）；`resolve_local_exec_settings` 同时接受缺省/旧 boolean/新对象 | `tests/test_v135_integrate_intersections.py::test_intersection_*` 断言 `"allowed" not in body["tools"]` 且工具可执行；`test_v135_local_exec_auto_approve.py::test_config_schema_*` |
| S2 | `wecom.py`：③「确认/确定」动词、裸动词、卡片 skip 可观测 × ④`card_recipients`/`resolve_approver` 会话者回落 | 并存：空白名单 → 卡片发会话发起者；会话者「确认」可批；发卡失败可观测 | 交集用例 `test_intersection_session_approval_runs_in_materialized_skill_dir`（收卡人=alice，裸动词「确认」→ `approval_executed`） |
| S3 | `local_exec.py`：②`auto_approve`/审计 × ③`workdir` 解析与错误可行动 | 并存：免审批路径仍走 `resolve_workdir`；workdir 错误列出可用目录 | 交集用例在 `skills/policy-qa` 内真实执行并断言审计 `workdir=skills/policy-qa` |
| S4 | 语义前提被推翻的文档/契约 | ①省略 allowed 使「`allowed=[]` 是默认全禁」的旧前提变假；④使「approvers/allowed_users 皆空 = fail-closed」变假 | `docs/deployment/05_runtime.md` §5.1 补免审批开关表；`docs/deployment/07_config_secrets.md` §4/§4.5 改会话者模式；契约 `approvers.description` 两处同步（§4）；仓库内 `grep` 无残留旧口径 |

## 3. 交集测试（`tests/test_v135_integrate_intersections.py`，4 passed）

| 用例 | 交集 | 核心断言 |
|---|---|---|
| `test_intersection_auto_approve_runs_in_materialized_skill_dir` | ①×②×③ | 默认 body 无 `allowed` → 纯文档技能物化 `skills/policy-qa/SKILL.md` → `local_exec` 免审批直跑，命令真在 `skills/policy-qa` 执行；审计 1 条 `auto_approved=true / workdir=skills/policy-qa / outcome=success` |
| `test_intersection_omitted_allowed_does_not_waive_write_gate` | ①×② | 省略 `allowed` 只表示「不限制工具可见性」，`http_request_write` 仍 `approval_required`（②只放宽 `local_exec`） |
| `test_intersection_auto_approve_sends_no_session_card_runs_and_audits` | ②×③×④ | `auto_approve=true` 时 Runtime 不挂起 → 通道**不产生审批单、不发会话者卡片**（`approvals.snapshot()==[]`、`transport.messages==[]`），命令在物化目录直接执行且审计 `auto_approved=true` |
| `test_intersection_session_approval_runs_in_materialized_skill_dir` | ③×④ | `auto_approve=false`：纯文档技能 workdir 报文照常挂起 → 卡片发会话发起者 `alice` → 裸动词「确认」→ `approval_executed`、`decided_by=alice`、物化目录内真实执行、审计 `auto_approved=false` |

**变异证伪**（`mutation_matrix.log`，独立 detached worktree，逐条回退一处产品代码后跑本文件）：

| 变异 | 回退内容 | 结果 |
|---|---|---|
| M1 | `default_runtime_config()` 写回 `allowed: []` | 4/4 全红 |
| M2 | `auto_approve_tools=set()`（开关失效） | 2 红（②相关两条） |
| M3 | 跳过 SKILL.md 物化 | 3 红（③相关三条） |
| M4 | `card_recipients` 空白名单返回 `[]`（v1.3.4 口径） | 1 红（④卡片用例） |

## 4. 契约（三副本一致）

```
python scripts/export_openapi.py --output ../../docs/contracts/openapi.json \
    --repo-output docs/contracts/openapi.json      # 113 paths
9dd557e32ef5cece35080c45bb331577  仓库副本 docs/contracts/openapi.json
9dd557e32ef5cece35080c45bb331577  项目级 docs/contracts/openapi.json
9dd557e32ef5cece35080c45bb331577  前端镜像 frontend/flash-agent-frontend/tests/contract-snapshot/openapi.json
```

与合并前 `42d6b6df…` 的差异**只有** `approvers.description` 两处（会话者模式口径，
`git diff 639a19a da61ce5 -- docs/contracts/openapi.json`）；路径数不变 113。
`tests/test_openapi_contract_sync.py` 在 worktree 布局下同样校验项目级副本（定向回归中包含）。

## 5. 定向回归

`targeted.log / targeted.xml`（PG env 就绪）：

- 文件：契约同步 + 4 个 v1.3.5 单测 + 交集用例 + `test_ui12_runner_policy` +
  `test_v111_integrate_d9_f3p0` + `test_v111_f3p0_wecom_text_approval` + `test_v131_f3_card`。
- 数字：**tests=168 passed=168 failures=0 errors=0 skipped=0**。

## 6. PG 全量矩阵

### 6.1 第 1 轮（完成）：1 failed，已归因

- 命令：`bash var/run_matrix.sh`（`scripts/test_matrix.sh postgres`，每用例独立 schema）。
- 数字：`1 failed, 2726 passed, 8 skipped in 1446.50s (0:24:06)`；
  JUnit `tests=2735 failures=1 errors=0 skipped=8`（`postgres_matrix_attempt1_1failed.xml`）。
- 唯一红：`tests/test_governance_api.py::test_drift_detection_and_correction`
  —— `POST /api/v1/runtimes/{id}/config:correct {action:"reapply"}` 返回 **503**。
- 归因三件套（`governance_attribution.log`）：
  1. 文件级隔离复跑 `tests/test_governance_api.py` → **全绿**；
  2. 单用例连跑 3 次 → **3/3 绿**；
  3. 本卡 diff 不碰该路径逻辑：`console/` 侧改动只有 `tool_delivery_warnings`（`local_exec`
     对象写法）与 `tool_audit_service` docstring（`git diff 33d0040 HEAD -- console/`）。
  → 结论：`console/api/errors.py` 把 `40001/40P01`（重试耗尽）映射为 503，本轮为**并发/瞬时
  冲突重试耗尽**，与四修复无关；不改产品代码。

### 6.2 第 2 轮（0 failed 重验，被环境中断）

- 为取 0 failed 立即重跑（第 1 轮证据先改名留痕）。跑到 ~39%（04:32 前后）起成批 ERROR：
  `test_sec005_audit_before_after`、`test_sec007_confirmation_gate`、`test_test_cases_reports`
  等 console 用例 setup 失败；随之 PG 主机不可达：
  `psycopg.OperationalError: server closed the connection unexpectedly` →
  `ping 192.168.112.55` = `Destination Host Unreachable`、TCP 5432 `No route to host`
  （同期 `192.168.112.20` 正常，非本机网络问题）。
- 该轮于 04:43 主动终止（继续跑只会产生成批环境红），日志留痕
  `pg_matrix_attempt2_host_unreachable.log`。
- **状态：本轮未能取到共享测试主机的 0 failed**；改用本机 PG16 获得 0 failed（§6.3），
  共享主机恢复后应补跑一轮对齐基线；恢复后还应重导一次契约三副本
  （项目级/前端副本在共享路径上，可能被并行卡覆盖）。

### 6.3 替代环境（本机临时 PG16）：0 failed

- 环境：`pgvector/pgvector:pg16`（PostgreSQL **16.16**）容器，容器名 `fa-int-pg-t_bc17fff0`，
  走 docker bridge `172.17.0.6:5432`；`CREATE EXTENSION vector` 后启动预检通过
  （共享主机故障期间的等效 PG16 引擎，非同一实例 —— 差异只在 max_connections 等服务器参数）。
- 冒烟（`local_pg_smoke.log`）：`test_governance_api.py` + `test_sec005_audit_before_after.py`
  全绿（含第 1 轮唯一红的同类用例）。
- 全量：**`2727 passed, 8 skipped in 1292.14s (0:21:32)`，exit=0**；
  JUnit `tests=2735 passed=2727 failures=0 errors=0 skipped=8`
  （`pg_matrix_local_pg16.log` / `postgres_matrix_local_pg16.xml`）。
- 与第 1 轮对账：总数同为 2735、skip 同为 8，唯一差异是 `test_drift_detection_and_correction`
  由 failed → passed —— 正是 §6.1 归因的环境抖动在该轮未复现。
- 用后即清：矩阵结束后 `docker rm -f fa-int-pg-t_bc17fff0`，删除 `var/local_pg.env`（含临时口令）。

## 7. 凭据零泄漏

`scripts/leak_check.py`（把 `secret/*.env` 中键名含 PASS/SECRET/TOKEN/KEY/CREDENTIAL 且
值 ≥8 字符的 6 个真值逐字节比对）：

```
scanned_files=55 secret_values=6
verdict=CLEAN hits=0
```

## 8. 复跑命令

```bash
cd <repo>/.worktrees/t_bc17fff0          # 或 lead 检出 v1.3.5/integrate 后
bash var/run_targeted.sh                  # 定向 168（需 secret/pg.env）
bash var/run_matrix.sh                    # 全量 PG 矩阵
python docs/evidence/v135_integrate/scripts/leak_check.py <logs...>
```
