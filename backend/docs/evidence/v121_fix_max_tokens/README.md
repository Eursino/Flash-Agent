# v1.2.1 FIX-MAXTOKENS 证据包：`provider.max_tokens` 上限对齐 131072（单一来源）

- **分支**：`v1.2.1/fix-max-tokens`（worktree `.worktrees/t_c2b54645`，基于 `55f60a2` = `origin/main`；
  未 push、main 未动）
- **提交**：`bd765e8` 代码 + 用例 + 部署文档；本证据包 + 工程日志见证据提交
- **人类输入**：配置模板时 schema 校验报错
  `provider/max_tokens: 131072 is greater than the maximum of 32768`
- **取证环境**：真实 PostgreSQL **16.16**（测试服务器 192.168.112.55，每用例独立 `t_<hex>` schema）；
  worktree 无 `.venv` → 主仓解释器 + `PYTHONPATH=<worktree>`
- **结论**：**13/13 新用例绿**（基线 `55f60a2` 5 failed / 8 passed）、**定向回归 220 passed**、
  **全量 PG 矩阵 2376 collected / 2368 passed / 8 skipped / 0 failed**（1231.23s）、
  变异 **2/2 承重**、契约 **0 行**（两副本逐字节一致）、凭据 `real_value_hits=0`

---

## 1. 一句话

同一语义（`provider.max_tokens` 的上限）在**三处各写一个字面量**：Console 的 Provider 选项
JSON Schema 与 `resource_service` 范围校验是 `131072`（API/UI 放行），发布前 validate 用的
`shared/protocols/config_schema.py` 是 `32768`（发布前拦截）⇒ 人类把 `max_tokens` 设成
131072 时「保存成功、校验失败」，配置永远发布不出去。

修复方式不是把 `32768` 改成 `131072` 了事，而是**收敛成单一来源**
`shared.protocols.providers.MAX_TOKENS_RANGE = (1, 131072)`，三处引用同一常量
（`MAX_TOKENS_DEFAULT = 1024` 同理），从结构上消掉下次再漂移的可能。

## 2. 对齐点清单（`git show bd765e8 --stat`）

| 文件 | 改动 |
|---|---|
| `shared/protocols/providers.py` | **新增** `MAX_TOKENS_RANGE = (1, 131072)` / `MAX_TOKENS_DEFAULT = 1024`（与 `CONTEXT_WINDOW_TOKENS_RANGE` / `TIMEOUT_MS_RANGE` 并列，注释记录本次事故） |
| `shared/protocols/config_schema.py:233` | `"maximum": 32768` → `MAX_TOKENS_RANGE[1]`（**根因点**；发布前 validate / Runtime 启动期同一条 schema） |
| `console/api/schemas.py:865` | `PROVIDER_OPTIONS_JSON_SCHEMA.max_tokens` 的 `minimum/maximum` 引用常量（值不变仍是 1/131072） |
| `console/services/resource_service.py:430` | `_range("max_tokens", int, 1, 131072, 1024)` → `_range(OPTION_MAX_TOKENS, int, *MAX_TOKENS_RANGE, MAX_TOKENS_DEFAULT)` |
| `docs/deployment/07_config_secrets.md:50` | 注释 `// 1..32768` → `// 1..131072（与 Provider 选项/发布前 validate 同源）`（表格 §5 早已是 1~131072） |
| `tests/test_v121_max_tokens_ceiling.py` | **新增** 13 例（见 §3） |

> 其它 provider 选项核查：`scripts/audit_provider_option_ranges.py` 逐键比对两处 schema 的
> 共享键（`enable_thinking` / `extra_params` / `max_tokens` / `reasoning_effort` / `stream` /
> `temperature` / `vendor`）→ **mismatched shared keys = 0**（`audit_provider_option_ranges.log`）。
> 唯一剩下的**命名差异**是 runtime 用 `context_window`（1024..1048576）而 Console 用
> `context_window_tokens`（2048..1048576，`context_window` 是它的别名）：方向是 **Console 更严格**
> （不会出现「API 放行、发布前拦」的同类故障），且放宽它属于产品口径决策，**本卡不动**，留审查决策。

## 3. 证伪用例（基线红 → 修复绿）

`tests/test_v121_max_tokens_ceiling.py`（13 例，全部走 PG）

| # | 用例 | 断言 |
|---|---|---|
| 1 | `test_partial_validate_accepts_131072` | 单层模板校验（发布前 validate 的口径）放行 131072 |
| 2 | `test_full_config_errors_accepts_131072` | 完整配置口径 `config_errors`（Runtime 启动期/热应用同源）放行 131072 |
| 3 | `test_http_validate_and_publish_accept_131072` | 真实链路：`POST /config-templates` → `/config-versions` → `/validate`（`valid=True, errors=[]`）→ `/publish`（200，`status=published`） |
| 4 | `test_partial_validate_rejects_131073` | 131073 仍被拦，错误文案含 `provider/max_tokens` + `131073`（`maximum` 承重） |
| 5 | `test_http_validate_rejects_131073` | HTTP 侧越界 = `valid=False` + 可读错误（不是 500） |
| 6–9 | `test_accepts_inclusive_range_around_ceiling[1,1024,32768,131072]` | 闭区间两端与旧上限都仍接受（对齐不打红别人的合法配置） |
| 10 | `test_rejects_below_minimum` | `0` 仍被 `minimum` 拦下（下限没被打穿） |
| 11 | `test_max_tokens_ceiling_single_source` | 契约 Schema / Provider 选项 JSON Schema / `MAX_TOKENS_RANGE` 三处上限一致（防再漂移） |
| 12 | `test_provider_preset_accepts_ceiling` | Console 侧 131072 真实往返（创建 → 回读） |
| 13 | `test_provider_preset_rejects_ceiling_plus_one` | Console 侧 131073 → 400 `INVALID_PROVIDER_OPTION` |

