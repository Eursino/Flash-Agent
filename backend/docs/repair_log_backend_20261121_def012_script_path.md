# 修复日志 · DEF-012 启动脚本模块路径（P1，2026-11-21）

任务：`t_59be0bca`（backend_dev）。范围：DEF-012 修复 + scripts 审计 + 子进程级回归 +
docker 复现验证 + 文档 + OpenAPI 77/79 核对。**无 push**，全部为本地 commit。

## 1. 缺陷与根因

`deploy/entrypoint-console.sh` 与运维手册都是「直接执行脚本」方式：

```bash
python scripts/migrate_and_bootstrap.py --database-url ...
```

此时 `sys.path[0] = /app/scripts`（**不含** `/app`），脚本内任何 `from console.*` 都会
`ModuleNotFoundError: No module named 'console'`。

旧版把「首次 console import」放在 `command.upgrade()` **之后**：alembic 的
`console/migrations/env.py` 已经 `from console.db.base import Base`，等于把 `console`
灌进了 `sys.modules`，所以这个缺陷长期被掩盖。新版把 fsguard（迁移前存储检测）提前到迁移之前，
成为进程内**首次** `console.*` 导入 → 新镜像启动即崩（人类部署 80ec0fbb 时实测）。

pytest 以仓库根为 rootdir 运行，`console` 天然可导入，**进程内单测永远测不出这个缺陷** ——
必须用子进程复刻 entrypoint 的执行方式。

## 2. 修复

### 2.1 `scripts/migrate_and_bootstrap.py`

```python
ROOT = Path(__file__).resolve().parents[1]
# DEF-012：直接执行时 sys.path[0] 是 <repo>/scripts，不含仓库根
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
```

放在 fsguard / alembic 的任何 `console.*` 导入之前；显式插入使优先级**高于** Dockerfile ENV
与外部 `PYTHONPATH`，任何启动方式都生效。

### 2.2 顺带修复：`--database-url` 被 `FA_DATABASE_URL` 静默覆盖（docker 复现时实测命中）

`console/migrations/env.py` 的 URL 优先级是 `-x db_url=` > `FA_DATABASE_URL` > `alembic.ini`。
镜像里 `FA_DATABASE_URL` 恒有值，脚本原来只写 `alembic.ini` → 迁移落到 env 指向的库、
bootstrap 写 `--database-url` 指向的库 → `no such table: fa_roles`（用人类的 docker 复现命令
`sqlite:////tmp/t.db` 实测复现，见 `docs/evidence/def012/url_override_before.log`）。
修复：`cfg.cmd_opts = argparse.Namespace(x=[f"db_url={database_url}"])`，让 CLI 参数真正优先。

> 这条是 DEF-012 的**部署阻断连带项**：不修它，人类的复现命令即使过了 import 关也会失败在
> `no such table: fa_roles`，无法满足"docker 复现必须成功"。

### 2.3 `scripts/` 审计

`docs/evidence/def012/scripts_path_audit.log`（逐个文件打印首个 `console.*` 导入行号与
`sys.path.insert` 行号）：

| 脚本 | 结论 |
|---|---|
| `scripts/migrate_and_bootstrap.py` | **缺**引导 → 本次修复 |
| `scripts/backup_restore_drill.py` | 已有 `sys.path.insert`（line 41），OK |
| `scripts/export_openapi.py` | 已在 `build_app()` 内引导（line 25），OK |
| `scripts/compose_smoke.py` | 不导入项目模块，无需处理 |
| `scripts/probes/*.py`、`scripts/evidence/*.py` | 均有引导，OK |

## 3. 子进程级回归测试

新增 `tests/test_script_entrypoints.py`（5 个用例）：

| 用例 | 内容 |
|---|---|
| `test_migrate_and_bootstrap_runs_without_pythonpath` | entrypoint 同款：`<python> scripts/migrate_and_bootstrap.py --database-url sqlite:///<tmp> --admin-*`，**清除 PYTHONPATH**、`cwd=仓库根`（模拟 `/app`），断言无 `ModuleNotFoundError`、exit=0、输出「迁移完成」、库文件非空 |
| `test_cli_database_url_wins_over_env` | 同时设 `FA_DATABASE_URL` 与 `--database-url`，断言迁移只落在 CLI 指向的库（守卫 §2.2 回归） |
| `test_direct_exec_scripts_can_import_console[migrate/backup/export]` | 三个「直接执行 + import console」脚本以 `--help` 子进程启动，import 阶段不得 ModuleNotFound |

