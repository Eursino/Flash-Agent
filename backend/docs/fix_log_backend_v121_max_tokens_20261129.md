# 工程日志：v1.2.1 FIX-MAXTOKENS —— `provider.max_tokens` 上限对齐 131072（收敛为单一来源）

- **卡片**：`t_c2b54645`（人类实测反馈：配置模板时 schema 校验报错）
- **分支**：`v1.2.1/fix-max-tokens`（独立 worktree `backend/flash-agent-backend/.worktrees/t_c2b54645`）
- **基线**：`55f60a2`（= `origin/main`，含 v1.2.0 全部内容；`v1.2.0` tag 在其上一条）
- **提交**：`bd765e8` 代码 + 用例 + 部署文档；本文件 + 证据包见后续证据提交
- **结论**：**13/13 新用例绿（基线 5 红）**、**定向回归 220 passed / 0 failed**、
  **全量 PG 矩阵 2376 collected → 2368 passed / 8 skipped / 0 failed**、变异 **2/2 承重**、
  契约 **0 行**（两副本逐字节一致）、凭据 `real_value_hits=0`

---

## 1. 现象与根因

人类在 Console 配置模板时拿到：

```
provider/max_tokens: 131072 is greater than the maximum of 32768
```

这条文案的形状（`<path>: <jsonschema message>`）只由
`console/services/config_service.py::validate_config_body`（`_partial_schema` + `Draft202012Validator`）
产出，也就是**发布前 validate**。同一条 schema 还被 `config_errors()` 用于「Runtime 启动期 / 热应用」
的同源判定。

而 Console 的 Provider 选项（UI/API 侧）允许 131072：

| 位置 | 改前 | 角色 |
|---|---|---|
| `console/api/schemas.py:865`（`PROVIDER_OPTIONS_JSON_SCHEMA`） | `1..131072` | UI/契约（OpenAPI 里出现的范围） |
| `console/services/resource_service.py:430`（`_range(...)`） | `1..131072` | 服务端权威校验（`POST/PATCH /provider-presets`） |
| `shared/protocols/config_schema.py:233`（`RUNTIME_CONFIG_SCHEMA.provider.max_tokens`） | **`1..32768`** | 模板/版本发布前 validate + Runtime 启动期 |

⇒ **API/UI 放行、发布前拦截**，人类配置永远发不出去。这是「同一语义三处字面量」的典型漂移，
根因不是某个值写错，而是**没有单一来源**。

## 2. 修复：先收敛来源，再对齐值

**新增单一来源**（`shared/protocols/providers.py`，与既有的 `CONTEXT_WINDOW_TOKENS_RANGE` /
`TIMEOUT_MS_RANGE` 并列；该模块本身就是「Provider/模型适配单一来源」）：

```python
#: 输出 token 上限 1~131072（t_c2b54645）——单一来源
MAX_TOKENS_RANGE: tuple[int, int] = (1, 131072)
MAX_TOKENS_DEFAULT = 1024
```

三处改为引用同一常量（值 131072 与人类期望一致，即与 Console 侧原有口径一致）：

| 文件 | 变更 |
|---|---|
| `shared/protocols/config_schema.py` | `"maximum": 32768` → `MAX_TOKENS_RANGE[1]`（`minimum` 同样改常量） |
| `console/api/schemas.py` | `PROVIDER_OPTIONS_JSON_SCHEMA.max_tokens` 的 min/max 改常量（**值不变**） |
| `console/services/resource_service.py` | `_range("max_tokens", int, 1, 131072, 1024)` → `_range(OPTION_MAX_TOKENS, int, *MAX_TOKENS_RANGE, MAX_TOKENS_DEFAULT)` |
| `docs/deployment/07_config_secrets.md` | 示例注释 `// 1..32768` → `// 1..131072`（同文 §5 表格早已是 1~131072，属文档自身不一致） |

为什么**不是**只把 `32768` 改成 `131072`：那只是再写一次字面量，下次任何一处改动照样漂移；
本次事故的类（`max_tokens`）在三处出现，收敛后 `tests/test_v121_max_tokens_ceiling.py::
test_max_tokens_ceiling_single_source` 会在任一处被单独改写时立刻红。

## 3. 边界为什么仍承重（证伪设计）

对齐上限**不等于**取消上限，所以用例同时锁住三件事：

1. `131072` 必须通过（基线红，人类的诉求）；
2. `131073` 必须仍被拒（`maximum` 承重；HTTP 侧是 `valid=False` + 可读错误，不是 500）；
3. `1` / `1024` / `32768` 仍接受（对齐不打红存量合法配置），`0` 仍被 `minimum` 拒。

变异验证（`docs/evidence/v121_fix_max_tokens/mutation_*.log`）：

