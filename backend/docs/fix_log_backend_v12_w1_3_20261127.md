# v1.2 W1-3 工程日志：F2 配置 Schema + capability 门控 + effective

- **卡片**：`t_5d434262`（[v1.2][W1-3] F2 配置Schema+capability门控+effective）
- **分支**：`v1.2/w1-1-http-tool`（叠加在 W1-1/W1-2 之上；本卡不新建长期分支、不 push、不动 main）
- **基线**：`c14f74d`（W1-2 证据包 HEAD，其代码提交为 `1a7deb2`）
- **本卡提交**：`cf94f2e`（代码 + 用例）；证据包为后续提交
- **范围边界**：`TOOL_AUDIT` 审计在 W1-4；前端配置表单/`configSchema.ts` 镜像在 W1-5 ——
  本卡只做「配置契约、能力门控、生效配置自洽、能力上报」，不改路由、不加审计事件、不动前端。
- 日期：2026-11-27

## 1. 交付内容

| 文件 | 变更 |
|---|---|
| `shared/protocols/config_schema.py` | `tools.http_request` **可选对象**（9 个键）+ 值域常量 + `http_request_config_errors()`（主机名语义校验）；`config_errors()` 合并该层错误；`HTTP_TOOL_CAPABILITY` 常量 |
| `console/services/config_service.py` | `runtime_capabilities()` + `apply_capability_gating()`；接入 `apply_runtime_sections`（生效配置唯一拼装点）与 `validate_config_body(partial=True)`（单层模板校验） |
| `runtime/control_client.py` | `RuntimeClientConfig.capabilities` 默认清单新增 `http_tool` |
| `runtime/service.py` | `_capabilities()` 兜底清单新增 `http_tool`，并在过滤后**显式补齐**（覆盖运维整体替换 capabilities 的场景） |
| `tests/test_v12_w13_http_config_gate.py` | 105 例证伪用例（Schema 值域/主机名语义/默认关/读写双闸门/deny 优先/effective 门控/sha 口径/能力上报/工具下发） |
| `docs/evidence/v12_w1_3/` | 证据包（基线红、5 组变异、契约门禁、PG 全量、凭据扫描、`scripts/replay.sh`） |

## 2. 关键设计决定（与设计包对齐的理由）

### 2.1 段是「可选对象」，缺省语义 = 关闭

设计 §7 明确 `schema_version` 保持 `1.0`、`http_request` 为可选对象、旧配置不带该键 =
默认关闭。落地：

- Schema 里 `http_request` 不是 `required`，因此**已有模板/版本一字不改仍然合法**；
- 运行期 `HttpPolicyConfig.from_config()`（W1-1）对缺失键回落默认值：读关、写关、
  `allowed_hosts` 空（公网任意、仍过 SSRF）、端口 `[80,443]`、超时 10s、响应体 256 KiB；
- 读/写门控是**严格布尔**（`is True`）：字符串 `"true"`、数字 `1` 都不算开启。配置写错 ≠ 意外开网。

### 2.2 为什么值域常量放在 `shared`，并加「两侧对拍」用例

`runtime/http_policy.py` 是运行期硬上限的唯一来源（W1-1 已实现夹紧），但 `shared` 层
**不得**反向 import `runtime`（分层依赖）。因此 `config_schema.py` 自带一份常量，并用
`test_policy_bounds_match_schema_constants` 逐项对拍：

| 项 | Schema 值域 | 运行期硬上限 |
|---|---|---|
| `timeout_seconds` | 1..30 | `MAX_TIMEOUT_SECONDS=30` |
| `max_response_bytes` | 1024..262144 | `MAX_RESPONSE_BYTES=262144` / `MIN_RESPONSE_BYTES=1024` |
| `max_redirects` | 0..3 | `MAX_REDIRECTS=3` |
| `max_requests_per_run` | 1..16 | 默认 `MAX_REQUESTS_PER_RUN=8`（配置可放宽到 2×，仍受 run 预算约束） |
| `allowed_ports` 默认 | 运行期 `[80,443]` | `DEFAULT_ALLOWED_PORTS` |
| hosts | ≤64 项 / 每项 ≤253 | `_MAX_HOST_PATTERNS` / `_MAX_HOST_PATTERN_LENGTH` |

任一侧改动而另一侧没跟上 → 该用例变红。变异 2（把响应体上限改成 10 MiB）实测 2 failed。

### 2.3 主机名语义单独一层（JSON Schema 表达不了的才放这里）

