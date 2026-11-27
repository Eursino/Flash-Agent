# v1.2 INTEGRATE-F1 证据包（F1 合入 main 的集成调和 + 迁移 0017）

- 卡片：`t_336c5bde`
- 集成支：`v1.2/integrate-f1`（`21d1c01` merge `32d42f4` + `585ddf1`；`8ee7cee` 交集用例与测试口径）
- 工作树：`/opt/data/profiles/backend_dev/cache/scratch/integ-f1`（独立 worktree，主工作树未触碰）
- **未 push / 未改 main**

## 结论一览

| 项 | 结果 | 证据文件 |
|---|---|---|
| PG 全量矩阵 | **2308 passed / 0 failed / 2 skipped**（2310 collected，1147.78s） | `logs/pg_matrix.log`、`logs/pg_matrix.xml`、`logs/pg_matrix_summary.log` |
| 迁移单 head | heads=`['0017_operation_type_provision']`，down=`0016_node_docker_tls`，`CHAIN_OK=True` | `logs/alembic_heads.log` |
| 升降级往返（PG 隔离 schema） | checks=7 failed=0（head→`downgrade -1`=0016→head） | `logs/migrate_roundtrip.log` |
| 契约三副本 | 111 paths，三副本 sha256 全等 `712c9ef8…f219f`；标准位置 worktree **2 passed** | `logs/contract_standard_location.log` |
| 凭据真实值（含连接 URL） | 13 个真实值 × 2783 文件 → **0 命中（CLEAN）** | `logs/credentials_scan.log` |
| 定向回归 | 424 passed / 0 failed（14 文件，真 PG） | 见工程日志 §6 |

## 两个 skip 的归因（不是回归）

1. `tests/test_fs_guard.py::test_f_type_read_is_unsigned` —— 64 位平台 `c_long`/`c_ulong`
   读数一致，用例自述无法复现符号位；N1/F1 的既有证据同样 skip。
2. `tests/test_openapi_contract_sync.py::test_contract_matches_live_app_spec[…/cache/docs/contracts/openapi.json]`
   —— 本 worktree 在 `cache/scratch/` 下，`ROOT.parents[1]` 落到 `cache/`，项目级副本
   相对路径不存在 ⇒ skip（环境产物）。**已在标准位置** `backend/wt-integrate-f1`（同一
   commit）复跑该文件：**2 passed**，两份副本都等于 live spec；该临时 worktree 已
   `git worktree remove --force` 清理。

## 失败尝试留痕

`logs/pg_matrix_attempt1_missing_env.log`：首次后台启动用了 `bash -lic` 新 shell，没继承
前台导出的 `FA_TEST_PG_URL`，PG 夹具整批 E（`FA_TEST_DB_DIALECT=postgres 需要 FA_TEST_PG_URL`）。
已 `kill -9` 该进程，并在**同一条命令内** source `secret/pg.env` + 拼装 `FA_TEST_PG_URL`
后重跑。上表数字全部来自重跑那轮。

## 复跑方法（凭据只从 secret 读，不落盘不回显）

```bash
cd <本 worktree>
set -a; . /opt/data/projects/flash-agent/secret/pg.env; . /opt/data/projects/flash-agent/secret/ssh.env; set +a
export FA_TEST_DB_DIALECT=postgres
export FA_TEST_PG_URL="postgresql+psycopg://${PG_OWNER_USER}:${PG_OWNER_PASSWORD}@${PG_HOST}:${PG_PORT}/${PG_DATABASE}"
export FA_PG_DUMP_BIN=$PWD/docs/evidence/v11_w3_4/scripts/shim/pg_dump
export FA_PG_RESTORE_BIN=$PWD/docs/evidence/v11_w3_4/scripts/shim/pg_restore
PYTHONPATH=$PWD /opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python \
    -m pytest -o addopts="" -m "not sqlite_only" --junitxml=docs/evidence/v12_integrate_f1/logs/pg_matrix.xml

python docs/evidence/v12_integrate_f1/scripts/alembic_heads.py
python docs/evidence/v12_integrate_f1/scripts/migrate_roundtrip.py
python docs/evidence/v12_integrate_f1/scripts/junit_summary.py docs/evidence/v12_integrate_f1/logs/pg_matrix.xml
python docs/evidence/v12_integrate_f1/scripts/scan_credentials.py $PWD /opt/data/projects/flash-agent/docs
```

## 与前后卡的边界

- 本卡只做**集成调和**：冲突全部取并集（详见工程日志 §2），不做审查报告里的 7 个 MINOR。
- 项目级 `docs/contracts/openapi.json` 已被本卡重导为与集成支 live spec 一致；若他卡之后
  再导出，以合入后 main 重导一次为准。
