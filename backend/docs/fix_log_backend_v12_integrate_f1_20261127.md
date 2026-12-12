# 工程日志：v1.2 INTEGRATE-F1 —— F1 provisioning 合入 main 的集成调和 + 迁移重编号 0017

- 卡片：`t_336c5bde`（[v1.2][INTEGRATE-F1] F1 合入集成调谐+迁移0017+矩阵重验）
- 集成支：`v1.2/integrate-f1`（从 `main@32d42f4` 建，`git merge --no-ff v1.2/w2-7-protocol@585ddf1`）
- 工作树：`/opt/data/profiles/backend_dev/cache/scratch/integ-f1`（独立 `git worktree`；
  主工作树有他人 stash-pop 残留 `UU`，未触碰）
- **未 push、未改 main**：lead 核验后由其 FF 合入推送。

## 1. 为什么由本卡做（而不是 lead 手工合并）

lead 手工合并被 abort，原因只有两类，均不是产品缺陷：

1. **F1×N1 多文件重叠**：两条线都改了 `node/control_client.py`、`node/backends.py`、
   心跳写入路径（`console/services/runtime_service.py`）、`console/api/routes/fleet.py`
   的导入区，以及 3 个 head 断言测试；
2. **迁移撞号**：main 的 N1 已占 `0016_node_docker_tls`，F1 的
   `0016_operation_type_provision` 必须顺延 0017。

合并没有任意一侧可以「择一丢弃」的冲突：全部是**互补**（N1 的容器后端遥测/动态能力集
+ F1 的 provisioning 能力/注册表/Label 校验）。因此本卡的做法是**逐处取并集**，
并补一条 F1×N1 交集用例把组合语义钉住。

## 2. 冲突解决清单（8 个冲突文件 + 3 个跟随修正）

| 文件 | 冲突性质 | 解决 |
|---|---|---|
| `node/backends.py` | `__all__` 导出块 | 双方并集：N1 的 `DOCKER_TLS_STATES`/`node_capabilities`/`docker_tls_report` + F1 的 `ProvisionPolicy`/`ContainerSpec`/pull 策略/`MANAGED_CONTAINER_LABEL`；`docker_tls_report` 去重（只留一处） |
| `node/control_client.py` | ①导入块 ②模块常量 ③注册载荷 ④HELLO 载荷 ⑤心跳载荷 | ①导入并集（`DOCKER_TLS_STATES`/`docker_tls_report`/`node_capabilities` + `ProvisionPolicy`）②`_TLS_TEXT_MAX` 与 `NODE_CAPABILITIES`/`CODE_REGISTRY_FAILED` 并存 ③④沿用 N1 的 `enroll_payload`/`hello_payload`（能力走 `_telemetry_payload()` → `node_capabilities()`）⑤心跳保留 N1 的 `payload` 结构并**补上** F1 要求的 `capabilities` 字段（三处同源） |
| `console/services/runtime_service.py` | 心跳写入块 | 并集：先 `node_telemetry_service.store_docker_tls(...)`（N1），再「字段存在才覆盖」写 `capabilities_json`（F1，不把旧 Node 的能力清空） |
| `console/api/routes/fleet.py` | `console.services` 导入块 | 并集：`confirmation_service`/`deprovision_service`/`node_telemetry_service`/`runtime_service` 全部导入 |
| `scripts/sqlite_upgrade/manifest.json` | 冻结链 head + 条目 | 追加式合并：`0016_node_docker_tls` 保留、新增 `0017_operation_type_provision`（sha256 重算）、`head_revision`=0017、provenance 说明补记顺延原因 |
| `tests/test_migration_dialects.py` | 2 处 head 断言 | 单 head 改为 `0017_operation_type_provision`（升降级往返里同改） |
| `tests/test_pg_backup.py` | 2 处 `alembic_head` 断言 | 改为 `0017_operation_type_provision` |
| `tests/test_pg_matrix.py` | 3 处 head 断言 | 改为 `0017_operation_type_provision` |
| `tests/test_v12_w2_1_operation_type_migration.py` | 无冲突但**必然要改**（该卡的迁移门禁测试） | `REVISION`/冻结链文件名/`__v0016`→`__v0017`/`PRAGMA user_version = 17`/`test_single_head_is_0017` 全部同步 |
| `scripts/sqlite_upgrade/README.md` | 无冲突但描述过期（16 个 revision） | 改为 17 个 revision（0001→0017） |
| `console/services/operation_service.py` | 注释指向迁移号 | 「DB CHECK 见迁移 0016」→ `0017` |

