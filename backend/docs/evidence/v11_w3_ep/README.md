# v1.1 W3-ep · PG 入口 fsguard 分流 + fsguard CLI 出口脱敏（t_09828fbd）

| 项 | 值 |
|---|---|
| 任务 | `t_09828fbd`（[v1.1][W3-ep] PG 入口 fsguard 分流修复；范围含 R2 新发现 B-2 与 m-5） |
| 基线 | 分支 `v1.1/w3` @ **10b9026**（含 W3-fix `dee96e5/06f3a7c/10b9026`） |
| 本卡 commit | `a12b5f3`（代码/测试/文档）+ 本目录证据 commit |
| 纪律 | 未 push、未改 `main`（@`589940a`）；只 `git add --` 本卡路径（无 `add -A` / `commit -a`） |
| 结论 | **M-2 修复**（PG 下容器入口不再被 fsguard 拒）、**B-2 修复**（逃生阀路径口令命中 2 → 0）、双矩阵 **0 failed 且无丢例** |

## 1. 修复内容

### M-2：入口/迁移脚本按方言分流（`fsguard` 仅 SQLite 生效）

- `deploy/entrypoint-console.sh`：`FA_DATABASE_URL` scheme 以 `sqlite` 开头才跑
  `python -m console.db.fsguard`；PG 打印跳过行后直接进入迁移。
- `scripts/migrate_and_bootstrap.py`：**同一口径**。这一处是原 body 之外的必需补齐 ——
  旧实现无条件调用只认 SQLite 的存储守卫，PG DSN 下 `return 2`；只改 entrypoint 的话容器
  会从 exit 1 变成 exit 2，**仍然起不来**。
- `console/db/fsguard.py`：新增 `is_sqlite_url()`（与 shell 的 `sqlite*` 前缀判定同口径），
  供迁移脚本复用；fsguard 的 SQLite 语义/CLI 契约**未变**。
- PG 的 fail-closed 预检仍由 `console.db.dialect.postgres.profile.verify_startup`
  （连通性 / 服务端版本 / `vector` 扩展 / TLS / alembic head / 只读副本）在 uvicorn
  lifespan 启动期承担，与设计 01 一致。

### B-2：fsguard CLI 出口脱敏（R2 复审新增 BLOCKER）

- `console/db/fsguard.py` guard-disabled 的 WARNING（原 :331-338）与 CLI 的
  `[fsguard] SKIP …`（原 :426）两处都改走 `_describe_url()`（`redact_url` 口径）：
  抹掉 userinfo 与查询串、保留 scheme/host/port/path 便于排障；非 URL 的文件路径原样返回。

### m-5：跨矩阵可移植的 CLI 级用例

- 新增 `tests/test_fsguard_cli_redaction.py`（**不标方言标记** → SQLite/PG 两矩阵都跑）；
  自带随机合成口令（不是 SQLite 那种“无口令 DSN”），因此**两矩阵里断言都是实的**，
  不重蹈 B-1 用例在 SQLite 矩阵空转的覆辙。
- 用例：2×逃生阀 CLI 口令泄漏（子进程，复刻 entrypoint 调用方式）、守卫开启时 PG fail-closed
  且不泄漏、`is_sqlite_url` 口径、迁移脚本 PG 跳过守卫、迁移脚本 SQLite 仍被拦。

### 文档

- `docs/deployment/02_console.md` §4：新增「方言口径（v1.1：fsguard 仅 SQLite 生效）」表 +
  PG 自查说明（`/ready` 与 `storage_profile=postgresql`）；逃生阀一行补脱敏说明。
- `docs/deployment/08_operations.md` §2.5.1：标注该存储自查仅 SQLite 部署适用。

## 2. before / after 证据（子进程级）

### 2.1 entrypoint 路由（`scripts/probe_entrypoint_dialect.py`）

python / uvicorn 换成**记录型 shim**（只记录 argv，不迁移库、不起服务），仅 fsguard 真跑：

| 用例 | before（10b9026） | after（a12b5f3） |
|---|---|---|
| PG DSN 走 `deploy/entrypoint-console.sh` | **exit 1**；`fsguard` 调用 1 次（exit 1）；迁移/uvicorn **0 次** | **exit 0**；`fsguard` **0 次**；迁移 + uvicorn 各 1 次 |
| SQLite DSN 走 entrypoint | exit 0；fsguard 1 次（exit 0）+ 迁移 + uvicorn | exit 0；fsguard 1 次（exit 0）+ 迁移 + uvicorn（**行为不变**） |

证据：`before_entrypoint_dialect.json` / `after_entrypoint_dialect.json`（DSN 口令已打码）。
after 的 stdout 关键行：`[entrypoint] 方言非 SQLite：跳过 fsguard（存储类型守卫仅对 SQLite 热库生效）…`。

### 2.2 迁移脚本（`scripts/migrate_and_bootstrap.py`）

