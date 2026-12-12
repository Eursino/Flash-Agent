# 工程日志：v1.2.1 TOKEN-UNITS-FIX —— 修复审查 r1 的 2 MAJOR + MINOR

- **卡片**：`t_9bd98757`（修复 `t_1e241507` 审查 approved=false：0B/2MAJOR/5MINOR/6INFO）
- **分支**：`v1.2.1/token-units-fix`（独立 worktree `backend/flash-agent-backend/.worktrees/t_9bd98757`）
- **基线**：`9f76b16`（`v1.2.1/token-units-env` HEAD，代码 `823f0be` + 证据）
- **提交**：`83b0db0` 代码 + 用例 + compose + 文档 + 证据脚本；本文件 + 证据包见后续证据提交
- **结论**：
  - **MAJOR-1**：审查的 9 次 500（3 输入 × 3 接口）→ **0 次**（草稿 201 / Preset 400 / validate 200+valid=false），
    Runtime `config_errors` / `schema_errors` 由「抛 ValueError」→ **1 条中文校验错误**（fail-closed 不抛）；
  - **MAJOR-2**：`.env` 里的 `FA_CONFIG_MAX_*` 由「providers 看不见」→ **改完下一请求即生效**
    （`.env` 524288 → 512000 过 / 1M 拒），compose 三服务补 `x-config-token-env` 接线；
  - 定向：**118 passed**（48 新用例 + 70 既有 token 用例）；基线同一份新用例：**收集期 ImportError + 9×500**；
  - 变异：**m1 / m2 / m6 全部被新用例杀死**（审查指出的 m2/m6 存活 → 现在 3F/1F/6F）；
  - 全量 PG 矩阵：见 §6；契约 `ad6389f0…`（两副本一致，schema 未变）；凭据 `real_value_hits=0`
- **未 push / main 未动**（main 仍 `32d42f4`）；审查后由 lead 合入

---

## 1. MAJOR-1（安全）：`parse_token_limit` 全路径收敛，畸形输入只能 4xx

**根因**：`str.isdigit()` 对 `'²'`（U+00B2）/ 全角 / 阿拉伯-印度数字为 `True`，`int()` 抛
`ValueError`；4301 位数字串触发 CPython 的整数串转换上限（4299 位）。`except` 只捕
`TokenUnitError` ⇒ 异常穿透 `@app.exception_handler(Exception)` → 500；Runtime 侧
`config_errors` 没有外层捕获 → 启动期直接抛。

**修复**（`shared/protocols/providers.py`）

| 输入 | 旧行为 | 新行为 |
|---|---|---|
| `"²"` / `"1²"` / `"１００"` / `"١٢٣"` | `int()` 静默/崩（`²` 崩、全角静默 100） | `TokenUnitError`（`isascii() and isdigit()` 才走数字分支） |
| `"9"*4301` / `"1"+"0"*5000` | `ValueError` → 500 | `TokenUnitError`「超出 token 数可表示范围」（`len>18` 先拒，不调 `int()`） |
| `10**5000`（int）/ `1e308`（float） | `repr()` 自己会抛 → 500 | `TokenUnitError`；错误文案用 `_safe_repr()`（截断、兜异常） |
| `"999…M"`（换算后 > int64） | 巨整数进入 schema/JSON 层（后续格式化崩） | `TokenUnitError`（`_bounded`：只拒量级，`0`/负数仍交给 `minimum` 给可读文案） |

兜底同源：`config_schema._token_field_error()` / `normalize_token_units()` 在 `TokenUnitError`
之外再捕 `ValueError` / `OverflowError`（防御性，正常不可达）；`coerce_token_limit()` 读取
路径任何解析异常 → 回落默认值。**这条链上不再有能变成 500 的路径。**

## 2. MAJOR-2：把 `.env` 真正接到机制上（两种部署形态）

**根因**：机制读 `os.environ`（每次现取），但 pydantic `env_file` 只把值读进 `Settings`，
**不写 `os.environ`**；compose 也没有 `env_file`/两个键 ⇒ 运维按文档改 `.env` 完全无效。

**修复（a）bare-metal / 直接跑 uvicorn：新增 `shared/protocols/env_source.py`**

读取顺序（每次现取，不缓存值）：

1. `os.environ`（docker/compose 注入的进程环境，**永远优先**）；
2. `FA_CONFIG_ENV_FILE` 指向的文件（默认 `./.env`，与 `SettingsConfigDict(env_file=".env")`
   同一路径口径）——按 `(mtime_ns, size, inode)` 缓存**解析结果**，每次只多一次 `stat`，
   所以改 `.env` 后**下一请求**就是新值；
3. 默认值。

解析是朴素 `KEY=VALUE`：不执行、不展开 `${…}`、不插值；行首 `#` 注释；**值里的 `#` 保留**；
成对引号剥离；文件缺失/不是普通文件/读不出来 → 视作没有该键（fail-safe 回落默认）。
`console.config.Settings` 增 `config_max_input_tokens` / `config_max_output_tokens`（`str|None`，
不做 int 强转，避免一个笔误让 Console 起不来），`create_app` 启动日志打印
`token_limits input=…(env|env_file|default) output=…`。

**修复（b）compose 拓扑**：`deploy/docker-compose.yml` 新增

```yaml
x-config-token-env: &config-token-env
  FA_CONFIG_MAX_INPUT_TOKENS: ${FA_CONFIG_MAX_INPUT_TOKENS:-1048576}
  FA_CONFIG_MAX_OUTPUT_TOKENS: ${FA_CONFIG_MAX_OUTPUT_TOKENS:-393216}
```

