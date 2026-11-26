# 证据包 — v1.1 FIX-J-BE-SCHEMA（收尾卡 t_f0c2ca53）

- **缺陷**：`docs/test_report_v11_journey.md` §4 — P2-1（SkillFileOut 缺 `body`）、P2-3（`backup_restore_drill.py --dialect postgres` 不可用）、P3-4（部署命令镜像 `:latest`）
- **分支**：`v1.1/fix-j-be-schema`，基线 `2b3ec7d`（FIX-J3-P1 之后），本卡 HEAD 见 `git log`
- **前序卡** `t_742d1919` 已把源码 patch 落盘（未 commit，预算耗尽于 pg shim 未读先写被拒）；本卡只做 **commit + 测试 + 证据 + complete**
- 所有结论都是**布尔断言 / 计数**；证据里不出现任何真实口令（`credentials_scan.log` = 0 命中）

## 1. 文件

| 文件 | 内容 |
|---|---|
| `targeted.log` | 定向用例（PG 方言）：`test_skill_api.py`(29) + `test_fix_j_be_p3_4_image_tag.py`(6) + `test_openapi_contract_sync.py`(2) → **37 passed** |
| `baseline_p21_red.log` | 同一新增用例在基线树 `2b3ec7d`（detached worktree）上 → **1 failed，`KeyError: 'body'`** |
| `pg_drill.log` / `pg_drill.json` | 修复后 `--dialect postgres` 端到端（`--pg-url` 自带口令）：**rc=0 / 15 PASS**，`credential_source=pg_url` |
| `pg_drill_ambient_password.log` / `.json` | 修复后同场景（`--pg-url` 无口令 + ambient `PGPASSWORD`，且 `FA_PG_DUMP_BIN`/`FA_PG_RESTORE_BIN` 指向部署 wrapper）：**rc=0 / 15 PASS**，`credential_source=pg_url+PGPASSWORD` |
| `p23_hijack_ab.json` / `.log` | ①（alembic 目标被 `FA_DATABASE_URL` 抢占）A/B 探针：基线 vs 修复 |
| `baseline_pg_drill_hijack_report.json` | 基线在 ① 场景下写出的演练报告（失败原文 `relation "fa_users" does not exist`） |
| `contract_skillfileout.json` / `.log` | 导出契约里 `SkillFileOut` 的真实 schema（证明字段表未塌成 `{}`） |
| `postgres_matrix.log` / `postgres_matrix.xml` | PG 全量矩阵（`-m "not sqlite_only"`） |
| `credentials_scan.log` | 零泄漏自检（6 个真实 secret 取值扫全部产物 + 探针 scratch） |
| `scripts/leak_check.py` | 上面的扫描器 |
| `scripts/junit_summary.py` | JUnit 交叉核对（不靠日志末行） |
| `scripts/probe_hijack_ab.py` | ① 的 A/B 探针主程序（空临时库充当生产库，读表数证明迁移打到哪） |

## 2. P2-1 `SkillFileOut.body`（含收尾卡补修的契约塌空）

| 项 | 基线 `2b3ec7d` | 本卡 |
|---|---|---|
| `GET /skills/{id}/versions?include_body=true` 的 `files[].body` | **不存在**（`KeyError: 'body'`） | SKILL.md 与脚本正文都在，`sha256(body)==sha256`、`len(body)==size_bytes` |
| `include_body=false` 的响应形状 | 无 `body` 键 | 无 `body` 键（历史形状保持，零回归） |
| 契约 `components.schemas.SkillFileOut` | 4 字段（无 body） | 4 字段 + 可选 `body`（`required` 不含 body） |

**收尾卡补修（必须，否则本卡的「契约同步」验收是假绿）**：首版 WIP 用
`model_serializer(mode="wrap") -> Any` 实现「未请求则丢键」，但 FastAPI 导 OpenAPI 走 pydantic 的
**序列化模式**，模型 schema 会被整体塌成 `"SkillFileOut": {}` —— 文件对象的 `rel_path` /
`sha256` / `size_bytes` / `content_kind` 全从契约里消失，前端按契约生成的类型变成空对象。
修法：模型实现 pydantic 官方钩子 `__get_pydantic_json_schema__`，剥掉 core schema 的
`serialization` 键再交给 handler；运行时丢弃逻辑仍由 serializer 决定（两种形状都有用例）。
复核：`contract_skillfileout.log` = `properties: [body, content_kind, rel_path, sha256, size_bytes]`

## 3. P2-3 `backup_restore_drill.py --dialect postgres`

修复后两种真实环境形态都 rc=0（15/15 PASS）：

