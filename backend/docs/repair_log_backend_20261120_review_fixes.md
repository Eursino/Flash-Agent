# 后端修复日志 —— 复审遗留快修（MAJOR-01 + MINOR-01..07）

- 日期：2026-11-20
- 依据：`docs/code_review_report_testfix_backend_r1.md`（§4 MAJOR-01 + MINOR 明细）
- 工作目录：`backend/flash-agent-backend`
- 基线：`5e34ca9`（复审报告提交；本轮代码基线 `eb43c73` 对照仅用于 MAJOR-01 前后对照）
- 分支：`main`（本地 commit，**未 push**）
- 范围：仅报告所列 1 MAJOR + 7 MINOR；未改前端、未改 upstream 契约、未做需求范围外改动

---

## 1. 结论速览

| 项 | 状态 | 关键证据 |
|---|---|---|
| MAJOR-01 PATCH 往返 | ✅ 修复 | 真实 uvicorn+TCP：`PATCH {"name"}` 200、`PATCH {"base_url"}` 200、`GET→PATCH` 往返 200、单字段 PATCH 后未提交字段保持（262144/120000）；基线 `eb43c73` 同路径 400 `未知选项: ['capabilities']` |
| MINOR-01 scope-blind require_any | ✅ 修复 | group-scope `config_editor` → `403 需要以下任一权限的全局范围: providers:write, configs:write`；全局 `config_editor` 仍 200（既有用例） |
| MINOR-02 SSRF 元数据地址 | ✅ 修复 | `169.254.169.254` / `[fe80::1]` / `[::ffff:169.254.169.254]` / `metadata.google.internal` → `400 INVALID_URL`，耗时 55~74 ms（未发起连接） |
| MINOR-03 响应体上限事后检查 | ✅ 修复 | `client.stream` + 分块计数；2 MiB 分块流实测在 ~17/32 块内中断并 502 |
| MINOR-04 3xx 未分类 | ✅ 修复 | 302 → `502 PROVIDER_DISCOVERY_UPSTREAM_ERROR`「上游返回重定向（HTTP 302）…请直接填写最终 Base URL」；重定向目标零请求 |
| MINOR-05 base_url 带 query/fragment | ✅ 修复 | 写入与出站均 `400 INVALID_URL` |
| MINOR-06 删除被引用密钥静默解绑 | ✅ 修复 | 删除被 Provider 引用的密钥 → `409 SECRET_IN_USE` + `details.references`；解除引用后 204 |
| MINOR-07 别名冲突文案 | ✅ 修复 | 文案保留两个原始键名与取值（`'context_window'` / `'context_window_tokens'`） |

回归：**全量 pytest 359 passed / 0 failed（293.36 s，EXIT=0）**；**E2E 44 `[PASS]` / 0 `[FAIL]` / `RESULT: PASS`（EXIT=0）**。

---

## 2. MAJOR-01：PATCH `/provider-presets/{id}` 报「未知选项: ['capabilities']」

### 2.1 根因（两层，互为因果）

1. `validate_provider_options()` 在**落库**的 options 里写了派生键
   `cleaned["capabilities"] = capabilities_matrix(vendor)`；
2. `update_provider_preset()` 把库内 options（含 `capabilities`）整包再送进
   `validate_provider_options()` 做未知键校验，而白名单 `PROVIDER_OPTION_FIELDS`
   不含 `capabilities` → 400。

于是「API 自己产出的载荷 API 自己不吃」：只改名、只改 base_url、以及任何
`GET` 回读后再保存（远端脚本/第三方集成）全部失败。前端 `ProviderView.buildInput()`
每次都提交全量规范键（不含 capabilities），所以 UI 没暴露这个缺陷。

### 2.2 修复（`console/services/resource_service.py`）

| 位置 | 改动 |
|---|---|
| `_PROVIDER_DERIVED_KEYS` | 新增只读派生键集合（`capabilities`），校验前剔除 |
| `validate_provider_options` | 剔除派生键后再做未知键校验；**不再写** `cleaned["capabilities"]`（派生键不落库） |
| `update_provider_preset` | 部分更新语义：未提交 `options` → 直接复用库内已校验选项，**不重跑**白名单；提交 `options` → 与库内选项**浅合并**后再校验（未提交字段不再被打回默认值）；`options` 非对象 → 400 |
| `_stored_provider_options` | 库内选项的规范化视图（别名归一 + 剔除派生键），PATCH/读路径共用 |
| `provider_payload` | `capabilities` 按 vendor 现算；`GET` 的 `options.capabilities` 保留（契约不变），写入侧忽略 → 往返成立 |