| 用例 | before | after |
|---|---|---|
| PG DSN（真实测试库） | `exit 2`，`[fsguard] ERROR … 仅支持 SQLite` → 日志 `before_migrate_pg.log` | 单元用例（alembic/bootstrap 打桩）`exit 0`，输出 `[fsguard] SKIP 方言非 SQLite…` |
| PG DSN（不可达地址，真实进程） | — | `[fsguard] SKIP …` 后由 alembic 连接失败 `exit 1`，日志 `after_migrate_pg_unreachable.log`（证明**守卫已跳过**，失败原因是连不上库） |

### 2.3 fsguard CLI 出口（`scripts/probe_fsguard_cli_leak.py`，真实 PG DSN）

| 场景 | before | after |
|---|---|---|
| `FA_DB_FS_GUARD_ENABLED=0` + 带口令 PG DSN | `exit 0`，**口令命中 2 处**（WARNING + SKIP 各 1）、`user:pass@` 2 处 | `exit 0`，**口令命中 0**、`user:pass@` **0** |
| 守卫开启 + 带口令 PG DSN | `exit 1`，口令命中 0 | `exit 1`，口令命中 0（不变） |

证据：`before_fsguard_cli_leak.json` / `after_fsguard_cli_leak.json`（行文保留、口令替换为 `<PASSWORD>`）。

### 2.4 m-5 用例的“非空转”证明（基线 RED → 修复 GREEN）

在新用例**不改**的前提下，用基线 worktree（10b9026）跑：

```
2 failed, 1 passed, 3 deselected   # escape_hatch 两条 assert password not in … 真红
```

即该用例在“无方言差异”的同一代码里对旧实现是**真红**（不是空转）；修复后两条方言矩阵均 6 passed。

## 3. 双矩阵（G7：0 failed）

| 矩阵 | 基线（`docs/evidence/v11_w3_fix/`，@10b9026） | 本卡（本目录） | 新增用例 | 基线用例缺失 | failures/errors |
|---|---|---|---|---|---|
| SQLite 过渡期回归（`-m "not pg_only"`） | 1439 tests / 0 failed / 2 skipped / 598.9s | **1443 passed / 0 failed / 2 skipped / 542.2s**（1445 selected） | 6（全部为本卡新文件） | **0** | **0 / 0** |
| PostgreSQL 全量（`-m "not sqlite_only"`，每用例独立 schema） | 1298 tests / 0 failed / 6 skipped / 797.8s | **1298 passed / 0 failed / 6 skipped / 790.7s**（1304 selected） | 6（全部为本卡新文件） | **0** | **0 / 0** |

对账产物：`matrix_compare.json`（脚本 `scripts/compare_matrices.py`）；原始 JUnit：
`sqlite_matrix.xml` / `postgres_matrix.xml`，日志 `matrix_both.log`（`MATRIX_EXIT=0`）。
格式化（仅为 110 列）后本卡用例在两条方言各复跑一次：`format_rerun_sqlite.log` /
`format_rerun_postgres.log`（6 passed / 6 passed）。

## 4. 凭据零泄漏自检

`scripts/leak_check.py`：用 `secret/pg.env` 的 3 个真实口令扫本目录全部产物 + 本卡 6 个改动文件
→ `{"secrets_loaded": 3, "scanned_files": 20, "hits": [], "verdict": "NONE"}`
（`leak_check.json`；只报文件名，不打印命中片段）。

## 5. 复跑命令

```bash
WT=/opt/data/projects/flash-agent/.worktrees/t_d3a1286d        # 分支 v1.1/w3
PY=/opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python

# 双矩阵（串行，约 22min）
cd $WT && PYTHON=$PY JUNIT_DIR=$PWD/docs/evidence/v11_w3_ep scripts/test_matrix.sh both

# before/after 探针（需 PG 口令；脚本只输出计数/argv，证据自动打码）
set -a; . /opt/data/projects/flash-agent/secret/pg.env; set +a
export FA_TEST_PG_URL="postgresql+psycopg://${PG_OWNER_USER}:${PG_OWNER_PASSWORD}@${PG_HOST}:${PG_PORT}/${PG_DATABASE}?sslmode=disable"
cd $WT && $PY docs/evidence/v11_w3_ep/scripts/probe_fsguard_cli_leak.py \
  --out docs/evidence/v11_w3_ep/after_fsguard_cli_leak.json
$PY docs/evidence/v11_w3_ep/scripts/probe_entrypoint_dialect.py \
  --out docs/evidence/v11_w3_ep/after_entrypoint_dialect.json

# 对账 + 泄漏自检
$PY docs/evidence/v11_w3_ep/scripts/compare_matrices.py
$PY docs/evidence/v11_w3_ep/scripts/leak_check.py
```

## 6. 边界声明

- **未验证**：真实 `docker compose` 容器启动（本机无 compose 子进程/镜像；与 W3-4/W3-5 同一边界），
  以及真实 PG 库上的 `alembic upgrade`——迁移脚本的 PG 路径用打桩用例 + 不可达 DSN 的真实进程
  探针证明**路由正确**；PG 迁移/预检本身由 W3-3 与 PG 全量矩阵（1298 passed）覆盖。
- 本卡未改 `test_fs_guard.py`（fsguard 的 SQLite 语义不变），也未改任何 API/迁移/DB schema。