- **before**：`docs/evidence/def012/before_subprocess.log` → `2 failed, 3 passed`
  （失败原因正是 `ModuleNotFoundError: No module named 'console'`，line 43 fsguard 导入）
- **after**：`docs/evidence/def012/after_subprocess.log` → `5 passed`

测试用 fsguard 先探测 `/tmp` 是否本地盘，不是本地盘时 `skip`（避免把 fail-closed 守卫的
正常拒绝误报成回归失败）。

## 4. docker 复现（人类原始命令，不带 PYTHONPATH）

```
docker run --rm --entrypoint sh flash-agent-console:<tag> -c \
  'cd /app && python scripts/migrate_and_bootstrap.py --database-url sqlite:////tmp/t.db \
   --admin-username admin --admin-password "Passw0rd!2026"'
```

| 阶段 | 证据 | 结果 |
|---|---|---|
| before（修复前镜像，tag `:before`） | `docker_build_before.log` / `docker_repro_before.log` | `ModuleNotFoundError`，`container_exit=1` |
| after（修复后镜像，tag `:after`） | `docker_build_after.log` / `docker_repro_after.log` | 0001→0006 全部迁移 + `迁移完成：roles_created=6 admin_created=True`，`container_exit=0` |
| 复查（本轮重跑，确认镜像内确含修复） | `docker_repro_after_recheck.log`（脚本 `recheck_docker_repro.sh`） | 镜像内脚本头部可见 `sys.path` 引导；`container_exit=0` |

镜像/容器已清理：`docker rmi fa-def012-console:before fa-def012-console:after` + 删除本次构建
产生的 dangling 镜像；`docker ps -a` 无 def012 残留。

## 5. 全量回归

`docs/evidence/def012/full_pytest_final.log` + `full_pytest_final.xml`（`-o addopts=""`，
junitxml 为准）：**562 passed, 1 skipped**（xml `tests=563 failures=0 errors=0`）。
skip 为既有条件性用例。
（前一轮修复态另有一份 `full_pytest.log`：560 passed / 1 skipped，本轮多了 2 个契约同步用例。）

## 6. 文档

| 文件 | 变更 |
|---|---|
| `docs/deployment/08_operations.md` | 新增 §2.5.5「全栈升级 checklist（console/mock-llm/mock-mcp）」：mock-mcp 不随 console 依赖链重建 → 必须单独 `up -d mock-mcp mock-llm` + `docker ps`/digest 全栈版本一致性核对 + 契约 paths 核对方法；§2.5.2 标准升级步骤加第 4 步指向它 |
| `docs/deployment/08_operations.md` | 新增 §2.5.6「已废弃：DEF-012 的 `PYTHONPATH=/app` 临时绕过」：修复后必须删除该变量（否则长期掩盖脚本路径缺陷），并给出删除后的自证命令 |
| `docs/deployment/09_troubleshooting.md` | 新增 §2.6：直接执行 `scripts/*.py` 报 `ModuleNotFoundError` 的根因/解法 |
| `docs/deployment.md` | §4.2 迁移与引导加 DEF-012 说明（PYTHONPATH 绕过删除 + `--database-url` 现在真正优先）；§9 部署验收清单加第 7、8 项（脚本直跑 / 全栈版本一致） |

## 7. 核对项：live OpenAPI 77 vs 导出 79

结论：**导出无假差，不需要修改契约**；77 来自「运行中的容器不是在该 commit 上重新构建」。

| 证据 | 内容 |
|---|---|
| `docs/evidence/def012/openapi_paths_before.log` | 同进程口径：`create_app().openapi()` = **79** paths，`docs/contracts/openapi.json` = **79**，双向差集 0、方法级漂移 0、顶层键一致 |
| `docs/evidence/def012/openapi_live_http.log` | **真实 HTTP**：uvicorn 起 `console.main:app`，curl `/openapi.json` = **79** paths，与仓库契约逐 path 一致（`check_openapi_drift.py` 双向差集 0） |
| `docs/evidence/def012/openapi_paths_history.log` | 历史 commit 的 paths 数：73(11-19) → 73 → 74(11-20) → 74 → 74 → 74 → **79**(11-21 06:14 企微 DEF-008 一次性 +5) → 79 → 79 → 79(80ec0fbb)。**从未出现 77** |