**未丢失任何一侧**：`git diff --diff-filter=D --name-only 32d42f4 21d1c01` = 空
（合并相对 main 零删除），`git diff --diff-filter=R` = 空（无隐式改名）。

## 3. 能力集并集语义（F1×N1 交集的唯一实质决策）

合并前两条线各有一套「Node 能力集」事实源：

- N1：`node_capabilities(backend)` —— **动态**推导，没配 `FA_NODE_DOCKER_API` 就不报 `docker_api`；
- F1：`list(shared.protocols.provisioning.NODE_CAPABILITIES)` —— 静态四元组，含 `container_provision`。

合并口径（**唯一实现 = `node.backends.node_capabilities()`**，注册/HELLO/心跳三处共用）：

| 后端状态 | capabilities | 同一次上报里的 docker_tls |
|---|---|---|
| 配了 Docker API（TLS 材料齐全/缺失都算） | `["docker_api","supervisor","labels","container_provision"]` | 摘要上报（`ok` / `missing` 等） |
| 未配置 | `["supervisor","labels"]` | `state=not_configured, degraded=false` |

理由：`container_provision` 必须与 `docker_api` **同源同位**——没有容器后端的 Node
既不能建容器也不能 provisioning。若保留静态四元组，Console 会把 provision 派给一个
必然 503 的 Node；若只留动态三元组，Console 会以 `NODE_PROVISION_UNSUPPORTED`
把**能 provisioning** 的新 Node 误判成旧 Node、逼回人工命令。两侧任一单独保留都是错的。

`node/control_client.py::NODE_CAPABILITIES` 保留为**协议级参照**（完整能力清单，供
文档/上限比对），不再直接上线；`_TLS_TEXT_MAX`/`CODE_REGISTRY_FAILED` 等常量原样保留。

策略面（镜像前缀白名单/网络白名单/pull 策略）不进能力集：`container_provision`
表示「有能力」，不表示「任何镜像都被允许」——那由 `ProvisionPolicy` 在动作时 fail-closed 判。

## 4. 迁移重编号（0016 → 0017）

| 改动 | 位置 |
|---|---|
| revision id / `down_revision='0016_node_docker_tls'` / docstring / 编号说明 | `console/migrations/versions/0017_operation_type_provision.py`（`git mv` 自 0016_*.py） |
| SQLite 12 步重建的临时表名 `fa_operations__v0016` → `__v0017` | 同上 + `scripts/sqlite_upgrade/ddl/0017_operation_type_provision.sql` |
| 冻结链 SQL 文件名 + 文件头 `revision`/`down_revision` | `scripts/sqlite_upgrade/ddl/0017_operation_type_provision.sql`（`git mv`） |
| `PRAGMA user_version = 16` → `17` | 同上（`test_migrate_sqlite_to_pg.py` 用 `int(code_alembic_head()[:4])` 交叉校验） |
| `head_revision` / 新条目 / sha256 / provenance 说明 | `scripts/sqlite_upgrade/manifest.json` |
| 所有 head/user_version 断言（漏一处测试红） | `grep -rn "0016_operation_type_provision\|user_version" tests/` 逐条同步 |

`alembic heads` 实测：`['0017_operation_type_provision']`，`bases=['0001_initial']`，
链 `…0015_audit_runtime_id → 0016_node_docker_tls → 0017_operation_type_provision`
（单 head、线性，日志见 `docs/evidence/v12_integrate_f1/logs/alembic_heads.log`）。

## 5. 验证（本卡亲跑）

| 项 | 命令/口径 | 结果 |
|---|---|---|
| 定向回归（F1 全部 + N1 全部 + 交集 + 迁移） | 14 个测试文件，`FA_TEST_DB_DIALECT=postgres` + 真 PG | **424 passed / 0 failed** |
| 契约三副本 | `scripts/export_openapi.py` 重导 + 前端快照同步 | 111 paths，三副本 sha256 全等 `712c9ef8…f219f`；`test_openapi_contract_sync` 仓库副本 PASSED |
| PG 全量矩阵 | `-m "not sqlite_only"`，2310 collected，junitxml 落证据 | `<见 §6>` |
| 迁移升降级往返（PG 隔离 schema） | `docs/evidence/v12_integrate_f1/scripts/migrate_roundtrip.py` | `<见 §6>` |
| 凭据真实值扫描（含连接 URL） | 13 个真实值（3 角色 × 3 种 URL 形态 + 各 env）扫 2775 文件 | **0 命中** |

