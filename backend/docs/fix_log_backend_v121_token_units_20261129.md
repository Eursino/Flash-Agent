# 工程日志：v1.2.1 TOKEN-UNITS-ENV —— token 上限 env 可配置 + provider 输入/输出支持 K/M 单位

- **卡片**：`t_f9c88ee8`（人类批准增强，在 FIX-MAXTOKENS 之上）
- **分支**：`v1.2.1/token-units-env`（独立 worktree `backend/flash-agent-backend/.worktrees/t_f9c88ee8`）
- **基线**：`f899870`（= `v1.2.1/fix-max-tokens` HEAD，已含 `MAX_TOKENS_RANGE` 单一来源 131072）
- **提交**：`823f0be` 代码 + 用例 + 契约 + 文档；本文件 + 证据包见后续证据提交
- **结论**：**57 新用例 / 定向 70 例全绿**（基线探针全红）、**全量 PG 矩阵 2433 collected →
  2425 passed / 8 skipped / 0 failed（1252.29s）**、**env 上限改完下一请求即生效**（探针 + 用例
  双证）、变异 **2/2 承重**、契约 `ad6389f0…`（两副本逐字节一致）、凭据 `real_value_hits=0`
- **未 push / main 未动**；审查后由 lead 合入，前端镜像卡随后

---

## 1. 人类要的三件事与落地方式

| 需求 | 落地 | 为什么这么做 |
|---|---|---|
| ① 上限改 `.env` 可配置 | `shared/protocols/providers.py` 新增 `max_input_tokens()` / `max_output_tokens()`，读 `FA_CONFIG_MAX_INPUT_TOKENS` / `FA_CONFIG_MAX_OUTPUT_TOKENS` | 上限必须在**每次调用时**现取 env，不能 import 期固化——否则「改 .env 立即生效」做不到（同进程 setenv 也看不到） |
| ② 默认输入 1M / 输出 384K | `DEFAULT_MAX_INPUT_TOKENS=1048576`、`DEFAULT_MAX_OUTPUT_TOKENS=393216` | 与人类口径一致（384×1024、1024×1024） |
| ③ 允许 M/K 单位输入 | `parse_token_limit()`（K=1024、M=1048576，不分大小写，支持 `1.5M`）；接线 Console（Provider Preset API + 配置 validate）+ Runtime 读取侧 | 人类手填 `262k` / `1M` 时不再「类型非法」，也不会因为少一个 0 把上限写成 2621440 |

配套的**单一来源收敛**：删掉静态 `MAX_TOKENS_RANGE=(1,131072)` 与
`CONTEXT_WINDOW_TOKENS_RANGE`，全部引用点换成函数（`max_tokens_range()` /
`context_window_tokens_range()` / `runtime_context_window_range()`）。留一个「看起来是常量、
其实是 import 期快照」的名字，就是下一次漂移的种子（FIX-MAXTOKENS 卡的根本教训）。

## 2. 关键设计决策（都有取舍，写下来给审查）

1. **「存储恒为 int」落在写库边界，不落在校验器里**
   `normalize_token_units()` 返回**新 body**（不原地改），由 `config_service` 在
   `create_template` / `update_template` / `create_version` / `update_version` /
   `publish_version`（内联后）落库前调用；`body_sha256` 也按归一后的 body 算。
   ⇒ 库里/下发/回滚里永远只有 int，Runtime 的 `int()` 不会再炸；非法单位仍可存进**草稿**
   （草稿本来就允许非法），由 validate/publish 拦下。

2. **schema 用 `type=["integer","string"]` + `pattern`，但错误文案只留中文一条**
   JSON Schema 的 pattern 错误是英文正则串（`'1G' does not match '^[0-9]+…'`），运维看不懂；
   而「K=1024 / M=1048576 / 不支持 1G」这些语义 schema 也表达不了。做法：schema 保留
   `pattern`/`examples`（契约要给前端生成类型与文档），但 `iter_schema_errors()` **丢弃这两条
   路径的 pattern 错误**，由 `token_unit_errors()` 给中文文案 —— 一处错误一种说法
   （用例 `test_validate_config_body_rejects_illegal_units_with_single_message` 断言 `len==1`）。

3. **env 上限刷进 schema 用「字典原地改」**
   `sync_token_bounds()` 改 `RUNTIME_CONFIG_SCHEMA` 里那两个 `maximum`。Console validate、
   Runtime 启动期/热应用、`test_executor` 拿的都是同一个字典对象 ⇒ 一处刷新全端生效，且
   不需要重建 schema/重新导入模块。调用点：`schema_errors()`、`config_errors()`、
   `validate_config_body()`（partial 路径）。

4. **契约里写「默认上限」而不是「当前 env 上限」**
   `console/api/schemas.py` 的 `PROVIDER_OPTIONS_JSON_SCHEMA` 用
   `DEFAULT_MAX_INPUT_TOKENS` / `DEFAULT_MAX_OUTPUT_TOKENS`。若写 `max_output_tokens()`，
   导出机上一旦设了 env，契约 md5 会随机器漂移 —— 静态文档只能写默认值 + 「可由 env 调整」
   的说明。**运行时判定**仍然是 env 现取（`resource_service._token_limit()` 每次请求现算）。

5. **env 写错 → WARNING + 回落默认（不是启动失败）**
   这两个值是**上限**，回落默认是收紧方向；`abc` / `0` / `-1024` / `12.5` 都按默认值处理。
   用例 `test_invalid_env_value_falls_back_to_default` 覆盖四种坏值。