未放松的防线：显式提交未知键（如 `shell_command`）仍然 400 `INVALID_PROVIDER_OPTION`；
`extra_params` 白名单（API key/命令类键）仍然拒绝 —— 见 `test_major01_patch_still_rejects_unknown_key`。

### 2.3 真实链路前后对照（`scripts/probes/probe_review_r5_fixes.py`，真实 uvicorn + 真实 TCP + Alembic 后的真实 SQLite）

| 用例 | 基线 `eb43c73` | 修复后 |
|---|---|---|
| `POST /provider-presets`（前端规范负载） | 400（BUG-001，历史） | 201 |
| `PATCH {"name":"r5-probe-renamed"}` | **400 `未知选项: ['capabilities']`** | **200**，name 更新，`context_window_tokens=262144` 未变 |
| `PATCH {"base_url":"http://other-llm:8080/v1"}` | **400 同上** | **200**，base_url 更新，选项未变 |
| `GET → PATCH options`（原样回读，含 capabilities） | **400 同上** | **200** |
| `PATCH {"options":{"max_tokens":512}}` + `GET` | 200（基线选项里没有 context_window 可对照） | **200**，`max_tokens=512`、`context_window_tokens=262144`、`timeout_ms=120000`（未被重置） |

证据文件：`docs/evidence/review_r5_fixes.json`（修复后）、
`docs/evidence/review_r5_fixes_baseline.json`（基线 `eb43c73` worktree，用后已移除 worktree）。

DB 层核对（单测 `test_major01_get_then_patch_roundtrip`）：`fa_provider_presets.options_json`
不含 `capabilities`，规范字段保留；`GET` 仍返回 `options.capabilities` 与顶层
`capabilities`，两者一致。

---

## 3. MINOR-01：`require_any` scope-blind

- 位置：`console/security/rbac.py`、`console/api/routes/resources.py:297`
- 修复：新增 `Principal.require_any_global(*permissions)`（逐 grant 判
  `scope_type == global`），`discover-models` 改用它
  —— `providers:write` 或 `configs:write` 任一命中且必须是全局范围。
- 实测：group-scope `config_editor` → 403（`需要以下任一权限的全局范围`）；
  全局 `config_editor` 仍 200（`test_discover_models_permission_config_editor` 未改仍通过）；
  `tester`/`viewer` 仍 403。
- 口径说明：按报告建议选择「改全局判定」而不是「写进需求 §3.1 允许分组编辑者」——
  ProviderPreset 是全局资源，同模块其余写端点一律 `require_global`，保持治理一致。

## 4. MINOR-02 / MINOR-05：出站 URL 策略

- 新增 `console/services/url_policy.py::validate_outbound_url`，
  写入路径（`resource_service._validate_url`）与出站路径
  （`provider_discovery.discover_models`）共用同一条策略：
  - `http(s)` only、必须有 host、拒绝 userinfo（既有）；
  - **拒止** `169.254.0.0/16`（含 `169.254.169.254` 云元数据）、`fe80::/10`、
    IPv4-mapped IPv6（`::ffff:169.254.169.254`）、常见元数据域名
    （`metadata.google.internal` / `metadata.goog` / `metadata.azure.com` 等）；
  - **放行**内网本地模型地址：`127.0.0.1`、`10.x`、`172.16-31.x`、`192.168.x`、
    内网域名（不做 DNS 解析：解析结果随环境漂移且会把校验变成网络调用，
    字面链路本地 IP 已堵住元数据入口）；
  - 拒绝 query / fragment（拼 `/models` 会成畸形 URL）。
- 实测（真实 TCP，`docs/evidence/review_r5_fixes.json`）：
  `169.254.169.254` → 400（57.47 ms）、`[fe80::1]` → 400（55.62 ms）、
  `?x=1` → 400（74.48 ms）——耗时说明**未发起**任何出站连接。
  基线行为（复审报告 §4 MINOR-02）：真实发起连接后 502 ConnectTimeout。

## 5. MINOR-03：响应体上限改为流式判定

- 位置：`console/services/provider_discovery.py`
- 修复：`client.stream("GET", …)` + `_read_limited_body()` 分块累加，
  超过 `MAX_RESPONSE_BYTES`（1 MB）立即抛出 `PROVIDER_DISCOVERY_INCOMPATIBLE`
  并停止读取；状态码改为**读正文前**判定，错误响应体不再下载。
- 验证：`test_minor03_oversized_body_stops_streaming` 用可计数分块流（32×64 KiB = 2 MiB），
  断言 `yielded < 32`（实测在第 17 块中断）。
- 说明：文档「响应体 1 MB 上限」的表述现在与实现一致；未引入 `FA_*` 可配置项（报告为可选项）。

## 6. MINOR-04：3xx 显式分类

