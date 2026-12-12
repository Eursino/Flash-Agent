# v1.2.1 TOKEN-UNITS-ENV 证据包：token 上限 env 可配置 + provider 输入/输出支持 K/M 单位

- **分支**：`v1.2.1/token-units-env`（worktree `.worktrees/t_f9c88ee8`，基线 `f899870` =
  `v1.2.1/fix-max-tokens` HEAD；未 push、main 未动）
- **提交**：`823f0be` 代码 + 用例 + 契约 + 文档；本证据包见证据提交
- **人类批准**（在 FIX-MAXTOKENS 基础上）：① 上限改 `.env` 可配置；② 默认输入
  1048576(1M)、输出 393216(384K)；③ 配 provider 时最大输入/输出 token 允许 M/K 单位
  （不分大小写）
- **取证环境**：真实 PostgreSQL（测试服务器，每用例独立 `t_<hex>` schema）；worktree 无
  `.venv` → 主仓解释器 + `PYTHONPATH=<worktree>`
- **结论**：**57 新用例 / 定向 70 例全绿**、**全量 PG 矩阵 2433 collected / 2425 passed /
  8 skipped / 0 failed（1252.29s）**、基线 `f899870` 探针全红 → 修复全绿、env 上限
  **改完下一请求即生效**、变异 **2/2 承重**、契约 `ad6389f01102c6aff2325af87625f476`
  （两副本逐字节一致）、凭据 `real_value_hits=0`

---

## 1. 一句话

人类反馈「`max_tokens` 只能填死数字、上限还得改代码」→ 本卡把**输入/输出 token 上限**
收敛成 `shared.protocols.providers` 的单一来源函数（读 `FA_CONFIG_MAX_INPUT_TOKENS` /
`FA_CONFIG_MAX_OUTPUT_TOKENS`，默认 1M / 384K），并让 `provider.context_window` /
`provider.max_tokens` 接受 **整数或 `262k` / `384K` / `1M` 这类带 K/M 单位的字符串**
（K=1024、M=1048576，二进制口径）。单位字符串在 Console 写库边界（模板 / 版本 / 草稿 /
发布）统一归一成 int，**存储恒为 int**；上限在**每次校验前现取 env**，所以改 `.env` 后
下一请求/下一次 validate 立刻按新上限判（不需要重导契约或重启进程）。

## 2. 落点清单（`git show 823f0be --stat`）

| 文件 | 改动 |
|---|---|
| `shared/protocols/providers.py` | **新增** `ENV_MAX_INPUT_TOKENS` / `ENV_MAX_OUTPUT_TOKENS`、`DEFAULT_MAX_INPUT_TOKENS=1048576`、`DEFAULT_MAX_OUTPUT_TOKENS=393216`、`max_input_tokens()` / `max_output_tokens()` / `max_tokens_range()` / `context_window_tokens_range()` / `runtime_context_window_range()`、`parse_token_limit()` / `coerce_token_limit()` / `TokenUnitError`；**删除**静态 `MAX_TOKENS_RANGE=(1,131072)` / `CONTEXT_WINDOW_TOKENS_RANGE`（留常量就是下次漂移的温床） |
| `shared/protocols/config_schema.py` | `provider.max_tokens` / `provider.context_window` → `type=["integer","string"]` + `pattern` + `examples`；`sync_token_bounds()` 每次校验前把 env 上限刷进 schema（字典原地改，Console/Runtime/test_executor 看同一份）；`normalize_token_units()` 归一成 int；`token_unit_errors()` 给中文单一文案；`iter_schema_errors()` 丢弃这两条路径的 pattern 英文错误（一处错误一种说法） |
| `console/services/config_service.py` | `create_template` / `update_template` / `create_version` / `update_version` / `publish_version`（内联后落库）**落库前归一为 int**（`body` 与 `body_sha256` 都按归一后的值算）；`validate_config_body` 两条路径都先 `sync_token_bounds()` + 归一 |
| `console/services/resource_service.py` | Provider Preset 的 `_token_limit()`：单位解析 + **每次请求现取** `max_tokens_range()` / `context_window_tokens_range()` |
| `console/api/schemas.py` | `PROVIDER_OPTIONS_JSON_SCHEMA` 两字段 → integer-or-unit-string（契约里写**默认**上限，避免把某台机器的 env 固化进静态文档） |
| `runtime/service.py` / `runtime/test_executor.py` | 读配置侧 `coerce_token_limit()`：历史数据/手工写入的字符串不会在 `int()` 处炸；Console 落库已归一，这是兜底 |
| `docs/contracts/openapi.json` | 重导（`max_tokens.maximum` 131072→393216、`type` integer-or-string、`pattern`/`examples`/`description`） |
| `.env.example`、`docs/deployment/07_config_secrets.md`、`docs/deployment/05_runtime.md` | 两个 env 变量 + 单位解析表 + **Console/Runtime 必须同值**的运维注意 |
| `tests/test_v121_token_units_env.py` | **新增** 57 用例（矩阵口径，见 §3） |
| `tests/test_v121_max_tokens_ceiling.py` | 上限从「131072 常量」改为「393216 + 函数同源」（13 例，含 131072 仍合法的向后兼容断言） |

