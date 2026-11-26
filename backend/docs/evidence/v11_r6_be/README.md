# 证据包：R6-BE（灰度哈希 P1 + DryRun P2 + 注册命令 P3 + fast_tool 上限 P3）

修复卡 `t_d0dc3ffd`；分支 `v1.1/r6-be`；基线 `a272f0c`（backend main，W4-3c 合入后）。
说明文档：`docs/fix_log_backend_v11_r6_be_20261126.md`。

## 0. 环境与命令（全部实跑）

```bash
# PG 矩阵（v1.1 唯一矩阵；每用例独立 schema，SSLMODE=disable 仅测试服务器）
cd <worktree> && set -a && . /opt/data/projects/flash-agent/secret/pg.env && set +a
export FA_TEST_PG_URL="postgresql+psycopg://$PG_OWNER_USER:$PG_OWNER_PASSWORD@$PG_HOST:$PG_PORT/$PG_DATABASE?sslmode=disable"
export FA_TEST_DB_DIALECT=postgres
PYTHONPATH=$PWD <backend>/.venv/bin/python -m pytest -o addopts="" -m "not sqlite_only" \
    --junitxml=var/test-evidence/postgres_matrix.xml
```

（凭据只经环境变量注入，本证据包不落任何口令；URL 未写进日志。）

## 1. 基线 A/B（证伪用例在 `a272f0c` 上必须红）

| 文件 | 基线 `a272f0c` | 修复树 `v1.1/r6-be` |
|---|---|---|
| `tests/test_r6_be_p1_p2_hash_basis.py` | 3 failed / 1 passed（对照用例本就该绿） | 4 passed |
| `tests/test_r6_be_p3_enroll_and_ceiling.py` | 7 failed / 4 passed（3 条合法值发布 + 审计无泄漏） | 11 passed |
| 合计 | **10 failed / 5 passed** | **15 passed** |

- `baseline_red_a272f0c.log`：把两个新用例文件原样拷进 `a272f0c` 的隔离 worktree
  （`r6-be-base`）跑出的结果。
- `p1_p2_targeted_green.log`（4 passed）、`p3_targeted_green.log`（11 passed）：修复树上的定向结果。

## 2. 回归（先小范围，再全量）

| 证据 | 范围 | 结果 |
|---|---|---|
| `regression_console_99passed.log` | 控制协议/回滚/配置中心/dryrun/UI-12 等 12 个文件 | **99 passed / 0 failed** |
| `regression_canary_40passed.log` | cfg008 灰度 + info06 + n11 + review_r2 | **40 passed / 0 failed** |

（这两批是 P3-3 拒绝口径落地后，对既有用例取值做 `1/2` 合法化时的定向回归。）

## 3. PG 全量矩阵（终态树）

```
1446 passed, 8 skipped, 1 warning in 871.86s (0:14:31)
```

- `postgres_matrix_tail.log`：pytest 末行原始输出；
- `postgres_matrix.xml`：JUnit 全量结果，`<testcase>` 1454 = 1446 passed + 8 skipped，
  `<failure>` 0、`<error>` 0。

对照：本卡基线（W4-3c）矩阵 1431 passed；本卡新增 15 条证伪用例 → 1446 = 1431 + 15。

## 4. 契约同步

`docs/contracts/openapi.json` 重新导出（`scripts/export_openapi.py`，108 paths），
仓库副本与项目级副本同一份内容；`tests/test_openapi_contract_sync.py` 在全量矩阵中通过。
新增：`DeploymentCommandOut`、`EnrollmentOut.deployment`。

## 5. 凭据零泄漏

```bash
grep -rInE "PG_OWNER_PASSWORD=|AdminPassw0rd|ViewerPassw0rd|postgresql\+psycopg://[^ ]*:[^@ ]+@" \
    docs/evidence/v11_r6_be/ docs/fix_log_backend_v11_r6_be_20261126.md
# → 0 命中
```

另有行为级断言：`test_enrollment_deployment_never_leaks_into_audit`（签发审计 detail 不含
令牌明文与命令）、`test_deployment_command_quotes_user_controlled_name`（注册名转义）。