6. **跨容器一致性**：Runtime 用同一份 schema 复核下发配置，所以 Console 调大上限而 Runtime
   不调，会让 Console 放行的配置在 Runtime 侧被拒（fail-closed）。已写进
   `docs/deployment/05_runtime.md §2.3`；`deploy/docker-compose.yml` 没动（默认值与代码
   默认一致，行为不变；要调大时由部署方两处同值注入，文档给了明确指引）。

## 3. 碰到的问题（下次少踩）

1. **Pyright 把「重新赋值 body」当成原类型**：`body, _ = normalize_token_units(body)`
   之后 `body` 仍是 `dict|None`，`canonical_json(body)` 报 `dict | None` 不能传给
   `dict[str, Any]`。改成 `normalized_body, _ = ...` 即可，读起来也更清楚（「这是归一后的」）。
2. **分页响应的形状**：`GET /config-versions` 返回的是 `{items, total, page, page_size,
   request_id}`（`console/api/responses.page()`），**没有** `data` 包裹 —— 首次写成
   `json()["data"]["items"]` 拿到 `KeyError: 'data'`。
3. **用例口径别比实现更严**：我把 `"1M "`（尾随空格）列入「非法」，但实现是 `strip()` 后
   解析（表单输入宽容），于是自砸一红。修正用例而不是收紧实现。
4. **矩阵在跑时不要改源码**：本轮变异实验全部安排在矩阵结束之后（改→跑→`git checkout --`），
   否则「矩阵绿」不能代表 HEAD（上一卡已记录此纪律，这次严格执行）。
5. **测试首个失败的归因顺序**：先看是不是用例写错（本次 2 红全是用例），再看产品；只看
   `pytest -q` 尾行容易被「失败数」误导，`--tb=line` + 单独复跑最快。

## 4. 与上一张卡（FIX-MAXTOKENS）的边界

- 上一卡把「三处字面量」收敛为 `MAX_TOKENS_RANGE=(1,131072)` 常量；本卡把**常量换成函数**
  并让上限由 env 决定（默认升到 384K），`131072` 从「上限」降级为「一个仍然合法的旧值」
  （`test_accepts_inclusive_range_around_ceiling` 覆盖）。
- `tests/test_v121_max_tokens_ceiling.py` 随之内更新（13 例：上限 393216 承重 + 131072
  向后兼容 + 三处同源改判为函数同源）。
- **删除 `MAX_TOKENS_RANGE`** 会让仍 import 它的在途分支合并时 ImportError —— 有意为之：
  留常量必然再次出现「import 期快照 vs env 现取」两套真相。

## 5. 证据索引（`docs/evidence/v121_token_units_env/`）

| 文件 | 内容 |
|---|---|
| `README.md` | 证据包总览（基线/修复对照表、覆盖矩阵、契约 md5、边界） |
| `baseline_f899870_probe.log` / `fix_823f0be_probe.log` | 同一探针两 commit 的 `key=value` 对照 |
| `baseline_f899870_tests_red.log` | 基线树跑新用例 → 收集期 ImportError |
| `fix_823f0be_green.log` + `fix_green_junit.xml` | 70 例全绿 |
| `targeted_regression.log` | 11 个相关文件 230 passed / 1 skipped |
| `targeted_first_pass_2failed.log` | 首次定向 2 红（用例写错）原始日志，保留可追溯 |
| `mutation_m1_env_ignored.log` / `mutation_m3_no_normalize.log` | 变异 3+3 红（承重） |
| `postgres_matrix.log` / `.xml` / `junit_crosscheck.log` / `matrix_skips.log` | 全量矩阵 0 failed + 8 skip 明细 |
| `credential_scan.log` | `real_value_hits=0` |
| `scripts/probe_baseline_vs_fix.py` | 可重跑的双 commit 探针 |
| `scripts/{parse_junit,list_skips,scan_credentials}.py` | 复用上一卡的对账/扫描脚本 |

## 6. 复跑命令

```bash
# 全量 PG 矩阵（worktree 必须显式给 FA_SECRET_DIR 与 JUNIT_DIR）
cd backend/flash-agent-backend/.worktrees/t_f9c88ee8
PYTHON=/opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python \
FA_SECRET_DIR=/opt/data/projects/flash-agent/secret \
JUNIT_DIR=$PWD/docs/evidence/v121_token_units_env \
  scripts/test_matrix.sh postgres

# 定向
cd .worktrees/t_f9c88ee8 && PYTHONPATH=$PWD <venv python> -m pytest -o addopts="" \
  tests/test_v121_token_units_env.py tests/test_v121_max_tokens_ceiling.py

# 双 commit 探针（在各自 checkout 根目录）
cd <checkout> && PYTHONPATH=$PWD <venv python> \
  <repo>/.worktrees/t_f9c88ee8/docs/evidence/v121_token_units_env/scripts/probe_baseline_vs_fix.py

# 契约重导（改路由/schema 后）
PYTHONPATH=$PWD <venv python> scripts/export_openapi.py \
  --output ../../../../docs/contracts/openapi.json --repo-output docs/contracts/openapi.json
```

## 7. 交接 / 后续

1. **前端镜像卡**：FE 契约快照
   `frontend/flash-agent-frontend/tests/contract-snapshot/openapi.json` 需同步到
   `ad6389f01102c6aff2325af87625f476`（本卡未跨仓改动）。
2. **部署**：调大上限时 Console 与 Runtime **必须同值**（`05_runtime.md §2.3`）。
3. **可能想要的下一步**（未在本卡范围）：把两个 env 也接进 `deploy/docker-compose.yml` 的
   共享 env 段，省掉「两处同值」的人工纪律；这属于部署模板改动，与并行卡（labels/compose）
   冲突面较大，留给部署类卡片做。