## 6. 数字（定稿）

| 项 | 命令 | 结果 |
|---|---|---|
| **PG 全量矩阵** | `FA_TEST_DB_DIALECT=postgres FA_TEST_PG_URL=<拼装> FA_PG_DUMP_BIN/FA_PG_RESTORE_BIN=<shim> pytest -m "not sqlite_only" --junitxml=…` | **2308 passed / 0 failed / 2 skipped**（2310 collected，19:07 / 1147.78s）；JUnit 交叉核对 `tests=2310 failures=0 errors=0 skipped=2` |
| 2 个 skip 归因 | ①`test_fs_guard::test_f_type_read_is_unsigned`（64 位平台符号位不可复现，非本卡引入，N1/F1 证据同红同跳）②`test_openapi_contract_sync[…/cache/docs/contracts/openapi.json]`（worktree 在 `cache/scratch/` 下，项目级副本相对路径解析到 `cache/`，属环境产物） | ②已用**标准位置** worktree（`backend/wt-integrate-f1` @ 8ee7cee）复跑该文件：**2 passed**（仓库副本 + 项目级副本都等于 live spec） |
| 迁移升降级往返 | `scripts/migrate_roundtrip.py`（PG 隔离 schema `t_<hex>`，结束 `DROP SCHEMA CASCADE`） | **checks=7 failed=0**：head=0017 放行 provision/deprovision → `downgrade -1`=**0016_node_docker_tls** 且 CHECK 恢复 8 值 → 0016 的 `fa_nodes.docker_tls_json` 仍在 → re-upgrade head=0017 再次放行 |
| 定向回归 | 14 个测试文件（F1 全部 + N1 全部 + 交集 + 迁移/备份矩阵） | **424 passed / 0 failed** |
| 契约三副本 | `python scripts/export_openapi.py --output <项目根>/docs/contracts/openapi.json --repo-output docs/contracts/openapi.json` + 前端快照 `cp` | 111 paths；`docs/contracts/openapi.json`（仓库）/ 项目根 `docs/contracts/openapi.json` / `frontend/flash-agent-frontend/tests/contract-snapshot/openapi.json` sha256 全等 = `712c9ef89a53411bcf7f4ea943d1450b99b25f6bc1f1b94cefdb3a573f8f219f` |
| 凭据真实值扫描 | `scripts/scan_credentials.py <worktree> <项目根/docs>` | secret_values=**13**（含 3 角色 × userinfo/psycopg DSN/plain DSN）、files=**2783**、chars≈60.1M → `real_value_hits=0`，**VERDICT=CLEAN** |

## 7. 证据与复跑

`docs/evidence/v12_integrate_f1/`：

| 文件 | 内容 |
|---|---|
| `logs/pg_matrix.log` / `logs/pg_matrix.xml` | 全量矩阵原始输出与 JUnit（0 failed） |
| `logs/pg_matrix_summary.log` | JUnit 汇总 + 两条 skip 的用例名与原因 |
| `logs/pg_matrix_attempt1_missing_env.log` | **失败尝试留痕**：首次后台启动没继承 `FA_TEST_PG_URL`（`bash -lic` 新 shell），PG 夹具全 E；已 kill 后带 env 重跑（本节数字来自重跑） |
| `logs/alembic_heads.log` | heads/bases/全链（0017 单 head，down=0016_node_docker_tls，`CHAIN_OK=True`） |
| `logs/migrate_roundtrip.log` | 升降级往返 7 checks |
| `logs/contract_standard_location.log` | 标准位置 worktree 的契约双参数 **2 passed** |
| `logs/credentials_scan.log` | 真实值扫描（命中的行已打码），含模式面清单 |
| `scripts/` | `alembic_heads.py` / `migrate_roundtrip.py` / `junit_summary.py` / `scan_credentials.py`（均可直接复跑） |

## 8. 边界与教训

- **未做**：不 push、不改 main；不修审查报告里的 7 MINOR（不在本卡范围，且均不阻断）。
- **偏差记录**：`docs/fix_log_backend_v12_w2_1_20261127.md` / `_w2_7_…md` 是当时卡的
  历史工程日志，其中「迁移 0016」是当时的真实状态，**不改写历史**；本文件即顺延记录。
- **并行卡风险**：项目级 `docs/contracts/openapi.json` 是共享竞争文件；本卡重导后
  三副本同 sha，若后续他卡再导出需以合入后 main 为准再导一次。