| 树 | 结果 | 日志 |
|---|---|---|
| 基线 `55f60a2`（检出到 `cache/scratch/.../base`，仅放入本卡测试文件） | **5 failed / 8 passed**，失败首条即人类那句 `provider/max_tokens: 131072 is greater than the maximum of 32768` | `baseline_55f60a2_red.log` |
| 修复 `bd765e8` | **13 passed** | `fix_bd765e8_green.log` + `fix_green_junit.xml` |

基线 5 条红：`test_partial_validate_accepts_131072`、`test_full_config_errors_accepts_131072`、
`test_http_validate_and_publish_accept_131072`、`test_accepts_inclusive_range_around_ceiling[131072]`、
`test_max_tokens_ceiling_single_source`；8 条绿是「Console 侧本来就允许 131072 / 边界本就拦 131073」
的反向对照（说明根因确实只在契约 Schema 一侧）。

## 4. 变异（承重证明，`mutation_*.log`）

| 变异 | 手法 | 结果 |
|---|---|---|
| M1 | 删掉契约 Schema 的 `"maximum"`（只留 `minimum`） | **3 failed / 2 passed**（`test_partial_validate_rejects_131073`、`test_http_validate_rejects_131073`、`test_max_tokens_ceiling_single_source` 红）→ 边界用例是真承重的，不是摆设 |
| M2 | `MAX_TOKENS_RANGE` 上限改成 200000 | **4 failed / 1 passed**（多杀 `test_provider_preset_rejects_ceiling_plus_one`）→ 单一来源确实同时驱动 Console 侧与契约侧 |

两次变异均 `git checkout --` 逐字节还原，之后 `git status` 只剩未跟踪证据目录。

## 5. 门禁数字

| 项 | 结果 |
|---|---|
| 新用例 | **13 passed**（基线 5 failed / 8 passed） |
| 定向回归（10 文件：config schema/validate/发布/契约/preset/资源 API） | **220 passed / 0 failed**（101.12s） |
| 全量 PG 矩阵 | **2376 collected → 2368 passed / 8 skipped / 0 failed**（1231.23s，`postgres_matrix.log` + `postgres_matrix.xml`） |
| JUnit 交叉核对 | `tests=2376 failures=0 errors=0 skipped=8 testcases_seen=2376`；本卡 13 个 `testcase` 全部在矩阵内 |
| 8 条 skip | 全部是环境类既有 skip（缺 `pg_dump/pg_restore` 客户端 ×7、64 位平台 `c_long` 符号位 ×1），见 `matrix_skips.log` |
| 契约 | `export_openapi.py` 重导（111 paths）与仓库副本、项目级副本 **逐字节一致（diff 0 行）**——`shared/protocols/config_schema.py` 不参与 OpenAPI，Console 侧改动值不变 |
| 凭据 | `real_value_hits=0`（39 文件 / 654,169 B，`credential_scan.log`） |

## 6. 文件清单

```
baseline_55f60a2_red.log            # 基线红 5F/8P（含人类那句错误原文）
fix_bd765e8_green.log               # 修复绿 13 passed
fix_green_junit.xml                 # 同上 JUnit
postgres_matrix.log                 # 全量 PG 矩阵（2368 passed / 8 skipped / 0 failed）
postgres_matrix.xml                 # 矩阵 JUnit
junit_crosscheck.log                # XML 计数交叉核对
matrix_skips.log                    # 8 条 skip 明细（环境类）
mutation_m1_no_maximum.log          # 变异 M1（删 maximum）3F/2P
mutation_m2_ceiling_200000.log      # 变异 M2（上限 200000）4F/1P
audit_provider_option_ranges.log    # 两处 schema 共享键逐键比对（mismatched=0）
credential_scan.log                 # real_value_hits=0
scripts/audit_provider_option_ranges.py
scripts/parse_junit.py
scripts/list_skips.py
scripts/scan_credentials.py         # 复用 BE7 版
```

## 7. 复跑

```bash
cd <repo>/.worktrees/t_c2b54645
set -a; . /opt/data/projects/flash-agent/secret/pg.env; set +a
export FA_TEST_PG_URL="postgresql+psycopg://${PG_OWNER_USER}:${PG_OWNER_PASSWORD}@${PG_HOST}:${PG_PORT}/${PG_DATABASE}?sslmode=disable"
export FA_TEST_DB_DIALECT=postgres
PYTHONPATH=$PWD <repo>/.venv/bin/python -m pytest -o addopts="" -m "not sqlite_only" tests/test_v121_max_tokens_ceiling.py -q
PYTHON=<repo>/.venv/bin/python FA_SECRET_DIR=/opt/data/projects/flash-agent/secret \
  JUNIT_DIR=$PWD/docs/evidence/v121_fix_max_tokens scripts/test_matrix.sh postgres
```

## 8. 边界声明

- 本卡只做「上限对齐 + 单一来源」，**不改** Runtime 组装请求的 `max_tokens` 透传逻辑、
  不改上下文预算算法、不动 `context_window` 的 1024/2048 命名差异（见 §2 末尾）。
- 未 push、未改 main；审查通过后由 lead 合入。