### 单位解析表（实测，日志 `fix_823f0be_probe.log`）

| 输入 | 解析 | 说明 |
|---|---|---|
| `"1M"` / `"1m"` | 1048576 | M=1024×1024（二进制） |
| `"262k"` | 268288 | K=1024 |
| `"384K"` | 393216 | = 默认输出上限 |
| `"1.5M"` | 1572864 | 小数可，换算结果必须是整数 |
| `262144` / `"262144"` / `1048576.0` | 原值 | 纯整数路径完全向后兼容 |
| `"1G"` / `"abc"` / `"-1k"` / `""` / `true` | 拒绝 | `provider/max_tokens: … 请写整数或带 K/M 单位的字符串…` |

## 3. 证伪：基线 `f899870` 红 → 修复 `823f0be` 绿

同一脚本 `scripts/probe_baseline_vs_fix.py` 在两个 commit 上各跑一次（基线缺少的符号打印
`n/a`，不中断）：

| 观察点 | 基线 `f899870` | 修复 `823f0be` |
|---|---|---|
| `schema.max_tokens.maximum` | 131072 | **393216** |
| `schema.max_tokens.type` | `"integer"` | **`["integer","string"]`** |
| `providers.has_unit_parser` | False | **True** |
| `validate.max_tokens["262k"]` | ❌ `'262k' is not of type 'integer'` | ✅ |
| `validate.max_tokens["384K"]` | ❌ 同上 | ✅ |
| `validate.max_tokens[393216]` | ❌ `393216 is greater than the maximum of 131072` | ✅ |
| `validate.max_tokens["1M"]` | ❌ 类型错 | ❌ `1048576 is greater than the maximum of 393216`（上限承重） |
| `validate.context_window["1M"]` | ❌ 类型错 | ✅ |
| `env.has_sync_token_bounds` | False | **True** |
| `env(524288).validate["500K"]` | ❌ 类型错 | ✅ |
| `env(524288).validate["1M"]` | ❌ 类型错 | ❌ `… maximum of 524288`（**env 实时生效**） |
| `env(abc).max_input_tokens` | n/a | 1048576（WARNING + 回落默认） |

日志：`baseline_f899870_probe.log` / `fix_823f0be_probe.log`。
在基线树上跑新增测试文件 = 收集期 `ImportError: cannot import name 'normalize_token_units'`
（`baseline_f899870_tests_red.log`）；修复树 70 例全绿（`fix_823f0be_green.log` +
`fix_green_junit.xml`）。

## 4. 用例覆盖（`tests/test_v121_token_units_env.py`，矩阵 57 例）

| 组 | 断言 |
|---|---|
| 解析表 | `1M`/`1m`/`262k`/`384K`/`1.5M`/`"1024"`/`1048576.0`/带空格；`1G`/`abc`/`-1k`/空串/`1.5`/`true`/`None`/list → `TokenUnitError` |
| 默认上限 | 1048576 / 393216 + 三个 range 函数 |
| 配置 Schema | 单位字符串在单层模板与完整配置口径都合法；**非法单位只有 1 条中文错误**（不重复 schema 英文 pattern）；`384.5K=393728 > 393216` 仍被 maximum 拦；`0` / `"0k"` 卡 minimum；整数 1/1024/32768/131072/393216 兼容 |
| env | 每次调用现取（output=524288 / input=262144）；**同一进程 setenv 后 validate 与新上限同步**（500K 过、1M 拒）；input 上限同理；`abc`/`0`/`-1024`/`12.5` 回落默认 |
| 存储恒为 int | 模板 / 版本写入后回读（详情接口与列表接口）都是 int（`262k`→268288、`384K`→393216、`1M`/`512k`→1048576/524288） |
| HTTP 链路 | 模板→版本→validate→publish（262k/1M 通过）；`1G` 被 validate 拦成 `valid=false`（不是 500） |
| Provider Preset | `262k`/`1M` 往返读回 int；`1G`/`abc`/`-1k` → 400 `INVALID_PROVIDER_OPTION`；**env=524288 时 500K 接受、1M 400**；input 上限同理；整数 131072/32768 不变 |