`allowed_hosts` / `denied_hosts` 的规则（设计 §5.6）：只允许精确主机或 `*.` 前缀通配、
IDN 归一、不允许裸 `*`。JSON Schema 只能表达「字符串、≤253」，所以：

- Schema 只兜类型/条数/长度/去重（`uniqueItems`）；
- `http_request_config_errors()` 兜结构语义：裸 `*` / 中缀 `*` / `example.*` / scheme /
  端口 / 路径 / 标签以 `-` 起止 / 连续点 / 首尾空白 / IDN 转 punycode 失败 / **归一后重复**；
- 错误文本与既有 Schema 错误同格式（`字段/路径: 说明`）+ 稳定码
  （`HTTP_HOST_FORMAT_INVALID` / `HTTP_HOST_DUPLICATE`），且**不与 Schema 错误重复**
  （用例 `test_semantic_errors_do_not_duplicate_schema_errors` 断言同一处错误只有一条）。

为什么必须在**发布前**拦：否则非法主机名能发布成功，Runtime 每次调用才失败，错误码
退化成 `HTTP_INVALID_URL`（看起来像模型给错了 URL，而不是管理员配错了白名单）。
因此这一层同时接进两个入口：`config_errors()`（完整生效配置 / Runtime 热应用复核）与
`config_service.validate_config_body(partial=True)`（单层模板/版本发布）。

### 2.4 capability 门控：在「生效配置唯一拼装点」裁，且只裁一个子键

`tools` 段与 `http_request` 对象都是 `additionalProperties: false`，旧 Runtime 收到不认识
的键会在 `config_errors`（`runtime/control_client.py` 的配置应用前复核）直接
`CONFIG_FAILED`。设计 §7 要求按 `Runtime.capabilities` 裁剪，落地要点：

- **位置**：`apply_runtime_sections()`（`effective_config_detail` / `effective_config_for_version`
  的唯一拼装点）→ `desired_manifest.sha256`、灰度期望、变更分类自动同口径；
- **粒度**：只 `pop("tools.http_request")`，`allowed`/`denied`/`max_tools_per_request`/
  `local_exec` 原样保留；`tools` 因此变空时才整段去掉；
- **fail-closed**：`capabilities_json` 解析失败 / 非数组 / Runtime 不存在 → 能力集为空 → 剔除；
- **不改入参**：返回新字典（拼装点有两个调用方，复用同一份 body 时不能被串味
  —— 与 R6-BE-fix MINOR-6 同一教训）；
- **sha 在门控之后**：`test_effective_sha_is_computed_after_gating` 用「同配置 + 两台能力不同
  的机器」断言生效 sha 不同。若先算 sha 再裁剪，设备回报的 sha 会与 Console 期望恒不相等
  → 灰度恒 `sha_mismatch`（R6 现场踩过的坑）。

### 2.5 能力上报

- `RuntimeClientConfig.capabilities` 默认清单加 `http_tool`（实现能力，与「是否配置了
  通道/工具」无关，与 DEF-008 的 `wecom_ws` 同一语义）；
- `_capabilities()` 在过滤 `CHANNEL_CAPABILITIES` 之后**显式补齐**：运维/测试可能整体
  替换 `RuntimeClientConfig.capabilities`，若只依赖默认清单，能力门控会永远不下发该段
  （变异 4 实测 2 failed）。

## 3. 证伪证据（`docs/evidence/v12_w1_3/`）

| 证据 | 结果 |
|---|---|
| `new_tests_green.log/.xml` | 105 passed（本卡新用例全绿） |
| `baseline_absent.log` | 基线 `c14f74d` 原样拷入用例 → `ImportError: cannot import name 'HTTP_TOOL_CAPABILITY'`（1 collection error） |
| `baseline_semantics.log` | 基线 + 仅补符号的临时垫片（语义全缺）：**94 failed / 11 passed**；11 passed 全是 W1-1/W1-2 既有行为（默认 fail-closed、工具不可见），本卡新增语义 0 条在基线上成立 |
| `mut1_gating_off.log` | 门控不接线 → **3 failed**（effective 剔除 3 例） |
| `mut2_resp_max.log` | `max_response_bytes` 上限放到 10 MiB → **2 failed**（值域 + 两侧对拍） |
| `mut3_host_wildcard.log` | 接受裸 `*` / 中缀 `*` → **5 failed**（含单层模板校验） |
| `mut4_capability.log` | 不上报 `http_tool` → **2 failed**（默认清单 + 显式补齐） |
| `mut5_semantic_unwired.log` | 语义校验不接线 → **20 failed**（主机名用例整组） |
| `contract_sec005.log` | `test_openapi_contract_sync` + `test_sec005_audit_before_after` + `test_minor11_openapi_alignment`：**8 passed / 2 skipped**（本卡未改路由、未加 `record_audit` 调用点） |
| `pg_matrix.log` + `postgres_matrix.xml` | PG 全量 **1901 例 / 0 failed / 0 errors / 9 skipped**（976.61s）；W1-2 1796 → 本卡 1901（+105 例，无丢例） |
| `leak_check.log` | 凭据扫描 `verdict=NONE` |