并 `<<: *config-token-env` 合并进 **console / runtime / node** 三个服务的 `environment`
（`x-env` 这个不存在的段从文档里删掉了）。容器环境只在创建时注入 ⇒ 文档写明
「改 `deploy/.env` 后 `docker compose up -d` 重建容器生效」。

**修复（c）文档**：`05_runtime.md` §2.3 增加 `FA_CONFIG_ENV_FILE` 行 + 真实接线说明；
`07_config_secrets.md` 与 `.env.example` 把「下一请求即生效」按形态写清（bear-metal 实时 /
compose 需重建），并写明 env 只认 ASCII 十进制正整数、低于下限会被钳制。

## 3. MINOR 五项

| MINOR | 修复 |
|---|---|
| 1 非 ASCII 数字被静默接受 | 数字分支收紧为 `isascii() and isdigit()`（与契约 `pattern` 一致）；`１００`/`١٢٣` → 400 / 校验错误 |
| 2 非标量输入双文案（英文 type + 中文单位） | `iter_schema_errors()` 对两个 token 字段**同时丢弃 `pattern` 与 `type`** 错误，只留中文一条；`minimum/maximum` 保留 |
| 3 env < 固定下限 → 区间倒置锁死 preset | `_positive_env_int(..., minimum=)`：输入下限 2048 / 输出下限 1，低于则**钳制 + WARNING（同类只告警一次）**；`resource_service` 与 `default_runtime_config()` 的默认值按 `min(default, 上限)` 收紧 ⇒ 默认值不再撞自己被收紧的上限 |
| 4 env 实时性 / 发布期归一 无承重测试 | 新增 `test_env_ceiling_applies_without_manual_sync`（**不手工 sync**）、`test_publish_normalizes_units_written_directly_to_db`（绕服务层直写库 `"384K"` → publish 后落 int 且 sha 一致）；变异 m2/m6 由此变红 |
| 5 `test_executor._health` 口径分叉 | 改用 `config_schema.config_errors()`（`sync_token_bounds` + 归一 + 单位文案 + http 语义，与 Console 下发判定同一入口） |

## 4. 证伪（基线 9f76b16 ↔ 修复 83b0db0，同一份探针）

```
PROBE M1  (input, /config-versions, /config-templates, /provider-presets)
基线 9f76b16:  ('²', 500, 500, 500)  ('1²', 500, 500, 500)  ('9999…(4301 位)', 500, 500, 500)  → 500_count = 9
修复 83b0db0:  ('²', 201, 201, 400)  ('1²', 201, 201, 400)  ('9999…(4301 位)', 201, 201, 400)  → 500_count = 0

Runtime 侧（startup_validation）
基线:  config_errors / schema_errors -> RAISED ValueError: invalid literal for int() …
       （4301 位）-> RAISED ValueError: Exceeds the limit (4300 digits) …
修复:  config_errors -> 1 error（provider/max_tokens: …），schema_errors -> 0（不抛）

.env 可见性（probe_dotenv_visibility.py，同一进程不重启）
基线:  settings.config_max_output_tokens = <no such Setting field>
       providers.max_output_tokens() = 393216     ← .env 里的 524288 完全不可见
       改 .env -> 1048576 后仍是 393216           ← 「改 .env 生效」不成立
       real os.environ=524288 -> 524288
修复:  settings.config_max_output_tokens = 524288
       providers.max_output_tokens() = 524288     ← .env 生效
       改 .env -> 1048576 后 = 1048576            ← 下一请求即生效（无需重启）
       real os.environ=524288 -> 524288           ← 真 env 仍优先
```

## 5. 变异（承重）

| 变异 | 改法 | 结果 |
|---|---|---|
| **m1** | `max_output_tokens()` 恒返回默认（忽略 env） | **6 failed**（env 相关全部红） |
| **m2** | 删 `schema_errors()` 与 `validate_config_body()` 里**两处** `sync_token_bounds()` | **3 failed**（审查报告里它曾 0F **存活**） |
| **m6** | `publish_version` 去掉发布前归一 | **1 failed**（审查报告里它曾 0F **存活**） |

## 6. 回归与矩阵

- 定向：`tests/test_v121_token_units_fix.py` + `tests/test_v121_token_units_env.py` +
  `tests/test_v121_max_tokens_ceiling.py` → **118 passed**（`targeted_regression.log`）。
- 全量 PG 矩阵（`scripts/test_matrix.sh postgres`，真实 PG 16；`var/test-evidence/postgres_matrix.xml`
  已归档）：**2473 passed / 8 skipped / 0 failed（1296.08s = 21m36s）**。
  8 个 skip 与基线同因：7 个 `requires_pg_client_tools`（本机无 `pg_dump`/`pg_restore`）+
  1 个 `test_f_type_read_is_unsigned`（64 位平台符号位不可复现）。用例总数 2433 → **2481**
  （新增 48 条），pass+skip 与总数一致。
- 契约：schema 无变化 ⇒ `docs/contracts/openapi.json` 与项目级副本均 `ad6389f0…`（逐字节一致，未重导）；
  `test_openapi_contract_sync` 在矩阵里 PASSED。
- 凭据：`needles=5 real_value_hits=0`（只扫改动面 + 证据目录，不打印取值）。

## 7. 纪律

- 只 `git add` 本卡路径（15 文件）；未 push；main 未动（仍 `32d42f4`）；
- 基线/修复探针跑在独立 worktree（`before` detached 9f76b16），未改基线树；
- 无宿主机临时容器（compose 证据用 PyYAML 解析 + 真进程环境变量模拟，未声称跑过 `docker compose config`）。
