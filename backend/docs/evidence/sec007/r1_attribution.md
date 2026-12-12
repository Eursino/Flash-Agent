# SEC-007 R1 修复：全量红灯归因（隔离树对照）

审查报告：`docs/code_review_report_sec007_r1.md`（项目级，`approved=false`，1 BLOCKER / 2 MAJOR）。
本卡只改三个模块：`console/api/routes/resources.py`、`console/services/confirmation_service.py`、
`console/services/resource_service.py`（外加本卡测试与文档）。

## 结论

两次全量采集（同一批红灯族，差异来自并行卡在此期间修好了几条）：

| 采集 | HEAD | 全量结果 |
|---|---|---|
| ①（本卡修复后、并行卡还有若干在途改动） | `f39a4a3` + 工作区 | `tests=949 / 23 failed / 925 passed / 1 skipped` |
| ②（本卡修复入库后） | `73e9411` + 工作区 | `tests=964 / 15 failed / 948 passed / 1 skipped` |

两次的红灯**全部**落在同一批「runtime 效果台账 / fr012 去重 / 审批链 / 企微通道 / 契约副本」
族里，**没有一条**命中本卡改动的 `console/api/routes/resources.py`、
`console/services/confirmation_service.py`、`console/services/resource_service.py`
所涉及的路由与用例。进一步地，①里的 23 条中有 21 条在「HEAD + 并行卡未提交改动、但**没有**
本卡 console/ 改动」的隔离树里同样失败（见下），另 2 条 `test_node_docker_tls` 是并行卡在两次
采集之间新加的文件，本卡未触碰 `node/`。

## 做法（不采信自述，构造对照树）

```bash
# 1. 干净 worktree（HEAD 内容）
git worktree add <scratch>/wt_head f39a4a3

# 2. 只把「并行卡的工作区改动」覆盖进去，console/ 与 tests/test_sec007_confirmation_gate.py
#    保持 HEAD 版本（= 没有本卡修复）
python <scratch>/sync_wt.py      # 逐文件复制，跳过 console/、.venv、var

# 3. 跑同一批红灯文件
cd <scratch>/wt_head
PYTHONPATH=$PWD <repo>/.venv/bin/python -m pytest -o addopts="" -q \
  tests/test_audit_tool_chain_approval.py tests/test_bug_r3_001_provider_failure.py \
  tests/test_effects_and_complex.py tests/test_fr012_no_duplicate_write.py \
  tests/test_m08_m11_contract.py tests/test_review_fixes.py \
  tests/test_rt001_startup_schema.py tests/test_runtime_runner.py \
  tests/test_wecom_runtime_wiring.py tests/test_openapi_contract_sync.py
# → 21 failed / 120 passed / 1 skipped（与本卡无关，同族红灯）
```

## 红灯族与归因

| 红灯族 | ① 中的条数 | 归因 |
|---|---|---|
| `test_fr012_no_duplicate_write`（5）/ `test_audit_tool_chain_approval`（3）/ `test_effects_and_complex`（2）/ `test_review_fixes`（1） | 11 | 并行卡在 `runtime/*.py`（effects / flash_runner / tool_runtime / approvals）的未提交改动；隔离树同样失败 |
| `test_rt001_startup_schema`（5） | 5 | 既有红灯（隔离树同样失败，`f39a4a3` 之前就存在）；采集②时已被并行卡修好 |
| `test_m08_m11_contract::test_operations_list_and_audit_dto` | 1 | 既有红灯：`operation.create` 审计的 `before_sha256` 不再为 None（并行卡改了审计 before 口径），隔离树同样失败；采集②时已修好 |
| `test_openapi_contract_sync`（两份副本） | 2 | 既有/并行：`paths` 集合不一致（仓库副本缺 CM-003 的 4 条 runtime-tags 路由，项目级副本多 1 条 canary abort）。本卡**未改契约**（见下）；采集②仍是这两条 |
| `test_wecom_runtime_wiring`（2） | 2 | 并行卡 `runtime/channels/wecom.py` 未提交改动；隔离树同样失败 |
| `test_node_docker_tls`（2） | 2 | 并行卡（Docker API mTLS）在两次采集之间新增文件；本卡未触碰 `node/`；采集②时已修好 |

## 本卡范围内（可能被本卡改坏的用例）全绿

```bash
.venv/bin/python -m pytest -o addopts="" -q \
  tests/test_aud006_mcp_discovery.py tests/test_db_schema.py tests/test_governance_api.py \
  tests/test_groups_canary.py tests/test_resources_api.py tests/test_sec005_audit_before_after.py \
  tests/test_secrets_api.py tests/test_console_api.py
# → 79 passed
```

## 契约

本卡**不重新导出** `docs/contracts/openapi.json`：该文件正被并行卡改写（工作区 diff 为
`52 insertions / 737 deletions`，删掉了 CM-003 的 runtime-tags 组件），此时重导会把并行卡的
在途改动卷进本卡提交。为避免 `discover` 的确认头改动污染契约，`POST /mcp-servers/{id}/discover`
的凭据头在路由内直接读 `request.headers`（行为与 `Header(...)` 完全一致），
因此**本卡未改变任何 operation 的 spec**（实测见
`docs/evidence/sec007/r1_spec_diff.log`：`discover` / `mcp-servers/{id}` / `confirmations`
三条 operation 与「无本卡改动」的隔离树逐字节一致）。
契约重导留给契约卡统一收口，避免与并行卡的在途 diff 互相覆盖。

## 复核命令

```bash
cd /opt/data/projects/flash-agent/backend/flash-agent-backend
.venv/bin/python -m pytest -o addopts="" tests/test_sec007_confirmation_gate.py -v   # 24 passed
.venv/bin/python -m pytest -o addopts="" --junitxml=/tmp/full.xml > /tmp/full.log 2>&1
grep -o 'tests="[0-9]*"\|failures="[0-9]*"' /tmp/full.xml                          # tests=964 failures=15
```

## 提交归属说明（重要）

本卡入库时与并行卡共用同一个工作区/index，发生了两次 git 竞态，需要说明清楚，避免审查者
按提交信息找不到改动：

- `a951a0e`（提交信息属并行卡 DEF-PV001）**连带带走了本卡已 `git add` 的 6 个文件**
  （`console/services/confirmation_service.py`、`console/services/resource_service.py`、
  `tests/test_sec007_confirmation_gate.py`、`docs/fix_log_backend_sec007_20261124.md`、
  `docs/fix_log_backend_sec007_r1_fixes_20261124.md`、`docs/evidence/sec007/r1_*`）——
  共享 index 的 `git commit`（不带 pathspec）把别人的暂存内容一起提交了；
- 本卡的 `console/api/routes/resources.py` 改动在 `73e9411`（提交信息为本卡，parent `a951a0e`）；
- 因此 `git show a951a0e` 与 `git show 73e9411` 合起来才是本卡的完整 diff；
  审查时建议直接看工作树/HEAD 上的这三个源文件，而不是按提交信息定位。

教训（已在本卡范围内遵守、并记录以便后续卡）：共享工作区提交必须用
`git commit -- <paths>` 并确认 `git diff --cached` 里没有别人的条目；发现 index 被并行卡污染时
不要 `git add -A`，也不要为了"修干净"去 reset 别人的暂存。