即：任何本仓库 commit 的 app/契约都不可能是 77；77 只可能来自旧镜像未重建（与运维教训 1
"mock-mcp 不随 console 升级自动重建"同源），按 08 章 §2.5.5 第 2 步核对 digest 即可定位。

为防止这类"导出 vs 实现"再次漂移，新增 `tests/test_openapi_contract_sync.py`：断言 app 实际
spec 与 `docs/contracts/openapi.json`（仓库副本 + 项目级副本）**完全相等**（含 paths 集合与
components/info）。2 用例通过。

## 8. commit 列表（本地，未 push）

| commit | 内容 |
|---|---|
| `bc0c21c` | fix(scripts): DEF-012 启动脚本自带 sys.path 引导（含 URL 优先级修复、子进程回归用例、before/after/docker/URL 证据） |
| `576eec2` | docs(DEF-012)：运维 checklist + PYTHONPATH 绕过废弃 + 排障条目 + 契约同步回归 + 本日志（14 文件） |

## 9. 遗留说明

- 未发现其他缺陷；`scripts/` 其余脚本均已有引导，未做无谓改动。
- 建议（非阻塞）：人类部署侧删除 compose override 里的 `PYTHONPATH: /app`，并用 §2.5.6
  的自证命令复跑一次；下次升级按 §2.5.5 核对 mock-mcp/mock-llm 的 digest。

## 10. 收尾复验（任务 `t_ada80dc1`，新会话接力，HEAD=`576eec2`）

前序卡 `t_59be0bca` 因平台持久化故障中断，核心修复已入库（`bc0c21c`）。收尾轮**不重写代码**，
只做检查点提交 + 逐项独立复验，全部证据落在 `docs/evidence/def012/`：

| # | 项 | 本轮实测（证据文件） | 结果 |
|---|---|---|---|
| 1 | 检查点提交 | 14 个未提交文件（3 文档 + 9 证据/脚本 + 1 测试 + 修复日志）→ `576eec2` | 树干净 |
| 2 | scripts/ 同模式审计（独立复核） | AST 扫描 15 个脚本的「首个项目导入行号 vs `sys.path.insert/append` 行号」→ `scripts_path_audit_recheck.log` | **15/15，missing_guard=0**（`compose_smoke.py` 无项目导入，N/A） |
| 3 | 子进程级回归（干净环境无 PYTHONPATH） | `env -u PYTHONPATH pytest tests/test_script_entrypoints.py` → `subprocess_regression_recheck.log` | **5 passed**（含 entrypoint 同款直跑、`--database-url` 压过 `FA_DATABASE_URL`） |
| 4 | docker 复现（人类原命令，本轮从 HEAD 重建镜像） | `docker_build_wrapup.log` + `docker_repro_wrapup.log` + `wrapup_docker_repro.sh` | 容器内 `PYTHONPATH=[<unset>]`；0001→0006 全部迁移 + `roles_created=6 admin_created=True`；**`container_exit=0`** |
| 5 | 镜像/容器清理 | `docker rmi fa-def012-console:wrapup` + 具名容器 `rm -f` | `docker images`/`docker ps -a` 无 def012 残留 |
| 6 | OpenAPI 77/79 核对（真实 HTTP） | `sh live_openapi_check.sh` → `openapi_live_http_wrapup.log` | live **79** vs 契约 **79**，双向差集 0，方法级漂移 0，`compare_exit=0` |
| 7 | 文档核对 | `08_operations.md` §2.5.5（全栈升级 checklist）/§2.5.6（PYTHONPATH 绕过必须删除）、`09_troubleshooting.md` §2.6、`deployment.md` §4.2 + §9 第 7/8 项 | 已在 `576eec2` 入库 |
| 8 | 全量回归 | `env -u PYTHONPATH pytest -o addopts=""` → `full_pytest_final.log` / `.xml` / `.txt` | **562 passed, 1 skipped**；junitxml `tests=563 failures=0 errors=0 skipped=1`（skip 为 64 位平台无法复现符号位问题的既有条件用例），382s |

结论：DEF-012 及其连带项（`--database-url` 被 env 覆盖）在**代码、子进程回归、真实镜像直跑、
运维文档、契约一致性**五个层面均已闭环；无新增缺陷。**未 push**（本地 3 个 commit：
`bc0c21c` 代码修复 / `576eec2` 运维文档与核对结论 / 本证据提交）。

