# RT-001：启动期缓存配置 + Runtime ID 的 Schema 校验

> 审计补证轮把 RT-001 定性为**功能缺失**（不是证据不足）：隔离 Runtime 真机 7 例中，
> 缺 `provider.base_url`、缺整个 `runner` 段、`max_model_calls="abc"`、缺 `schema_version`
> 都**照常启动并执行**（`/ready` 200、`/v1/execute` 200 succeeded），日志没有校验错误；
> 坏数值要到执行时才 500；`applied` 坏 + `last_good` 好时也不回退。

实现：`runtime/startup_validation.py`（校验器）+ `runtime/config_store.py::validate_startup`
（读缓存配置 + 决策 + 落盘/日志）+ `runtime/service.py::create_app`（拒绝启动 + 拒绝执行）。

## 1. 关键字段清单（R-KEY）

| # | 字段 | 规则 | 来源 | 缺失时 |
|---|---|---|---|---|
| 1 | `runtime_id` | 非空；`^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$`；与控制面声明一致 | `FA_RUNTIME_ID` / 控制面运行时配置 | 拒绝启动（`RUNTIME_ID_INVALID`） |
| 2 | `schema_version` | 必须存在且为契约版本字符串（`"1.0"`） | `config.json` 生效配置 body | 拒绝启动 |
| 3 | `runner` | 必须是对象 | 同上 | 拒绝启动 |
| 4 | `runner.mode` | `direct` / `fast_tool` / `complex` | 同上 | 拒绝启动 |
| 5 | `runner.max_model_calls` | 整数 1..64（`true` 不算整数） | 同上 | 拒绝启动 |
| 6 | `runner.max_tool_rounds` | 整数 0..16 | 同上 | 拒绝启动 |
| 7 | `provider.base_url` | 非空字符串（URI） | 同上 | 拒绝启动（**不再静默回落 env**） |
| 8 | `provider.model` | 非空字符串 | 同上 | 拒绝启动 |

除清单外，整份配置还会用契约 Schema（`shared.protocols.config_schema.RUNTIME_CONFIG_SCHEMA`，
Console 发布校验同源）再跑一遍：其他段的类型/枚举/上限错误同样视为非法 —— 避免
「关键字段齐了、别的段写坏」仍然启动。

为什么 `provider.base_url`/`provider.model` 也算关键字段：审计实测「配置里缺 base_url、
env 有兜底 → 静默用 env 继续服务」，配置与真实生效端点不一致，且没有任何信号。
现在**有缓存配置时**必须完整；只有**完全没有缓存配置**的首次引导才允许按 env 解析
（`status=env_bootstrap`，口径如实回报）。

## 2. 启动决策表

| # | 缓存配置状态 | 结论 | `status` | 进程 | `/ready` |
|---|---|---|---|---|---|
| 1 | `applied` 合法 | 用 applied 服务 | `valid` / `source=applied` | 启动 | 200 |
| 2 | 只有 `last_good` 合法 | 用 last_good 服务 | `valid` / `source=last_good` | 启动 | 200 |
| 3 | `applied` 非法 + `last_good` 合法 | **回退 last_good**，applied 标记 unhealthy，`config.json.last_error` 记 `STARTUP_SCHEMA_INVALID` + `fallback_version_id` | `fallback_last_good` | 启动（不打断在线服务） | 200 |
| 4 | 无任何缓存配置（首次引导） | 按 env/内置默认解析 Provider | `env_bootstrap` / `source=env` | 启动 | 依赖 provider 可解析 |
| 5 | 有缓存配置但非法且无合法回退 | **拒绝启动** | `invalid` | 退出 | 无进程 |
| 6 | `runtime_id` 非法 / 与声明不一致 | **拒绝启动** | `invalid` / `code=RUNTIME_ID_INVALID` | 退出 | 无进程 |

拒绝启动的实现：`create_app` 里先算校验结论；FastAPI `lifespan` 第一行
`if not startup_validation.ok: raise StartupSchemaError(...)` —— uvicorn 直接以错误退出，
不会进入服务状态。同时：

- `/v1/execute`、`/v1/compare` 入口还有 `_require_startup_valid()` 二次闸门（即便绕过
  lifespan 也不执行），返回 `503 {"code": "STARTUP_SCHEMA_INVALID", "errors": [...]}`；
- `/health` 返回 `config_valid` 与完整 `startup_validation`（liveness 仍 200，便于排障）；
- `/ready` 未通过时 503 + 错误码 + 逐条字段错误；
- `GET /v1/config` 的 `summary.startup_validation` 同样带结论。

## 3. 「记录」落在哪

| 位置 | 内容 |
|---|---|
| 进程日志（`flashagent.runtime.store`） | 拒绝：`ERROR STARTUP_SCHEMA_INVALID runtime=<id> status=invalid fields=<逐条>`；回退：`WARNING STARTUP_CONFIG_FALLBACK applied=<bad> → last_good=<good>` |
| `<state_dir>/startup.json` | `{ok,status,source,runtime_id,checked_at,errors,applied_errors,version_id,fallback_from_version_id,code}`（原子写） |
| `<state_dir>/config.json` | 回退场景写 `last_error={code,message,version_id,at,fallback_version_id}` + `unhealthy_version_id` |
| `/health`、`/ready`、`/v1/config` | 同一份结论的接口视图 |

## 4. 验收断言（效果级）

`tests/test_rt001_startup_schema.py`（13 项，全绿）：

- 缺 `provider.base_url` / 缺 `runner` 段 / `max_model_calls="abc"` / 缺 `schema_version`
  → `TestClient(app)` 进入即抛 `StartupSchemaError`（**真机拒绝启动断言**），错误信息指出
  具体字段，`caplog` 有 `STARTUP_SCHEMA_INVALID`，`startup.json` 的 `ok=false`/`code`/`errors` 如实；
- 绕过 lifespan 直接打接口：`/v1/execute`、`/v1/compare` → 503 + `STARTUP_SCHEMA_INVALID`；
- 合法配置 → 启动，`/health.config_valid=true`，`/ready` 200，`/v1/config` 透出结论；
- `applied` 坏 + `last_good` 好 → 启动、`/ready` 200、`effective_config` 是 last_good、
  `unhealthy_version_id=v-bad`、`last_error.fallback_version_id=v-good`；
- Runtime ID 非法（空白/非法字符/超长）→ 拒绝启动、`code=RUNTIME_ID_INVALID`；
  与控制面声明不一致 → 同上；
- 无缓存配置 → `env_bootstrap` 允许启动；校验器清单覆盖（`provider.model` 空、
  `max_model_calls=True` 都必须报错）。

复现真机行为（进程内 app，与容器同一条启动路径）：

```bash
cd backend/flash-agent-backend
.venv/bin/python -m pytest tests/test_rt001_startup_schema.py -o addopts="" -q
```

容器里把 `config.json` 的 `provider.base_url` 删掉再启动：容器退出、日志出现
`STARTUP_SCHEMA_INVALID ... provider.base_url: 缺失或为空`，`/data/startup.json` 记
`ok=false` —— 不再是「起来了但悄悄用 env」。