- 修复：`_raise_for_upstream_status()` 增加 `300 <= status < 400` 分支 →
  `502 PROVIDER_DISCOVERY_UPSTREAM_ERROR`，文案「上游返回重定向（HTTP 302），
  Console 不跟随重定向，请直接填写最终 Base URL」。
- 验证：`test_minor04_redirect_is_classified`（错误码/文案）+
  `test_minor04_redirect_not_followed`（只发出 1 次请求，重定向目标零流量）。
- 行为不变的安全属性：`follow_redirects=False` 保持，仍然不跟随。

## 7. MINOR-06：被引用的密钥不再静默解绑

- 位置：`console/services/secret_service.py::delete_secret`
- 修复：`secret_referrers()` 检查 `fa_provider_presets` / `fa_mcp_servers` /
  `fa_channels` 的 `secret_ref_id`；命中 → `409 SECRET_IN_USE`，
  `details.references` 给出 `{resource_type, resource_id, name}` 清单，
  并保留既有 `SecretBinding` 检查（先报 bindings，再报 references）。
- 实测：Provider 引用中 → 409 + references（provider/r5-probe-renamed）；
  `PATCH secret_ref_id=null` 解除引用后 → 204。

## 8. MINOR-07：别名冲突文案

- 位置：`shared/protocols/providers.py::canonicalize_provider_options`
- 修复：记录每个规范键的**原始键名**，文案改为
  `'context_window' 与 'context_window_tokens' 归一后同为 context_window_tokens，取值冲突（65536 != 32768）`。
- 拒绝行为不变（仍然 400 `INVALID_PROVIDER_OPTION`），只是可定位。

---

## 9. 回归与证据

| 项 | 命令 | 结果 |
|---|---|---|
| 全量单测 | `.venv/bin/python -m pytest -o addopts="" -q` | **359 passed, 1 warning in 293.36 s**，EXIT=0（基线 335 + 新增 24）；提交后在 HEAD 复跑 **359 passed in 255.10 s**，EXIT=0 |
| E2E 故事 | `.venv/bin/python -m tests.e2e.run_story` | **44 `[PASS]` / 0 `[FAIL]` / `RESULT: PASS`**，EXIT=0（提交后 HEAD 复跑同结果） |
| 本轮新增用例 | `.venv/bin/python -m pytest -q tests/test_review_r5_fixes.py` | **24 passed** |
| 真实链路探针 | `.venv/bin/python scripts/probes/probe_review_r5_fixes.py --out docs/evidence/review_r5_fixes.json` | 见 §2.3 / §4 |

本轮新增用例清单（`tests/test_review_r5_fixes.py`）：

- MAJOR-01：`patch_name_only` / `patch_base_url_only` / `get_then_patch_roundtrip`
  （创建→PATCH 全量 options→单字段 PATCH→GET 一致）/ `patch_single_option_keeps_other_fields`
  / `patch_still_rejects_unknown_key`
- MINOR-01：`group_scope_editor_cannot_discover`
- MINOR-02：`metadata_and_link_local_rejected`（5 组地址）、`local_model_addresses_still_allowed`（4 组）
- MINOR-03：`oversized_body_stops_streaming`
- MINOR-04：`redirect_is_classified`、`redirect_not_followed`
- MINOR-05：`query_and_fragment_rejected`（3 组）
- MINOR-06：`secret_referenced_by_provider_cannot_be_deleted`（含解除引用后 204）
- MINOR-07：`alias_conflict_message_names_both_keys`

## 10. 纪律声明

- 未修改前端仓库、未修改 upstream/Runtime 契约、未刷新 `docs/contracts/openapi.json`
  （本轮无 schema 变更：只有校验语义与错误分类，`ProviderPresetOut` 形状不变；
  全量契约用例 `test_m08_m11_contract` / `test_envelope` 仍通过）。
- E2E 会重写 `tests/e2e/artifacts/e2e_story_evidence.{json,md}`：已 `git checkout --` 还原为仓库版本。
- 基线对照用 `git worktree`（`/tmp/fa_base_r5`）已 `git worktree remove`。
- 未启动任何 compose 容器，`docker ps` 仅平台自带 `hermes01~03`。
- 全部大输出重定向到文件后再读摘要；未 push。

## 11. 本轮 commit

| commit | 内容 |
|---|---|
| `6ef3d5a` | fix(MAJOR-01)：PATCH 部分更新语义 + capabilities 只读派生 |
| `6407977` | fix(MINOR-01/02/05)：discover 全局 scope + 出站 URL 策略（元数据/query） |
| `4e825ce` | fix(MINOR-03/04/06/07)：流式限额、3xx 分类、密钥引用检查、别名冲突文案 |
| 本文所在 commit | test(evidence)：24 条回归用例 + 真实链路探针 + 证据 JSON + 本日志 |
