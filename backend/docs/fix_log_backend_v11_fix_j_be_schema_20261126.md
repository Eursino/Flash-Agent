# FIX-J-BE-SCHEMA（t_742d1919）修复记录

- **卡**：`[v1.1][FIX-J-BE-SCHEMA] SkillFileOut.body + 演练脚本 + 镜像 tag`
- **基线**：backend `main@2b3ec7d`（FIX-J3-P1 合入后），分支 `v1.1/fix-j-be-schema`
- **缺陷来源**：`docs/test_report_v11_journey.md` §4 P2-1 / P2-3 / P3-4
- **时间**：2026-11-26（UTC）

## P2-1 SkillFileOut 未声明 body（前端「另存草稿/基于版本预填」拿不到正文）

- **根因**：`console/services/skill_service.py::file_payload(include_body=True)` 已产出
  `files[].body`，但 `console/api/schemas.py::SkillFileOut` 没声明该字段 → FastAPI 用
  `response_model` 序列化时把未声明键**静默剥离**（HTTP 200 但无正文，前端预填空 + 脚本 0 B）。
- **修法**：`SkillFileOut` 增加 `body: str | None = None`，并用 `model_serializer(mode="wrap")`
  在**未请求正文时保持历史响应形状**（`include_body=false` 的响应里 `body` 键不出现，
  既有契约/用例零回归；`fa_skill_files.body` 是 NOT NULL 列，`None` 恒等于「未请求」）。
- **契约**：`docs/contracts/openapi.json` 重导（108 paths，前后端两份副本 + 仓库副本同步）。
  - **收尾卡补修（必须）**：`model_serializer(mode="wrap")` 的返回标注是 `Any`，而 FastAPI 导
    OpenAPI 用的是 pydantic 的**序列化模式** —— 首版 WIP 导出的 `SkillFileOut` 直接塌成
    `"SkillFileOut": {}`（`rel_path` / `sha256` / `size_bytes` / `content_kind` 全从契约里消失，
    前端按契约生成的类型会变成空对象，比 P2-1 本身更糟）。修法：模型上实现 pydantic 官方钩子
    `__get_pydantic_json_schema__`，剥掉 core schema 的 `serialization` 键再交给 handler →
    契约回到「字段全表 + 可选 `body`」，运行时「未请求则丢键」仍由 serializer 决定。
    证据：`docs/evidence/v11_fix_j_be_schema/contract_skillfileout.json`（导出后该 schema 的
    真实片段）与 `tests/test_openapi_contract_sync.py`（2 passed，两份契约逐字节等于 live spec）。
- **回归用例**：`tests/test_skill_api.py::test_versions_include_body_returns_file_bodies`
  —— `include_body=true` 的 HTTP 响应里 SKILL.md 与脚本正文都在，且 `sha256(body)` / `len(body)`
  与 `sha256` / `size_bytes` 自洽；`include_body=false` 时键不出现。
- **A/B**：同一用例在基线 `2b3ec7d` 上 **1 failed**（`files["SKILL.md"]["body"]` KeyError），
  修复后 **passed**。

## P2-3 `scripts/backup_restore_drill.py --dialect postgres` 不可用

现场两条失败路径（`docs/test_report_v11_journey.md` J5-5）对应三个根因，全部修掉：

1. **alembic 目标被 `FA_DATABASE_URL` 抢占（①）**：`console/migrations/env.py` 的 URL 优先级是
   `-x db_url` > `FA_DATABASE_URL` > alembic.ini；drill 只设了 ini 占位值 → 容器里（`FA_DATABASE_URL`
   恒有值）迁移打到生产库（head 已最新 → 空转），临时源库 0 表 → `relation "fa_users" does not exist`。
   修法：与 `scripts/migrate_and_bootstrap.py::alembic_config` 同源，用 alembic 官方
   `cmd_opts=argparse.Namespace(x=[f"db_url={database_url}"])` 传 `-x db_url`。
2. **备份子进程 DSN/口令与 `--pg-url` 不一致（②）**：
   - 部署侧 `FA_PG_DUMP_BIN/FA_PG_RESTORE_BIN` 指向运维 wrapper（`/opt/fa-bin/pg_dump_wrap.sh`，
     从 `FA_DATABASE_URL` 取口令覆盖 `PGPASSWORD`）→ 演练临时库与它不同源。修法：drill 在本进程内
     **剥离这两个 override**，回落到原生 `pg_dump`/`pg_restore`，子进程命令与 `PGPASSWORD` 只来自
     `--pg-url`（并在报告里记 `native_binaries.stripped_overrides` + 一条检查）。
   - `--pg-url` 不带口令、靠 ambient `PGPASSWORD` 连库时：psycopg/alembic 能连（迁移成功），但
     `console/db/backup.py::_pg_subprocess_env` 会剥掉所有 `PG*` 变量，只按 URL 里的口令注入 →
     子进程 `fe_sendauth: no password supplied`。修法：drill 把 ambient `PGPASSWORD` **折进** URL
     （`credential_source=pg_url+PGPASSWORD`），建库/迁移/备份/恢复四步共用同一份真口令；
     建/删临时库的管理连接也改用折叠后的 URL。
3. **部署镜像里的 `backup.py` 仍是 hotfix 前的旧实现**（现场取证：容器内
   `_as_pg_url(Engine)` 仍是 `make_url(str(target.url))` → 口令被渲染成 `***`）——这是 HOTFIX-BACKUP
   （`700b2cc`）已修的问题，本卡不改，只记入结论：**升级镜像后**演练才能在本机原生路径跑通。

### 端到端取证（在 55 机 console 容器内真实执行，未改部署）