- **M1 删掉 `"maximum"`** → 3 条边界/同源用例红 ⇒ 边界断言是真承重的；
- **M2 `MAX_TOKENS_RANGE` 上限改 200000** → 4 条红（含 Console 侧 preset 拒绝用例）⇒
  单一来源确实同时驱动契约侧与 Console 服务端校验。

## 4. 其它 provider 选项核查（卡面第 1 条「一并统一」）

`docs/evidence/v121_fix_max_tokens/scripts/audit_provider_option_ranges.py` 逐键比对
`RUNTIME_CONFIG_SCHEMA.provider` 与 `PROVIDER_OPTIONS_JSON_SCHEMA`：

```
shared keys (7): enable_thinking, extra_params, max_tokens, reasoning_effort, stream, temperature, vendor
mismatched shared keys = 0
only in runtime schema: api_key_ref, base_url, context_window, model, vision
only in console options: context_window_tokens, timeout_ms
```

- 共享键**逐键一致**（`temperature` 0..2 两侧相同，其余为无范围的类型/枚举）——`max_tokens` 是唯一不一致项，已修。
- 剩下唯一的**语义同构但命名不同**：runtime 的 `context_window`（1024..1048576）vs Console 的
  `context_window_tokens`（2048..1048576；`context_window` 是它的兼容别名）。
  方向是 **Console 更严格**：不会出现「API 放行、发布前/运行期拦」的同类故障；放宽到 1024
  属于产品口径决策（会影响存量 preset 校验），**本卡不动**，提交审查决策。

## 5. 门禁与证据

| 项 | 结果 | 证据 |
|---|---|---|
| 基线红 | 5 failed / 8 passed（失败首条=人类原文 `...greater than the maximum of 32768`） | `baseline_55f60a2_red.log` |
| 修复绿 | 13 passed | `fix_bd765e8_green.log` / `fix_green_junit.xml` |
| 定向回归（10 文件） | 220 passed / 0 failed（101.12s） | 本文件 §6 命令 |
| 全量 PG 矩阵 | 2376 collected / **2368 passed / 8 skipped / 0 failed**（1231.23s） | `postgres_matrix.log` / `.xml` |
| JUnit 交叉核对 | tests=2376 failures=0 errors=0 skipped=8；本卡 13 个 testcase 在矩阵内 | `junit_crosscheck.log` |
| 8 条 skip | 全是环境类既有 skip（缺 pg_dump/pg_restore ×7、64 位平台 c_long ×1） | `matrix_skips.log` |
| 契约 | `export_openapi.py`（111 paths）与仓库副本/项目级副本**逐字节一致** | 见下 |
| 凭据 | `real_value_hits=0`（39 文件 / 654,169 B） | `credential_scan.log` |
| 变异 | M1 3F/2P、M2 4F/1P | `mutation_m1_no_maximum.log` / `mutation_m2_ceiling_200000.log` |

契约判定：`shared/protocols/config_schema.py` **不参与** OpenAPI（它是发布前/Runtime 侧校验的
内部契约）；`console/api/schemas.py` 的改动只是把字面量换成常量，导出结果值不变。实测
`diff` 两份 `openapi.json` 均为空 ⇒ **0 行**，无需重导（重导也只是原地覆盖相同字节）。

```bash
diff docs/contracts/openapi.json <重导仓库副本>      # 空
diff /opt/data/projects/flash-agent/docs/contracts/openapi.json <重导项目副本>   # 空
```

## 6. 复跑命令

```bash
cd /opt/data/projects/flash-agent/backend/flash-agent-backend/.worktrees/t_c2b54645
set -a; . /opt/data/projects/flash-agent/secret/pg.env; set +a
export FA_TEST_PG_URL="postgresql+psycopg://${PG_OWNER_USER}:${PG_OWNER_PASSWORD}@${PG_HOST}:${PG_PORT}/${PG_DATABASE}?sslmode=disable"
export FA_TEST_DB_DIALECT=postgres
PYTHONPATH=$PWD ../../.venv/bin/python -m pytest -o addopts="" -m "not sqlite_only" \
  tests/test_v121_max_tokens_ceiling.py -q
PYTHON=../../.venv/bin/python FA_SECRET_DIR=/opt/data/projects/flash-agent/secret \
  JUNIT_DIR=$PWD/docs/evidence/v121_fix_max_tokens scripts/test_matrix.sh postgres
```

## 7. 纪律与边界

- 检查点 commit（`bd765e8` 代码/用例/文档；随后一条证据提交），只 `git add` 本卡路径，
  **未 push、未动 main**；临时 worktree（基线红复现用的 `cache/scratch/.../base`）用后即删。
- 不动：Runtime 组装请求的 `max_tokens` 透传、上下文预算算法、`context_window` 命名/下限差异。
- 合并进 main 后如另有卡改了 `console/api/schemas.py` 的 provider 选项，请顺带确认
  `MAX_TOKENS_RANGE` 仍是唯一来源（本卡的单源用例会兜底）。
