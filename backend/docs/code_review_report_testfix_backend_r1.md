# 后端代码审查报告 —— 测试反馈第 1 轮修复复审（后端第 4 轮）

- 任务：`t_a4b8d661`（[代码审查] FlashAgent 后端 - 测试反馈修复复审）
- 审查对象：`backend/flash-agent-backend` 提交 `6b6073a`（BUG-001/CR-002）→ `6f1323a`（CR-001）→ `03033e9`（CR-003）→ `970a324`（契约/文档）→ `fb5b875`（证据脚本）→ `b0064f1`（日志补路径）；基线 `eb43c73`
- 依据：`docs/test_feedback_round1.md`（人类实测反馈，优先级高于 requirements.md 原校验表）、被审方 `docs/repair_log_backend_20261120_round1.md`
- 日期：2026-11-20
- 审查方式：**只审查，不改代码、不建任务**。所有结论来自本轮亲自执行的真实进程探针与全量回归，不采信被审方证据文件
- 结论：**approved = true**
  - 本轮 4 项反馈（BUG-001 / CR-001 / CR-002 / CR-003）**全部核销**，且均在与基线（`eb43c73`）同一负载的对照下验证
  - **0 BLOCKER、0 回归**；1 项 MAJOR 为**既有缺陷**（基线同样存在，非本轮引入），7 项 MINOR（非阻断）

> 说明：本轮 4 个验收点全部通过且无回归，故对本轮修复判 `approved=true`；但 MAJOR-01（PATCH 往返）是既有缺陷，建议在发布前修复（详见 §4）。

---

## 1. 复跑环境与方式

| 项 | 值 |
|---|---|
| 运行方式 | 真实 `uvicorn` Console 进程（Alembic 迁移后的真实 SQLite）+ 真实上游 HTTP 桩进程；**未使用任何 in-process TestClient 伪造** |
| Console | `.venv/bin/python`（Python 3.13.5），`FA_MASTER_KEY` 临时值，`env=test` |
| 上游桩 | 自建 `stub_upstream.py`（11 种上游行为：ok/auth/forbidden/err500/notjson/empty/dirty/slow/redirect/big/echo） |
| 探针脚本 | `/opt/data/profiles/backend_reviewer/cache/scratch/r4/`：`probe_r4.py`、`probe_logs.py`、`probe2.py`、`probe3.py`、`probe3_base2.py`（基线 worktree 对照）、`probe4.py`、`stub_upstream.py` |
| 基线对照 | `git worktree add …/base_wt eb43c73`（用后已 `git worktree remove`） |
| 容器 | 未启动任何 compose 容器；`docker ps` 仅平台自带 `hermes01~03`，无 flash-agent 残留 |

---

## 2. 逐项核销表