| 形态 | 口令来源 | 部署 wrapper | 结果 |
|---|---|---|---|
| `--pg-url` 自带口令 | `credential_source=pg_url` | 已设置（被 drill 剥离） | rc=0 / 15 PASS |
| `--pg-url` 无口令 + ambient `PGPASSWORD` | `credential_source=pg_url+PGPASSWORD` | 已设置（被 drill 剥离） | rc=0 / 15 PASS |

### ① alembic 目标被 `FA_DATABASE_URL` 抢占（A/B）

探针建一个**空**临时库 `fa_probe_hijack_target` 充当「生产库」并设成 `FA_DATABASE_URL`，
然后分别用基线树与本卡树跑 `--dialect postgres`：

| 树 | rc | `[PASS]` | `[FAIL]` | 「生产库」里的 `fa_*` 表数 |
|---|---|---|---|---|
| 基线 `2b3ec7d` | **1** | 1 | 1（`演练未抛异常`） | **36**（迁移被打到了「生产库」！） |
| 本卡 | **0** | 15 | 0 | **0**（迁移只打演练临时库） |

基线失败原文（`baseline_pg_drill_hijack_report.json`）：
`relation "fa_users" does not exist` —— 与现场 J5-5 报错同一句；根因是演练源库 0 表
（迁移跑到别人的库去了）。修复后同一场景「生产库」保持 0 表，证明演练目标与
`FA_DATABASE_URL` 完全解耦。

> ②（备份子进程 DSN/口令与 `--pg-url` 不同源）的两种失败形态在现场复现见前序卡记录；
> 本卡用「wrapper 已设置 + ambient PGPASSWORD」的组合真实跑通，且演练报告里
> `native_binaries.stripped_overrides` 记录了被剥离的两个 env。

## 4. P3-4 部署镜像 tag

- `console/build_info.py`（新增）：`FA_BUILD_VERSION` → 镜像根 `BUILD_VERSION`（可选兜底）→
  `APP_VERSION=0.1.0`；tag 过 `^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$`，**永不 latest**。
- `console/config.py`：`deployment_runtime_image`/`deployment_node_image` 默认留空，启动期派生
  `<repo>:<tag>`；显式配置成 `:latest` 或无 tag → `ConfigValidationError`（fail-closed）。
- `deploy/Dockerfile.{console,node,runtime}`：`ARG/ENV FA_BUILD_VERSION`。
- 用例 `tests/test_fix_j_be_p3_4_image_tag.py`（6 例，见 `targeted.log`）：默认值、`FA_BUILD_VERSION`
  注入、显式配置优先（含带端口 registry）、`latest`/无 tag 拒启、`POST /runtimes/{id}/enrollment`
  的 `deployment.image` 与 settings 一致且命令文本无 `:latest`。

## 5. 复现

```bash
S=/opt/data/projects/flash-agent/backend/flash-agent-backend
cd $S
export PATH=$S/docs/evidence/v11_w3_4/scripts/shim:$PATH          # 本机无 PG 客户端：pg_dump/pg_restore 转发到测试服务器容器
export FA_PG_DUMP_BIN=$PATH/pg_dump FA_PG_RESTORE_BIN=$PATH/pg_restore

# 定向
PYTHON=$PWD/.venv/bin/python JUNIT_DIR=$PWD/docs/evidence/v11_fix_j_be_schema \
  scripts/test_matrix.sh postgres tests/test_skill_api.py tests/test_fix_j_be_p3_4_image_tag.py \
  tests/test_openapi_contract_sync.py

# 演练（口令只经 env，脚本内不落盘）
set -a; . ../../secret/pg.env; set +a
export FA_TEST_PG_URL="postgresql+psycopg://$PG_OWNER_USER:$PG_OWNER_PASSWORD@$PG_HOST:$PG_PORT/$PG_DATABASE?sslmode=disable"
.venv/bin/python scripts/backup_restore_drill.py --dialect postgres --pg-url "$FA_TEST_PG_URL" \
  --workdir /opt/data/profiles/backend_dev/cache/scratch/drill-work \
  --report docs/evidence/v11_fix_j_be_schema/pg_drill.json

# ① A/B 探针（baseline 树 = detached worktree @ 2b3ec7d）
.venv/bin/python docs/evidence/v11_fix_j_be_schema/scripts/probe_hijack_ab.py \
  /opt/data/profiles/backend_dev/cache/scratch/fixjb-base $PWD \
  docs/evidence/v11_fix_j_be_schema/p23_hijack_ab.json

# PG 全量矩阵
PYTHON=$PWD/.venv/bin/python JUNIT_DIR=$PWD/docs/evidence/v11_fix_j_be_schema \
  scripts/test_matrix.sh postgres
.venv/bin/python docs/evidence/v11_fix_j_be_schema/scripts/junit_summary.py \
  docs/evidence/v11_fix_j_be_schema/postgres_matrix.xml

# 零泄漏
.venv/bin/python docs/evidence/v11_fix_j_be_schema/scripts/leak_check.py
```