| 模式 | 被测代码 | 结果 |
|---|---|---|
| A1 | 基线 drill + 部署镜像（`FA_DATABASE_URL` 指向生产库） | rc=1，`relation "fa_users" does not exist`（①复现） |
| A2 | 基线 drill + 无口令 URL + ambient `PGPASSWORD` + 不设 `FA_DATABASE_URL` | rc=1，`pg_dump: fe_sendauth: no password supplied`（②复现） |
| B1f | 修复后 drill + hotfix `backup.py`（`FA_DATABASE_URL` 仍在） | **rc=0，15/15 PASS**，`credential_source=pg_url` |
| B2f | 修复后 drill + hotfix `backup.py`（无口令 URL + ambient `PGPASSWORD`） | **rc=0，15/15 PASS**，`credential_source=pg_url+PGPASSWORD` |

> B1f/B2f 的 `FA_PG_DUMP_BIN` 仍指向运维 wrapper（证明「剥离」生效），演练库由 `finally` 清理。

本地（本机 PG 16.16 + pg_dump/pg_restore 传输垫片）：修复后 `--dialect postgres` **rc=0 / 15 PASS**；
同一命令在基线 `2b3ec7d` 上 **rc=1**（`relation "fa_users" does not exist`）。

## P3-4 部署命令镜像 tag 用 `latest`

- **根因**：`console/config.py` 的默认值写死 `flash-agent-runtime:latest` / `flash-agent-node:latest`，
  而镜像按版本 tag 发布（现场宿主只有 `flash-agent-runtime:36d48994`，**没有任何 `latest`**），
  照抄注册向导的命令即 `pull access denied`。
- **修法**：新增 `console/build_info.py`（镜像 tag 唯一来源）：
  `FA_BUILD_VERSION` → 镜像根 `BUILD_VERSION` 文件 → `APP_VERSION`（`0.1.0`），**不再有 latest 兜底**；
  `Settings._resolve_deployment_images` 在启动期派生 `<repo>:<tag>`，显式配置优先，落成
  `latest`/无 tag 时 **fail-closed**（`ConfigValidationError`）。
- **构建侧**：三个 Dockerfile 增加 `ARG/ENV FA_BUILD_VERSION`，构建命令
  `docker build --build-arg FA_BUILD_VERSION=$(git rev-parse --short HEAD) ...`
  （与三件套镜像 tag 同源）。
- **回归用例**：`tests/test_fix_j_be_p3_4_image_tag.py`（6 例）：默认值 = `<repo>:0.1.0` 且过
  `validate_image`；`FA_BUILD_VERSION=36d48994` → `<repo>:36d48994`；显式配置（含带端口的 registry）
  优先；`latest` / 无 tag 启动即拒；`POST /runtimes/{id}/enrollment` 的 `deployment.image` 与
  `settings.deployment_runtime_image` 一致且命令文本无 `:latest`。

## 验证数字（收尾卡 t_f0c2ca53 亲跑）

- 定向（PG 方言，`docs/evidence/v11_fix_j_be_schema/targeted.log`）：`test_skill_api.py` 29 例 +
  `test_fix_j_be_p3_4_image_tag.py` 6 例 + `test_openapi_contract_sync.py` 2 例 → **37 passed**。
- A/B（P2-1）：同一新增用例在基线树 `2b3ec7d` 上 **1 failed**（`KeyError: 'body'`，
  `baseline_p21_red.log`）→ 本卡 **passed**。
- A/B（P2-3 ①）：`p23_hijack_ab.json` —— 基线 rc=1 且把 36 张表迁到了「生产库」（`fa_probe_hijack_target`），
  本卡 rc=0 / 15 PASS 且「生产库」0 表。
- 演练端到端（P2-3 ②）：两种口令来源各 **rc=0 / 15 PASS**（`pg_drill*.json`，`credential_source`
  分别为 `pg_url` / `pg_url+PGPASSWORD`，部署 wrapper 已设置且被剥离）。
- PG 全量矩阵（**验收口径，无 shim**，`postgres_matrix_noshim.log` / `noshim/postgres_matrix.xml` /
  `postgres_matrix_noshim_summary.log`）：**1483 collected / 1475 passed / 8 skipped / 0 failed / 0 errors**
  （907.62s）。8 skip 全为环境产物：6× 无 pg_dump/pg_restore（`test_backup_endpoints`、
  `test_upgrade_replay_does_not_run_backup_twice` 等按用例自身逻辑 skip）+ 1× 平台符号位
  （`test_fs_guard::test_f_type_read_is_unsigned`）+ 1× 契约副本位；与基线 `2b3ec7d` 的
  `postgres_matrix_without_pgclient`（1468 passed / 8 skipped / 0 failed）同口径，差额 = 本卡新增 7 例。
- 附：**配了 shim 的同矩阵**（`postgres_matrix.log`，非验收口径）为 1480 passed / 1 skipped / **2 failed**，
  两条失败（`test_backup_endpoints`、`test_upgrade_replay_does_not_run_backup_twice`）pg_dump 报
  `schema "t_<hex>" does not exist`；二者单独跑在基线树与本卡树上均 2 passed
  （`baseline_shim_backup_red.log`、`targeted_backup_isolation.log`），属 shim 转发路径 + 全量顺序下的
  既有用例 env 串味（与本卡源码无关），已按「用例自身 skip」的验收口径复跑取 0 failed。
- 凭据：`credentials_scan.log` → `scanned_files=37 secret_values=6 hits=0 verdict=NONE`
  （drill 报告只记 `credential_source` 与 DSN 元信息，不含口令）。