| # | 验收项 | 结论 | 关键实测（本轮亲自执行） |
|---|---|---|---|
| 1 | **BUG-001** 原错误负载创建 Provider | ✅ 通过 | 前端原负载（`context_window_tokens=32768`、`timeout_ms=120000`）`POST /api/v1/provider-presets` → **201**；基线 `eb43c73` 同负载 → **400 `INVALID_PROVIDER_OPTION`「未知选项: ['context_window_tokens', 'timeout_ms']」**（与人类反馈 request_id `689b6bb6…` 的错误码/文案一致） |
| 1a | 字段全链路：schema | ✅ | `ProviderPresetCreate/Patch.options` 的 OpenAPI `json_schema_extra` 声明 9 个一等字段，`context_window_tokens: min 2048 / max 1048576 / default 32768`、`timeout_ms: 1000~600000` |
| 1b | 字段全链路：存储 | ✅ | `fa_provider_presets.options_json` 仅含规范名（实测 9 行创建记录：`context_window_tokens`/`timeout_ms`，**无** `context_window`/`timeout_seconds`） |
| 1c | 字段全链路：读取 | ✅ | `GET /provider-presets/{id}`、`GET /provider-presets`（列表）均返回规范名；历史别名行读路径归一（`provider_payload`） |
| 1d | 字段全链路：下发 Runtime | ⚠️ 见 OBS-01 | ProviderPreset → Runtime 配置无自动映射（Console 不生成 Runtime `provider` 块）；Runtime 侧另有 `provider.context_window`（1024~1048576）与 `ExecuteRequest.context_window`（ge=4096）。被审方已在修复日志 §3/§8.2 披露，**非本轮引入**，不影响本轮 4 项验收，但需产品/架构结论 |
| 2 | **CR-001** 无密钥 Provider | ✅ | 缺省 `secret_ref_id` → 201；显式 `null` → 201；`secret_configured=false`；`discover-models` 无密钥 → 200（上游实测**未收到** `Authorization` 头） |
| 2a | CR-001 1 字符短密钥 | ✅ | `POST /secrets {"value":"zk9"}` 201；`POST /secrets/{id}/rotate {"value":"z"}`（1 字符）200；短密钥绑定 Provider → 201 |
| 2b | CR-001 无残留最小长度校验 | ✅ | `SecretCreate/SecretRotate.value` OpenAPI `minLength` = **null**（实测契约）；`secret_service.MIN_SECRET_LENGTH=1`；空字符串 → 400 `SECRET_VALUE_REQUIRED`（语义正确：无密钥=不绑定，而非存空密文） |
| 2c | CR-001 密钥不落日志 | ✅ | 日志捕获器 **137 条记录**（root DEBUG 级，含 `httpcore` 请求/连接日志，证明捕获链路有效），`inline api_key` 与短密钥明文**均未出现**；同时全库审计 44 条事件亦无密钥材料；`fa_secrets.encrypted_value` 无明文 |
| 3 | **CR-002** 上下文边界 | ✅ | 2048 → 201；1048576 → 201；1048577 → **400**；2047 → **400**；`timeout_ms` 999/600001 → 400，600000 → 201 |
| 3a | CR-002 OpenAPI 一致 | ✅ | 运行时 `/openapi.json`：74 paths，`context_window_tokens` min 2048 / max 1048576；两份导出契约（`docs/contracts/openapi.json` 与前端契约）sha256 均为 `7bc44e3e…`（逐字节一致） |
| 4 | **CR-003** 三模式实测 | ✅ | inline → 200 `auth_mode=inline`，上游实测收到 `Bearer inline-zk9-abc`；secret_ref → 200，上游收到 `Bearer zk9`；preset（含密钥的 preset）→ 200 `auth_mode=preset_secret_ref`，上游收到 `Bearer pp3`；preset 无密钥 → 200 `auth_mode=none`；preset + 显式 secret_ref → 200 `auth_mode=secret_ref` |
| 4a | CR-003 错误分类 | ✅ | 401→400 `PROVIDER_DISCOVERY_UNAUTHORIZED`；403→400 同上；上游500→502 `UPSTREAM_ERROR`；404→502 `INCOMPATIBLE`；非 JSON→502 `INCOMPATIBLE`；`data:[]`→502 `INCOMPATIBLE`；慢上游 + `timeout_ms=1000`→**504 `TIMEOUT`**；未监听端口→502 `NETWORK_ERROR`；1.2MB 响应→502 `INCOMPATIBLE`；脏数据 7 条→3 条（去重/过滤/trim 正确） |
| 4b | CR-003 入参歧义 | ✅ | preset+base_url → 400 `DISCOVERY_TARGET_CONFLICT`；都不给 → 400 `DISCOVERY_TARGET_REQUIRED`；api_key+secret_ref → 400 `DISCOVERY_CREDENTIAL_CONFLICT`；不存在 preset → 404 `PROVIDER_NOT_FOUND`；不存在 secret → 400 `SECRET_NOT_FOUND`；`timeout_ms` 越界 → 400 `VALIDATION_ERROR` |
| 4c | CR-003 权限 config_editor+ 负例 | ✅（含 1 项范围问题） | 全局 `config_editor` → 200；`tester` → 403；`viewer` → 403。**但** group-scope `config_editor` 也能通过（见 MINOR-01） |
| 4d | CR-003 审计无密钥材料 | ✅ | `fa_audit_events` 中 `provider.preset.discover_models` **26 条（18 failure / 8 success）**；detail 键集合仅两种：`{error_code,http_status}`、`{base_url,auth_mode,model_count,upstream_status}`；无任何密钥/token/Bearer 片段。失败分支显式提交生效（失败审计确实落库） |
| 4e | CR-003 SSRF 防护 | ✅（边界见 MINOR-02/03/04/05） | `http://user:pass@…` → 400 `INVALID_URL`（**写入路径同样 400**，收紧一致）；`file:///etc/passwd` → 400；302 重定向**不被跟随**（返回 502 而非上游 200）；响应体 >1MB 被拒；模型条目上限生效；内网地址按本地模型场景**允许**（127.0.0.1 正常发现），策略方向正确 |
| 5 | **回归**全量 pytest | ✅ | `.venv/bin/python -m pytest -o addopts="" -q` → **335 passed, 1 warning in 241.72s，EXIT=0**；基线 `eb43c73` collect = **288**，新增 47（与修复日志一致）；0 failed / 0 skipped / 0 error |
| 5a | 回归 E2E 故事 | ✅ | `.venv/bin/python -m tests.e2e.run_story` → **44 个 `[PASS]`、0 `[FAIL]`、`RESULT: PASS`、EXIT=0** |
| 6 | 新问题分级 | ✅ | 1 MAJOR（既有）+ 7 MINOR（详见 §4） |

