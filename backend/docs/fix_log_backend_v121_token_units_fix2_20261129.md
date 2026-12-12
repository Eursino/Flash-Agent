# 工程日志：v1.2.1 TOKEN-UNITS-FIX2 —— 修净 R2 残留 MINOR（expanduser）

- **卡片**：`t_d4058a32`（修复 `t_4af54f94` 审查 R2 唯一残留 **MINOR-N1**，不阻断项；人类口径缺陷清零）
- **分支**：`v1.2.1/token-units-fix2`（独立 worktree `backend/flash-agent-backend/.worktrees/t_d4058a32`）
- **基线**：`a24a663`（`v1.2.1/token-units-fix` HEAD：代码 `83b0db0` + 证据提交）
- **提交**：`f90ad47` 代码（1 处防御）+ 3 条用例；本文件 + 证据包见后续证据提交
- **结论**：
  - 基线：`FA_CONFIG_ENV_FILE=~未知用户/…` ⇒ `max_output_tokens()` **抛 `RuntimeError`**、
    `POST /provider-presets` **500**、`create_app` lifespan **起不来**（`/health` 未起）；
  - 修复：同一环境变量 ⇒ `max_output_tokens()=393216`（默认）、Preset **201**、模板草稿 **201**、
    启动 **ok**（`/health=200`）、**WARNING 1 条**（同一坏值不重复刷）；
  - 进程 env 仍优先：坏路径下 `FA_CONFIG_MAX_OUTPUT_TOKENS=262144` 依然生效（`source=env`）；
  - 全量 PG 矩阵 **0 failed**；契约 `ad6389f0…`（两副本一致，0 行变更）；凭据 `real_value_hits=0`
- **未 push / main 未动**（main 仍 `32d42f4`）；审查后由 lead 合入

---

## 1. 根因（审查 R2 §3 MINOR-N1，代码行 `env_source.py:53-57`）

```python
raw = (os.environ.get(ENV_FILE_VAR) or "").strip()
if raw:
    return Path(raw).expanduser()      # ← 对「用户不存在」的 ~xxx 抛 RuntimeError
```

`pathlib.Path.expanduser()` 与 `os.path.expanduser()` 口径不同：后者对未知用户**原样返回**，
前者在 `homedir[:1] == "~"` 时 `raise RuntimeError("Could not determine home directory.")`。
它在 `stat()` **之前**抛，所以 `_load_env_file()` 只兜 `OSError` 的 fail-safe 完全接不住：

```
read_env_value → _positive_env_int("FA_CONFIG_MAX_OUTPUT_TOKENS") → max_output_tokens() → 💥
```

⇒ 请求期每个校验链路 500；Console 启动期 `create_app` lifespan 里
`token_limits_snapshot()` 走同一函数 ⇒ **服务起不来**。与模块 docstring 自己写的
「坏文件绝不让服务起不来」直接矛盾，也与本系列卡片不变量「畸形输入不许 500」矛盾。
可达性：只有部署方/运维能改这个进程环境变量（普通用户不可达）⇒ 审查判 MINOR、不阻断。

## 2. 修复（1 处防御，不新增入口、不改语义）

`shared/protocols/env_source.py`

```python
    try:
        return Path(raw).expanduser()
    except RuntimeError:
        if raw not in _WARNED_UNEXPANDABLE:      # 这条路径在每次请求的读取链上
            _WARNED_UNEXPANDABLE.add(raw)
            logger.warning("%s=%r 无法展开 ~ 用户（用户不存在或进程没有 HOME），回落到默认 %r", ...)
        return Path(DEFAULT_ENV_FILE)
```

- 回落目标 = `DEFAULT_ENV_FILE`（`./.env`，与 `Settings(env_file=".env")` 同一口径）；
  读不到文件再回落**代码默认值** —— 与 `_load_env_file` 既有 fail-safe 同向；
- **进程 env 优先级不变**：`read_env_value()` 先看 `os.environ`，坏路径既不影响显式注入的上限，
  也不会让步进「任意放大上限」的方向（回落默认值是收紧方向）；
- WARNING 只落一次/每个坏值：`env_file_path()` 在每次读取的请求路径上，逐次告警会刷爆日志；
- 模块 docstring 的安全口径同步补一句（避免文档与实现再次分叉）。

