# v1.1 W3-5c · PG/SQLite 双矩阵验证收尾（证据）

> 任务：`[v1.1][W3-5c] PG/SQLite双矩阵验证收尾`。基线分支 `v1.1/w3 @ fc4ed8b`
> （W3-5b 4 类修复已入库：`cac5be8` 类1/2、`fc4ed8b` 类3+口径）。本卡**不重做** W3-5b 修复，
> 只做：跑两矩阵 → C1 证据补全 → 残红定位与最小修正 → 证据落盘。

## 1. 结果总览

| 矩阵 | 命令 | 结果 | 证据 |
|---|---|---|---|
| SQLite 过渡期回归 | `scripts/test_matrix.sh sqlite`（`-m "not pg_only"`） | **1422 passed / 1 skipped / 0 failed**（535.65s） | `sqlite_matrix.log` / `sqlite_matrix.xml` |
| PostgreSQL 全量（发布基线） | `scripts/test_matrix.sh postgres`（`-m "not sqlite_only"`，每用例独立 schema） | **1279 passed / 0 failed / 185 deselected**（797.36s） | `postgres_matrix_final.log` / `postgres_matrix_final.xml` |

PG 环境与口径：
- 真实 PG **16.16**（测试服务器 `192.168.112.55`），每用例独立 schema `t_<hex>`，结束 `DROP SCHEMA CASCADE`，不写 `public`。
- 凭据只经 `secret/pg.env` → 环境变量；日志/证据**零泄漏**（见 §5）。
- `FA_PG_DUMP_BIN` / `FA_PG_RESTORE_BIN` 指向 W3-4 证据的 ssh→`docker exec` 转发
  shim（`docs/evidence/v11_w3_4/scripts/shim/`，本机无 PG 客户端），备份链路用例
  因此**真实执行**而非 skip。
- 复跑命令见 §6。

本卡代码变更 commit `a05728a`（PG 并发首访临界区 + 同值 PATCH 跨方言比较），其上再接
一条 docs commit 落盘本 README/日志/脚本；两条都只动 `console/services/config_service.py`
与 `docs/evidence/v11_w3_5b/`（`git log --oneline -3 v1.1/w3` 可复核）。

## 2. C1_PRECHECK_TX：启动预检「毕不留事务」（补全证据）

**W3-5b 遗留问题**：原测法在预检引擎上挂 `before_cursor_execute` 延迟 + 采样
`pg_stat_activity` 的 `state='active'` 行，但预检语句本身极快，采样器只能抓到
`C1_PRECHECK_TX=0/0`（0 个样本）——**结论不可依赖**。

**换测法**（`scripts/probe_c1_precheck_tx.py`）：同一把尺子做**正控 + 断言**，
度量对象限定在本探针自己的连接（`application_name='fa-probe-c1-tx'`，与 PG 矩阵的
`flashagent-console` 连接隔离）：

1. **正控（复现旧实现）**：默认隔离级别下 `engine.connect()` 会 autobegin；执行一条写语句
   （`UPDATE ... WHERE false`，取 `RowExclusiveLock`）后会话停在 `idle in transaction`。
2. **新实现**：`PostgresProfile.verify_startup()` 全程 `AUTOCOMMIT`，返回后数同一指标。

实测（`c1_precheck_tx.log`）：

```
C1_PRECHECK_TX_CONTROL_IDLE_IN_TX=1/1              # 旧行为：预检连接挂在事务里
C1_PRECHECK_TX_CONTROL_DDL=LockNotAvailable        # 且并发 DDL 被行锁挡到 lock_timeout
C1_PRECHECK_TX_CONTROL_AFTER_CLOSE_IDLE_IN_TX=0    # 会话关闭后指标归零（证明尺子灵敏）
C1_PRECHECK_TX_CONTROL_AFTER_CLOSE_DDL=ok
C1_PRECHECK_TX_VERIFY_FAILURES=0                   # 预检本身 0 失败项（fail-closed 未误报）
C1_PRECHECK_TX_AFTER_IDLE_IN_TX=0                  # 新实现：预检后 idle in transaction = 0
C1_PRECHECK_TX_AFTER_POOL_CHECKEDOUT=0             # 池无 checked-out 连接（未泄漏连接）
C1_PRECHECK_TX_AFTER_DDL=ok                        # 同一张表 DDL 立即可做（无残留锁）
C1_PRECHECK_TX_AFTER_APP_CONNECT_IDLE_IN_TX=0      # 预检后再取一条业务连接，仍未留事务
C1_PRECHECK_TX_AFTER_DISPOSE_IDLE_IN_TX=0
C1_PROBE_DONE=1
```

结论表述：**启动预检后 `pg_stat_activity` 里本连接 `state='idle in transaction'` = 0，
且不留 `RowExclusiveLock`（并发 DDL 不受影响）**；正控同一指标为 1 且 DDL
`LockNotAvailable`，说明该指标对「预检留事务」这一缺陷是敏感的。
（类 1 的业务级核心证据仍是 enroll `500 → 201`，见 W3-5b 交接。）