> PG 矩阵数字以 `pg_matrix.log` 末行为准（本文表格与 `pg_matrix_summary.txt` 同源）。

### 3.1 契约门禁的环境注意（项目级副本）

`tests/test_openapi_contract_sync.py` 有两个参数：仓库副本（`backend/.../docs/contracts/openapi.json`）
与**项目级副本**（`<项目根>/docs/contracts/openapi.json`，前端依赖）。

- 仓库副本：本卡改动后仍与 live spec **逐字节一致**（探针 `content_equal=True`）；
- 项目级副本：**已被另一张卡在 09:39 重导出**，里面对
  `/api/v1/config-versions/{version_id}` 多了一个 `delete` operation，不在本分支的 app spec 里
  → 在主仓工作区跑该参数时会红。**这与本卡无关**：同一探针在基线 `c14f74d` 上同样是
  `content_equal=False`（`live_paths=109/109`、paths 集合相等，差异只在那个 operation）；
- 因此本卡的契约门禁在**工作树**里跑（项目级副本按既有逻辑 skip）：
  **8 passed / 2 skipped**。等集成卡把含该 `delete` 路由的分支合入后再重导时，两份副本会一起回到 true。

## 4. 与相邻卡片的关系（未越界）

- **W1-1/W1-2**：guard / 读写工具 / 预算 / DryRun 一行未改；`HttpPolicyConfig.from_config`
  的读取口径与本卡 Schema 逐项对齐（对拍用例固化）。W1-2 的 39 例、W1-1 的 175 例在 PG
  矩阵内仍全绿。
- **W1-4（审计）**：未新增 `TOOL_AUDIT` 信封、未新增 `record_audit` 调用点
  （SEC-005 静态门禁仍绿）。能力清单里**没有**提前声明 `tool_audit`：能力 = 已实现的能力，
  先声明会让 Console 提前下发它还不认识的审计协商。
- **W1-5（前端）**：`frontend/.../src/utils/configSchema.ts` 镜像与
  `tests/contract-snapshot/config_schema.py` 快照**未改**（禁触碰前端）。后端契约已就位，
  前端卡需按本卡字段名/值域同步镜像；前端用例 `configSchemaLocalExec.test.ts` 读的是
  FE 自己的快照，与后端 `shared/protocols/config_schema.py` 尚未自动对拍 —— 建议 W1-5
  顺手把快照刷新，避免两份 Schema 漂移。
- **契约**：本卡无新增/变更用户路由 → `docs/contracts/openapi.json`（仓库副本）与项目级
  副本**字节不变**；契约门禁用例复跑仍绿（8 passed / 2 skipped）。

## 5. 已知限制 / 后续建议

1. **静默剔除可观测性**：能力缺失时生效配置里直接没有该段，管理员只会看到「配了但没生效」。
   v1.2 未加 readiness warning（设计未要求）；若产品要「配置了但设备不支持」的显式提示，
   建议在 `readiness_service` 增 `CAPABILITY_HTTP_TOOL_MISSING`（warning 级）。
2. **`allow_write=true` 而 `enabled=false` 是合法配置**（语义 = 全关）：本卡不把它当错误
   （允许管理员临时关总闸但保留写开关），门控严格 fail-closed。若希望「配错即报错」，
   需要产品裁决。
3. **`allowed_ports` 无法表达「任意端口」**：设计 D3 明确其他端口必须显式列出，因此没有
   `"*"`/范围语法；需要大量端口时应改为白名单主机模式。
4. **IPv6 字面量主机不在白名单语法内**（`[::1]` 被拒）：v1.2 不允许私网/环回，公网 v6
   字面量属罕见用法；需要时应扩展语法并同步 `http_policy.host_matches`。
5. **`max_requests_per_run` 上限 16 = 运行期默认 8 的 2 倍**：放宽只影响 handler 级计数，
   run 级 `max_tool_rounds` 仍是硬顶（复杂模式 ≤8 批次），不会出现「配置放宽 = 预算失效」。