---

## 3. 复跑证据摘要（原始文件路径）

| 证据 | 路径 | 摘要 |
|---|---|---|
| 全量单测 | `…/r4/pytest_full2.log` | `335 passed, 1 warning in 241.72s`，`EXIT=0` |
| E2E | `…/r4/e2e_story.log` | 44 PASS / 0 FAIL / `RESULT: PASS` / `EXIT=0` |
| 主探针 | `…/r4/probe.json` | BUG-001 201；别名/冲突/未知键；CR-001/002 全边界；CR-003 三模式 + 10 类错误 + 权限 + OpenAPI |
| 日志泄露探针 | `…/r4/probe_logs.json` | `captured_records_total=137`，`log_contains_inline_key=false`，`log_contains_short_secret=false` |
| preset 密钥复用 | `…/r4/probe2.json` | 上游实测 `auth:Bearer pp3`（preset 解密链路真实工作） |
| PATCH 往返 | `…/r4/probe3.json` | `patch_name_only → 400`、`patch_readback_options → 400`、`patch_single_option → 200` |
| 基线对照 | `…/r4/probe3_base.json` | 基线：`canonical → 400「未知选项:['context_window_tokens','timeout_ms']」`；基线 `patch_name_only → 400`（证明 MAJOR-01 为既有） |
| scope 探针 | `…/r4/probe4.json` | group-scope `config_editor`：discover → 502（已发起上游请求，权益通过）vs create preset → 403 |
| 审计明细 | `…/r4/audit_check2.py` 输出 | 26 条 discover 事件；detail 键集合白名单化，无密钥 |

---

## 4. 新发现问题

### MAJOR-01（既有缺陷，非本轮回归）PATCH `/provider-presets/{id}` 不带 `options` 时 400「未知选项: ['capabilities']」

- 位置：`console/services/resource_service.py:305-357`（`validate_provider_options` 未知键校验 + `cleaned["capabilities"]`）、`:404` 之后（`provider_payload`）、`:384-402`（`update_provider_preset` 用库内 options 兜底）
- 现象（实测）：
  - `PATCH {"name":"p3-renamed"}` → **400 `INVALID_PROVIDER_OPTION`：未知选项: ['capabilities']；支持的标准配置项: […]**
  - 把 `GET` 返回的 `options`（含 `capabilities`）原样 `PATCH` 回去 → **400**（API 自己产出的载荷 API 自己不接受）
  - `PATCH {"options":{"context_window_tokens":65536}}` → 200（显式带 options 时正常）
- 影响：API 层「只改名 / 只改 base_url / 远端脚本回读后再保存」全部失败；前端 `ProviderView.buildInput()` 始终提交全量 `options`（已核对 `src/views/ProviderView.vue:248-266`），故 UI 不受影响
- 性质：**既有缺陷**。基线 `eb43c73` worktree 实测同样 400（`probe3_base.json`）；代码层面基线 `_PROVIDER_OPTION_KEYS` 也不含 `capabilities`，且同样把 `capabilities` 写进 `options_json`
- 建议修复：校验前剔除只读派生键（`capabilities`），或把 `capabilities` 从落库 options 中分离、由 `provider_payload` 派生返回；补一条「PATCH 只改名」与「GET→PATCH 往返」用例

### MINOR-01（本轮新增，CR-003）`require_any` 不看 scope：group-scope 的 config_editor 也能调用 discover

