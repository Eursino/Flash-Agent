# v1.1.1 FIX-D9 证据包：企微白名单留空 = 允许所有人

- 卡片：`t_54400bc3`；实现 commit **`1283e19`**（分支 `v1.1.1/fix-d9`，基线 `b81a007`；main 未动、未 push）
- 人类裁决（2026-11-27）：`allowed_users` 留空 = 允许所有入站；非空 = 仅白名单。明确覆盖 AUD-004 fail-closed。
- 运行环境：本机 PostgreSQL（`FA_TEST_PG_URL` 来自 `secret/pg.env`，只进子进程 env；本文件不含口令）

## 1. 文件清单

| 文件 | 内容 |
|---|---|
| `baseline_b81a007_new_cases.log` | 基线 `b81a007` 干净 worktree 跑**新增证伪用例**：7 failed / 2 passed |
| `fixed_1283e19_new_cases.log` | 修复 `1283e19` 跑同一文件：9 passed |
| `postgres_matrix.log` | PG 全量矩阵（`scripts/test_matrix.sh postgres`） |
| `postgres_matrix.xml` | 同一次矩阵的 JUnit（权威计数来源） |
| `contract_sync_two_copies.log` | 标准位置 worktree（`backend/wt-d9-contract`，已删除）跑 `test_openapi_contract_sync.py`：2 passed（仓库副本 + 项目级副本） |
| `targeted_wecom_r1.log` | 定点复跑：`test_fix_d9_open_whitelist` + `test_wecom_channel` + `test_aud004_005_review_r1_fixes`：33 passed |
| `targeted_regression_r1.log` | 定点复跑：wecom_runtime_wiring / audit_aud004_005 / resources_api / openapi_contract_sync / minor11 / m08_m11：70 passed / 1 skipped（见 §4） |
| `targeted_regression_audit_r1.log` | 定点复跑：sec005 / audit_tool_chain / bug_r4_002 / profile_injection：43 passed / 1 skipped（pg_dump 环境） |
| `scripts/leak_check.py` | 零泄漏自检（真实口令取值扫本卡产物） |

## 2. 证伪（同一份用例，两棵树）

| 树 | 结果 | 说明 |
|---|---|---|
| `b81a007`（基线，干净 detached worktree） | **7 failed / 2 passed** | 红的 7 条即被裁决改变的行为（空=拒绝、缺告警、契约旧描述、审计无标注…） |
| `1283e19`（本卡） | **9 passed** | 空=放行、空白条目=空、非空命中/未命中、群门禁不变、开放态告警一次、契约默认、审计标注 |

基线仍绿的 2 条是**契约要求不变**的行为：`non_empty_whitelist_still_restricts_users`、
`restricted_whitelist_has_no_open_warning`。

## 3. PG 全量矩阵

```
1483 passed, 9 skipped, 1 warning in 1324.81s (0:22:04)
```

JUnit 交叉核对（`postgres_matrix.xml`）：`tests=1492 failures=0 errors=0 skipped=9`
→ **0 failed，0 error**；`1492 = 基线 1483 + 本卡新增 9`。

9 条 skip 全部是环境性（不是本卡回归）：

- 7 条 `pg_dump`/`pg_restore` 客户端缺失（升级/备份链路用例，基线同口径跳过）；
- 1 条 `tests/test_fs_guard.py` 64 位平台无法复现符号位；
- 1 条 **worktree 路径副作用**：`test_openapi_contract_sync` 的项目级副本路径在
  `cache/scratch/<wt>` 下解析为 `cache/docs/contracts/openapi.json`（不存在 → skip）。
  该条已在标准位置 worktree 单独证明 **2 passed**（`contract_sync_two_copies.log`）。

> 首轮矩阵（未记录为本证据）曾出现 1 红：项目级 `docs/contracts/openapi.json` 在矩阵期间被
> 另一张并行卡从 `b81a007` 重新导出（文件 mtime 03:41，内容为旧 fail-closed 描述），
> `test_openapi_contract_sync` 的项目级参数因此失败。重导出本卡 spec 后矩阵 0 failed，
> 标准位置 worktree 两份副本均与 live spec 逐字节一致。

## 4. 契约同步

- `shared/protocols/channel_schema.py` 的 `allowed_users` 描述是单一契约源；
- `scripts/export_openapi.py` 同时写两份：`docs/contracts/openapi.json`（仓库副本）与
  项目级 `../../docs/contracts/openapi.json`（前端依赖），两份 `diff` 一致；
- 标准位置 worktree 校验：`2 passed`（含项目级副本）。

## 5. 零泄漏

`scripts/leak_check.py`（真实口令取值扫代码/测试/契约/日志/JUnit/scratch）：

```
scanned_files=32 secret_values=6 hits=0
verdict=NONE
```

（`secret/*.env` 的真实取值 6 个；只打印命中 `文件:行号`，本卡 0 命中。）

## 6. 复跑

```bash
WT=/opt/data/profiles/backend_dev/cache/scratch/wt-d9     # 或任意 checkout 到 1283e19 的树
PY=/opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python
set -a; . /opt/data/projects/flash-agent/secret/pg.env; set +a
export FA_TEST_PG_URL="postgresql+psycopg://${PG_OWNER_USER}:${PG_OWNER_PASSWORD}@${PG_HOST}:${PG_PORT}/${PG_DATABASE}?sslmode=disable"
cd "$WT" && PYTHONPATH="$WT" FA_TEST_DB_DIALECT=postgres \
  "$PY" -m pytest -o addopts="" tests/test_fix_d9_open_whitelist.py -q
# 基线 A/B：把同一用例拷进 b81a007 的干净 worktree，同样命令 → 7 failed / 2 passed
```

## 7. 边界

- 群聊 `allowed_groups` 语义未变（留空=不限群，非空=仅白名单群，仍需 @）；需求 D9 只裁决用户白名单。
- F3 高危审批 approvers 限制不在本卡；前端「留空=允许所有人」提示属 FIX-D9-FE。
- 项目级 `docs/contracts/openapi.json` 是并行卡的共享导出目标；合并进 main 后应以 main 再导出一次为准。