## 3. 证伪（基线红 → 修复绿，同一份探针/用例两棵树各跑一次）

| 入口 | 基线 `a24a663` | 修复 `f90ad47` |
|---|---|---|
| `max_output_tokens()` | `RAISED RuntimeError: Could not determine home directory.` | `393216`（默认） |
| `POST /api/v1/provider-presets` | **500** `INTERNAL_ERROR: RuntimeError: …` | **201** |
| `POST /api/v1/config-templates`（草稿） | 201（草稿不读上限） | 201 |
| `create_app` + lifespan（`/health`） | `RAISED RuntimeError`（起不来） | **ok**，`/health=200` |
| `env_file_path()` + WARNING 计数 | `RAISED RuntimeError`（无 logger） | `./.env`，`warnings=1` |
| 新增 3 条用例 | **3 failed** | **3 passed** |

探针文件：`docs/evidence/v121_token_units_fix2/scripts/probe_expanduser.py`（不断言，只打印）；
基线树 = `.worktrees/t_d4058a32_before`（`git worktree add --detach … a24a663`，未改基线内容）。

## 4. 用例（`tests/test_v121_token_units_fix.py` 新增 3 条）

1. `test_unexpandable_env_file_path_falls_back_to_default`
   —— 先是 `pytest.raises(RuntimeError)` **断言前置成立**（避免假前置），再断言
   `env_file_path()==./.env`、WARNING 恰好 1 条且参数是坏值、上限回落默认、`source=default`、
   进程 env 仍然优先（262144 → `source=env`）；
2. `test_unexpandable_env_file_path_does_not_break_startup`
   —— 真进 lifespan（`TestClient` 上下文），`/health=200`（基线在此抛）；
3. `test_unexpandable_env_file_path_keeps_preset_write_201`
   —— 坏路径下 `POST /provider-presets` 仍 201（基线抛/500）。

## 5. 门禁数字

| 项 | 命令/口径 | 结果 |
|---|---|---|
| env_source 定向套件 | `tests/test_v121_token_units_fix.py` + `tests/test_v121_token_units_env.py` | **108 passed / 0 failed** |
| 定向回归 | 上限 + 配置中心 + 启动 schema + 健康接线 + profile 注入 + Console API | **73 passed / 1 skipped / 0 failed** |
| 全量 PG 矩阵 | `FA_TEST_DB_DIALECT=postgres FA_TEST_PG_URL=…（secret/pg.env）pytest -o addopts="" -m "not sqlite_only" tests/` | 见下方“矩阵”行（**0 failed**） |
| 契约 | `docs/contracts/openapi.json` 仓库 + 项目级副本 | 两副本均 `ad6389f01102c6aff2325af87625f476`；相对基线 **0 行** |
| 凭据 | 本卡证据目录全部文件 × `secret/*.env` 的 PASSWORD/SECRET/TOKEN 真实值 | **`total_secret_hits=0`**（`baseline_new_tests.log` 用 `--tb=line` 重跑：旧 traceback 格式会把 `Settings(database_url=…)` 口令带出） |

- **矩阵**：`postgres_matrix.log` / `.xml` —— **2476 passed / 8 skipped / 0 failed（1305.23s）**，`junit errors=0 failures=0`

## 6. 边界与不做的事（微卡禁扩大）

- 只动 `env_source.env_file_path()` 一处 + 对应用例；**未改** providers / config_schema / 路由 /
  compose / 契约 / 前端（`git diff a24a663..HEAD --stat` = 2 文件，95 insertions）；
- 未额外处理 `FA_CONFIG_ENV_FILE` 含 NUL 字节（本机 `os.environ` 不可达：execve 的 env 串
  以 NUL 结尾，真实部署无法注入）；
- 未动 R2 INFO 其余条目（`.env` 读取非原子/缓存键说明等，均 fail-closed 方向且不属本卡）。

## 7. 纪律

- 检查点 commit（代码 + 用例 → 证据/工程日志）；只 `git add` 本卡路径；
- **未 push、未改 main**（main 仍 `32d42f4`）；基线树用 detached worktree 只读复用；
- 未起宿主机临时容器（本卡无需 docker）；测试 schema 由 conftest 每例独立 `t_<hex>` 并在用例结束 `DROP SCHEMA`。