- 位置：`console/security/rbac.py:78-85`（`require_any` 用 `has_permission`，与 `has_global_permission` 不同，忽略 grant 的 `scope_type/scope_id`）、`console/api/routes/resources.py:297`
- 实测：用户 `config_editor` + `scope_type=runtime_group, scope_id=group-under-test` → `POST /provider-presets/discover-models` **通过**（返回 502 = 已真实发起上游连接）；同一用户 `POST /provider-presets` → 403「需要全局范围权限: providers:write」
- 影响：ProviderPreset 是全局资源，同模块写入端点一律 `require_global`（`resources.py:344/371/386`，文件头注释亦声明「避免用 runtime scope 绕过配置中心治理」）。新增端点用 scope-blind 的 `require_any`，使受限于单个 runtime group 的编辑者获得「让 Console 向外发一次任意 HTTP GET」的全局能力（与 MINOR-02 叠加即为网络探测原语）
- 建议：改为 `require_any` 的全局版本（`has_global_permission` 任一命中），或按产品口径明确「分组编辑者可测试连接」并写进需求 §3.1；同时补 group-scope 负例用例

### MINOR-02（本轮新增，CR-003）SSRF 策略未拒止链路本地/云元数据地址

- 位置：`console/services/provider_discovery.py:35-37,107-120`、`resource_service._validate_url`
- 实测：`http://169.254.169.254/latest/meta-data` → Console **真实发起连接**（`ConnectTimeout`）→ 502 `PROVIDER_DISCOVERY_NETWORK_ERROR`
- 评价：**允许内网是本地模型场景的必要设计**（127.0.0.1/10/172.16/192.168 均应放行），方向正确；但 169.254.0.0/16（含云元数据）与常见元数据域名没有理由放行
- 建议：仅对 `169.254.0.0/16`、`fe80::/10`、`metadata.google.internal` 等做拒止（不影响本地模型），或提供 `FA_PROVIDER_DISCOVERY_ALLOWLIST`

### MINOR-03（本轮新增，CR-003）响应体 1MB 上限在完整读入后才检查

- 位置：`console/services/provider_discovery.py:120`（`client.get()` 一次性读完）+ `:150-155`（读后才判长度）
- 影响：恶意/异常上游返回超大响应体时，内存已按完整大小分配，`MAX_RESPONSE_BYTES` 只阻止后续解析，防不住内存膨胀；文档「响应体 1 MB 上限」表述偏强
- 建议：`client.stream()` + 累加计数，超限立即 `break` 并按 INCOMPATIBLE 处理

### MINOR-04（本轮新增，CR-003）3xx 未单独分类，提示误导

- 位置：`console/services/provider_discovery.py:133-162`
- 实测：302 上游 → 未跟随重定向（安全，符合声明），但空响应体走 JSON 解析 → 502 `PROVIDER_DISCOVERY_INCOMPATIBLE`「上游返回的不是 JSON」
- 建议：3xx 显式分支，返回 `PROVIDER_DISCOVERY_UPSTREAM_ERROR` 并提示「上游返回重定向（HTTP 302），Console 不跟随重定向，请直接填写最终 Base URL」

### MINOR-05（本轮新增，契约）`base_url` 允许携带 query/fragment，拼接后成畸形 URL

- 位置：`console/services/provider_discovery.py:35-37`（`f"{base_url.rstrip('/')}/models"`）、`resource_service._validate_url`
- 实测：`base_url="http://127.0.0.1:9/v1?x=1"` → 生成 `http://127.0.0.1:9/v1?x=1/models` → 502 NETWORK_ERROR（错误信息里能看到畸形 URL）；写入路径也接受并存库
- 建议：`_validate_url` 拒绝 `parsed.query`/`parsed.fragment`（或 discovery 侧用 `urljoin` 正确拼接）

### MINOR-06（CR-001 邻域）删除被 Provider 引用的密钥成功，发现端点静默降级为无密钥

- 位置：`console/services/secret_service.py:132-147`（只检查 `fa_secret_bindings`）、`console/db/models.py:330-332`（FK `ondelete="SET NULL"`）
- 实测：删除被 preset 引用的 secret → 204；随后 `discover-models {preset_id}` → 200 `auth_mode=none`（密钥静默消失，无告警）；需要鉴权的上游此后会 401
- 建议：删除前检查 provider/mcp/channel 的 `secret_ref_id` 引用（或返回 409 `SECRET_IN_USE` 附引用清单），至少在审计 detail 中记录「被解绑资源数」

### MINOR-07（本轮新增，文案）别名冲突报错把两个字段写成同一个名字