## 5. 契约

```text
ad6389f01102c6aff2325af87625f476  docs/contracts/openapi.json                    (仓库副本)
ad6389f01102c6aff2325af87625f476  /opt/data/projects/flash-agent/docs/contracts/openapi.json  (项目级副本)
```

- 改动 46+ / 8-（仅 `ProviderPresetCreate.options` / `ProviderPresetPatch.options` 两个
  `json_schema_extra` 节点的 `context_window_tokens` / `max_tokens`）。
- `tests/test_openapi_contract_sync.py` 两个参数在本轮矩阵里都 PASSED（见 §6）。
- **第三副本（FE）未动**：`frontend/flash-agent-frontend/tests/contract-snapshot/openapi.json`
  仍是合并前 md5 `c1dc74338eebcab3f72680696a012cc5` —— 按卡片约定「FE 后续镜像」，
  由前端镜像卡同步；本卡只保证两个后端副本逐字节一致。

## 6. 回归与矩阵

| 项 | 结果 | 证据 |
|---|---|---|
| 定向回归（config schema / validate / provider / resources / 契约审计 11 文件） | **230 passed, 1 skipped**（121.22s） | `targeted_regression.log` |
| 新增 + 更新用例 | **70 passed**（18.59s） | `fix_823f0be_green.log` / `fix_green_junit.xml` |
| 全量 PG 矩阵 | **2433 collected / 2425 passed / 8 skipped / 0 failed**（1252.29s） | `postgres_matrix.log` / `postgres_matrix.xml` / `junit_crosscheck.log` |
| 8 skipped 明细 | 全部是环境缺 `pg_dump`/`pg_restore` 与 64 位平台符号位不可复现（与上一卡同集合） | `matrix_skips.log` |
| 契约同步 | 两个副本参数都 PASSED（worktree 布局下项目级副本指向 `/opt/data/projects/flash-agent/docs/contracts`） | `postgres_matrix.xml` |

> 首次定向跑出现 2 条红：`test_parse_token_limit_rejects_illegal_values["1M "]`（实现 strip
> 空格后接受，用例口径过严）与 `test_version_body_stored_as_int`（分页响应无 `data` 包裹）。
> 两条都是**用例写错**，已修正；原始失败日志保留在 `targeted_first_pass_2failed.log`。

## 7. 变异（承重证明）

| 变异 | 改法 | 结果 | 日志 |
|---|---|---|---|
| M1 | `max_output_tokens()` 直接返回默认值（忽略 env） | **3 failed**（env 读取三者全红） | `mutation_m1_env_ignored.log` |
| M3 | `normalize_token_units()` 不归一（直接返回原 body） | **3 failed**（超上限字符串被放行 + 模板/版本未落 int） | `mutation_m3_no_normalize.log` |

## 8. 凭据

`scripts/scan_credentials.py docs/evidence/v121_token_units_env` →
`scanned files=19 bytes=366983 pattern_hits=19 real_value_hits=0`（`credential_scan.log`；
pattern 命中全是 `token`/`secret` 之类字段名与测试文件名，无真实值）。

## 9. 已知边界 / 交接

1. **FE 契约副本**：`frontend/flash-agent-frontend/tests/contract-snapshot/openapi.json`
   需由前端镜像卡同步到 `ad6389f0…`（本卡未跨仓改动）。
2. **compose env 传递**：`deploy/docker-compose.yml` 未改（默认值与代码默认一致，行为不变）。
   运维若调大上限，必须同时给 `console` 与 `runtime` 两个服务注入同值 —— 否则 Runtime 复核
   同一份契约 Schema 时会拒掉 Console 放行的配置（`docs/deployment/05_runtime.md §2.3`
   已写明，且这是本卡特意加入的**跨容器一致性**提醒）。
3. **下限未动**：`context_window` 生效配置下限仍是 1024（Console 选项仍是 2048），
   `max_tokens` 下限仍是 1 —— 本卡只动上限与单位输入，避免顺手放宽/收紧别人的合法配置。
4. **`MAX_TOKENS_RANGE` 已删除**：仓库内引用点全部改为函数（`max_tokens_range()` 等）。
   若别的在途分支 import 了旧常量，合并时会 ImportError —— 这是有意为之（留常量必再漂移）。