## 3. 残红定位与最小修正（PG 全量首跑 3 failed）

PG 全量首跑（`postgres_matrix.log`）：**1276 passed / 3 failed / 185 deselected**。3 例均非
W3-5b 4 类修复本身，但同属「SQLite 语义 → PG 语义」缺口，其中第 1 类是 W3-5b 类 1
修复（`can_write_in_place()` 在 PG 恒 True）的连带后果：

| # | 用例 | 现象 | 根因 | 修正 |
|---|---|---|---|---|
| R1 | `test_def017_effective_first_hit_race.py::test_concurrent_first_hit_service_level_is_idempotent` | 8 并发首访 7 个 `IntegrityError(UniqueViolation)` on `fa_config_templates_name_scope_type_scope_id_key` | `ensure_company_default()` 的「查→插」在 PG 上没有临界区：`can_write_in_place()` 恒 True 只意味着「就地写安全」，不意味着「唯一写者」；SQLite 侧由写闸/`BEGIN IMMEDIATE` 保证的部分在 PG 缺失 | 就地写前先 `lock_critical_section(db, key="config:company-default:init")`（PG = `pg_advisory_xact_lock`，事务结束自动释放；SQLite 已持写闸时是 no-op），**锁内复查** `_global_template()` 命中即空返回 |
| R2 | 同上文件 `::test_concurrent_first_hit_http_mixed_effective_and_diff` | 4 并发 HTTP 首访 1×200 + 3×500 | 与 R1 同源（真实 HTTP 并发 diff + effective） | 同 R1 |
| R3 | `test_def017_template_crud.py::test_patch_same_value_is_idempotent_noop` | 同值 PATCH 仍改了 `updated_at` | PG `JSONText` 读回是 `json.dumps` **默认分隔符**（`"k": 1`，为与 v1.0 SQLite 存量文本逐字对齐），`canonical_json` 是紧凑形；`canonical != template.body_json` 恒真 → 误判有变更 | 新增 `canonical_stored()`：比较前把读回文本规范化（只影响**比较**，存储仍写 `canonical_json`，SQLite 存量字节口径不变） |

定点复跑（`postgres_matrix_fix1.log`）：`27 passed / 1 deselected`（两个文件全绿）。

修正文件：`console/services/config_service.py`（+ 常量 `COMPANY_DEFAULT_LOCK_KEY`、
helper `canonical_stored`）。未改 SQLite 分支语义（`begin_immediate` 幂等返回 False）。

## 4. 与 W3-5b 的边界

- W3-5b 的 4 类修复（PG 事务语义 / JSON 路径过滤 / channel 上限临界区 / 清单字节序）**未改动**。
- 本卡新增的 R1/R2 与类 3 是同一手法（事务级临界区）的第二次应用：类 3 守 `channels`
  上限，R1/R2 守 `company-default` 模板唯一约束 —— 都属「count/check-then-insert 在多写者
  方言下必须串行化」。

## 5. 凭据零泄漏

- 探针/脚本站不打印 `FA_TEST_PG_URL`/口令；`matrix_env.sh` 只从 `secret/pg.env` 读入环境变量，
  `FA_TEST_PG_URL` 仅存在于子进程环境，不落日志。
- 落盘日志只有 `sslmode=disable` 这类非敏感参数与 schema 名。
- 自检脚本直接拿 `secret/*.env` 里**口令真值**扫证据目录（`scripts/leak_check.py`，
  命中只打印 `文件:行号`，不打印值）：

```
$ <venv>/bin/python docs/evidence/v11_w3_5b/scripts/leak_check.py
leak_check: files=16 values=3 hits=0
```

（`files` 含全部证据/脚本/README；`values=3` = owner/app/backup 三个非空口令；
用户名/主机名属标识符，证据中出现可接受，不计入本项。）

## 6. 复现

```bash
WT=/opt/data/projects/flash-agent/.worktrees/t_d3a1286d
cd "$WT"

# 两条矩阵（日志/JUnit 落 docs/evidence/v11_w3_5b/）
docs/evidence/v11_w3_5b/scripts/run_matrix.sh sqlite
docs/evidence/v11_w3_5b/scripts/run_matrix.sh postgres

# 定点复跑（LOG_TAG 避免覆盖全量日志）
LOG_TAG=_fix1 docs/evidence/v11_w3_5b/scripts/run_matrix.sh postgres \
  tests/test_def017_effective_first_hit_race.py tests/test_def017_template_crud.py

# C1 预检事务证据（真实 PG）
FA_PROBE_ROOT=$WT /opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python \
  docs/evidence/v11_w3_5b/scripts/probe_c1_precheck_tx.py
```

脚本说明：`scripts/matrix_env.sh`（凭据/解释器/shim 环境）、`scripts/run_matrix.sh`
（单条矩阵 + 日志）、`scripts/probe_c1_precheck_tx.py`（C1 正控+断言）。
