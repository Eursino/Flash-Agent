# 证据包：v1.2.1 TOKEN-UNITS-FIX2（t_d4058a32）

修复审查 R2（`t_4af54f94` / `docs/code_review_report_v121_token_units_be_r2.md`）唯一残留的
**MINOR-N1**：`FA_CONFIG_ENV_FILE` 写成展开不了的 `~未知用户` 时，`pathlib.Path.expanduser()`
抛 `RuntimeError`，沿 `read_env_value → _positive_env_int → max_output_tokens()` 上抛 →
请求期 **500**、Console 启动期（`create_app` lifespan 的 `token_limits_snapshot()`）**起不来**；
同时与模块 docstring 自己的 fail-safe 承诺相矛盾。

- **基线**：`a24a663`（`v1.2.1/token-units-fix` HEAD）—— 独立 detached worktree（`.worktrees/t_d4058a32_before`），未改基线树
- **修复**：分支 `v1.2.1/token-units-fix2`（`62db94c` 起）
- **数据库**：测试服务器真实 PostgreSQL 16.16（`FA_TEST_PG_URL` 来自 `secret/pg.env`，仅进子进程 env），每用例独立 `t_<hex>` schema
- **解释器**：主仓 `.venv`（Python 3.13.5），`PYTHONPATH=<worktree>`

## 修复面（1 行级防御）

`shared/protocols/env_source.py::env_file_path()`

```python
    try:
        return Path(raw).expanduser()
    except RuntimeError:          # ~用户 不存在 / 容器内没有 HOME
        ... 回落 Path(DEFAULT_ENV_FILE) + 一条 WARNING（同一坏值只告警一次）
        return Path(DEFAULT_ENV_FILE)
```

口径：进程环境变量仍然**永远优先**（`read_env_value` 先看 `os.environ`）；只有
`FA_CONFIG_ENV_FILE` 这一个**文件路径**坏掉时回落 `./.env`，读不到再回落默认值 ——
与模块既有「坏文件绝不让服务起不来」一致，不新增任何入口/不改契约。

## 文件索引

| 文件 | 内容 | 结论 |
|---|---|---|
| `baseline_unknown_home_probe.log` | 探针 @ `a24a663`（坏 `~用户`） | `max_output_tokens` **RAISED RuntimeError** / Preset **500** / 启动 **RAISED** |
| `fix_unknown_home_probe.log` | 同一探针 @ 修复分支 | `max_output_tokens` **393216** / Preset **201** / 模板草稿 **201** / 启动 **ok** / WARNING **1 条** |
| `baseline_new_tests.log` | 新增 3 条用例 @ `a24a663` | **3 failed**（回落 / lifespan / Preset 写入） |
| `fix_new_tests.log` | 同上 @ 修复分支 | **3 passed** |
| `targeted_token_suite.log` | token 两个定向套件（`test_v121_token_units_fix.py` + `test_v121_token_units_env.py`） | **108 passed / 0 failed** |
| `targeted_regression.log` | 定向回归（上限/配置中心/启动 schema/健康接线/profile 注入/Console API） | **73 passed / 1 skipped / 0 failed** |
| `postgres_matrix.log` / `postgres_matrix.xml` | 全量 PG 矩阵（`-m "not sqlite_only"`，每用例独立 schema） | **2476 passed / 8 skipped / 0 failed**（1305.23s，junit `errors=0 failures=0`） |
| `contract_check.log` | 契约 md5（仓库 + 项目级两副本）+ 相对基线的契约差异 | 两副本均 `ad6389f0…`，契约 **0 行变更** |
| `credential_scan.log` | 改动面 6 文件 + 本目录的凭据真实值扫描（17 个 needle，来自 `secret/*.env`） | `real_value_hits=0` |
| `scripts/probe_expanduser.py` | 证伪探针（同一份文件跑两棵树，**不断言**） | — |

## 复现命令

```bash
set -a; . /opt/data/projects/flash-agent/secret/pg.env; set +a
export FA_TEST_DB_DIALECT=postgres
export FA_TEST_PG_URL="postgresql+psycopg://${PG_OWNER_USER}:${PG_OWNER_PASSWORD}@${PG_HOST}:${PG_PORT}/${PG_DATABASE}?sslmode=disable"
cd <worktree> && PYTHONPATH=$PWD /opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python \
  -m pytest -o addopts="" -m "not sqlite_only" \
  --junitxml=docs/evidence/v121_token_units_fix2/postgres_matrix.xml tests/
```

## 说明

- 探针里的 `~fa-no-such-user-9f3a` 是**肯定不存在**的用户名（用例内先用
  `pytest.raises(RuntimeError)` 断言该写法确实会让 `Path.expanduser()` 抛错，避免“假前置”）。
- 回落日志只在**同一个坏值第一次**出现时打印（`_WARNED_UNEXPANDABLE`），因为
  `env_file_path()` 在每次请求的读取链上，逐次告警会刷爆日志。
- 已知边界（不在本卡范围）：`FA_CONFIG_ENV_FILE` 内含 NUL 字节的写法在本机
  `os.environ` 不可达（execve 的 env 串以 NUL 结尾），未额外处理；文件读非原子性
  属 R2 INFO-3（fail-closed 方向），本卡未动。