- 位置：`shared/protocols/providers.py:220-223`
- 实测：`{"context_window":65536,"context_window_tokens":32768}` → 「`context_window_tokens` 与规范字段 `context_window_tokens` 取值冲突（32768 != 65536）」
- 影响：拒绝行为正确，但文案无法定位是哪个别名冲突；建议消息里保留原始键名与其归一目标

### OBS-01（已披露的架构边界，非缺陷）Preset 选项不自动下发 Runtime

- `console/` 内不存在 ProviderPreset → 配置版本 `provider` 块的转换代码（`grep provider_preset` 仅命中 CRUD/导出）；Runtime 读取 `provider.context_window`（`runtime/service.py:255-257`、`shared/protocols/config_schema.py:58`）与 `ExecuteRequest.context_window`（`runtime/service.py:51,58`，ge=4096）
- 口径差异：Preset 2048~1048576 / Runtime 请求负载 4096~1048576 / Runtime 配置文档 1024~1048576
- 被审方在修复日志 §3「未动的边界」与 §8.2 明确披露，本轮不作为缺陷；但「UI 填 1M 是否真的到达 Runtime」需在发布说明或后续需求中给出结论

---

## 5. 安全审查清单（本轮范围）

| 检查项 | 结论 |
|---|---|
| SQL 注入（ORM/参数化） | ✅ 全部 SQLAlchemy ORM / 参数化，无字符串拼接 SQL |
| 密钥加密存储 | ✅ `fa_secrets.encrypted_value` 为密文（实测无明文），AES-GCM + key_version |
| 密钥不落日志 | ✅ 137 条日志记录/44 条审计事件中均无密钥材料（捕获链路已验证有效） |
| 密钥不回显 | ✅ `SecretOut`/`ProviderPresetOut` 只有 `secret_ref_id`+`secret_configured`；discover 响应无 `api_key` |
| 权限校验 | ⚠️ 主流程正确（tester/viewer 403），scope 语义见 MINOR-01 |
| 输入校验 | ✅ 未知选项拒绝（含注入式键名 `shell_command`）、范围校验、URL scheme/userinfo 校验 |
| SSRF | ⚠️ 方向正确（http(s) only、拒 userinfo、不跟随重定向、大小/条数上限），元数据地址未拒止（MINOR-02） |
| 错误信息不暴露内部细节 | ✅ 上游错误统一分类文案；422 校验错误只回 `loc/type/msg`，不回显输入值（实测超长 `api_key` 不回声） |
| 审计完整性 | ✅ 成功/失败均留痕，失败分支显式提交（实测 18 条失败审计落库） |
| 事务/并发 | ✅ 发现端点为 `def`（线程池执行）+ 同步 httpx，无事件循环阻塞；连接数受限（2/0） |

---

## 6. 审查纪律声明

- 未修改任何产品代码；未创建任何 kanban 任务；未 `git push`
- E2E 运行会重写 `tests/e2e/artifacts/e2e_story_evidence.{json,md}`，已在提交前用 `git checkout --` 还原为仓库既有版本
- 基线对照用的 `git worktree`（`…/r4/base_wt`）已移除
- 全部大输出重定向到 `…/r4/*.log`，会话内只读摘要
- 未启动任何 compose 容器；无 flash-agent 容器残留

---

## 7. 结论

| 维度 | 结果 |
|---|---|
| BUG-001 | ✅ 核销（原负载 201，全链路规范名一致；基线同负载 400 可复现） |
| CR-001 | ✅ 核销（无密钥/1 字符密钥可用；无残留最小长度校验；密钥不落日志/审计/存储明文） |
| CR-002 | ✅ 核销（2048/1048576 接受、1048577 拒绝；OpenAPI 一致且两份契约同哈希） |
| CR-003 | ✅ 核销（三模式 + 10 类错误分类 + 权限负例 + 审计脱敏 + SSRF 收敛均可实测复现；权限 scope 与 SSRF 边界有 2 项 MINOR） |
| 回归 | ✅ 335 passed / 0 failed；E2E 44 PASS / `RESULT: PASS` |
| 新问题 | 1 MAJOR（既有，非回归）+ 7 MINOR + 1 已披露观察项 |

**approved = true**

发布前建议（不阻断本轮验收）：
1. 修 MAJOR-01（PATCH 往返，半天工作量 + 2 条用例）
2. 按产品口径决定 MINOR-01（scope）——若维持「分组编辑者可测试连接」，请写进需求 §3.1；否则改全局判定
3. MINOR-02/03 一并处理（SSRF 元数据拒止 + 流式限额）
