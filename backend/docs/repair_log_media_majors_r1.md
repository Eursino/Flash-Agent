# 修复日志：企微媒体批 4 MAJOR（含 2 安全项，t_2662a663）

- 审查依据：`docs/code_review_report_media_r1.md`（approved=false，1 BLOCKER / 4 MAJOR / 8 MINOR，37 探针 31 PASS）
- 本卡范围：M1 / M2 / M3 / M4 四项 MAJOR（B1 出站工具由子卡 t_60bdbd4e 完成，本卡只做**集成核实**）
- 工作分支：`t_2662a663`（worktree `/opt/data/projects/flash-agent/.worktrees/t_2662a663`），基于 main `21bf326`
- 原则：每项都有**效果级**断言（真实 ws Mock + 真实 Runtime + 真实 HTTP 请求/真实 httpx），
  不采信「看起来支持」；变异验证用来证明用例真的咬得住。

---

## 1. M1 —— video 入站是死路径

### 根因
`runtime/channels/wecom_protocol.py`：`MEDIA_MSG_TYPES` 含 `video`，但 `SUPPORTED_MSG_TYPES`
不含；`wecom.py::supported_type` 在**媒体下载之前**就判「暂不支持」，回「目前支持：文本、图片、文件、语音」。
于是协议层的 video 解析/解密/落盘代码全部不可达，规格①的 video 分支零交付。

### 修复
- `SUPPORTED_MSG_TYPES` 增加 `video`（与 `MEDIA_MSG_TYPES`/`SEND_MSG_TYPES` 对齐）；
- 不支持回执文案改为「文本、图片、文件、语音、视频」（与实际能力同源，避免再出现「文档说支持、代码拒绝」）。

### 效果断言
`tests/test_wecom_media_inbound.py::test_video_frame_downloaded_decrypted_and_reported`
- 断言 `video ∈ SUPPORTED_MSG_TYPES`；
- 推 `msgtype=video`（url + aeskey + name=clip.mp4）→ 工作区出现 `m-video-1_0.mp4`，**逐字节等于明文**（解密正确）；
- 模型实收上下文含「视频」与 `media/dm_zhangsan/m-video-1_0.mp4`；
- 回执**不含**「暂不支持」；通道分类计数 `inbound_types[video] == 1`。

---

## 2. M2 —— vision 密钥误用（安全）：主模型密钥被发往视觉供应商

### 根因
`runtime/service.py::_vision_provider` 的密钥顺序是
`FA_VISION_API_KEY → main_provider["api_key"] → FA_PROVIDER_API_KEY`，**从不读取 `vision["api_key_ref"]`**；
`api_key_ref` 在 schema/`vision_contract` 里是对外承诺的字段，仓库内却没有任何解析实现
（`console/`、`runtime/` 除协议常量外 0 命中）。结果：跨信任边界的凭证外泄 + 视觉端点 401。

### 修复（Console → Runtime 注入链路）
| 环节 | 实现 |
|---|---|
| Console 解析 | 新增 `console/services/secret_injection.py`：`collect_api_key_refs` 收集 `provider.api_key_ref` / `provider.vision.api_key_ref` / `providers[].api_key_ref`；`resolve_secret_refs` 按**引用名**查 `fa_secrets` 并用 AES-256-GCM 解密；解密失败按「未解析」处理（不吞异常、不泄漏细节） |
| Console 下发 | `console/control/handlers.py::_handle_config_fetch` 在应答里增加**独立字段** `secrets`（引用名 → 明文）；`body` 仍只有引用 —— 配置体/版本快照/导出/日志都不出现明文 |
| 校验期 fail-fast | `config_service.validate_version` / `validate_effective_config` 追加 `secret_ref_errors`：引用不存在或解不开 → 配置页/下发前即报错（`api_key_ref: 密钥引用 X 不存在或无法解密`），杜绝「配了不生效」 |
| Runtime 落盘 | `config_store.save_secret_values/secret_values`：写 `<state>/secrets.json`（`0600`，`tmp + os.replace` 原子替换）；空 map 覆盖为空（fail-closed，不沿用旧值） |
| Runtime 解析 | 新增 `runtime/secret_ref.py`（`resolve_api_key` / `SecretRefError`，错误码 `SECRET_REF_REQUIRED`/`SECRET_REF_UNRESOLVED`）；`control_client` 在 CONFIG_FETCH 应用前落盘注入值 |
| 凭证选择 | `_vision_provider(vision, *, secret_lookup, main_has_key)`：有 `api_key_ref` → 必须解析成功；无 `api_key_ref` → 只接受显式 `FA_VISION_API_KEY`；**主模型有密钥而视觉没有独立密钥 → 返回失败原因，绝不回落主密钥**。主模型的 `api_key_ref` 同样走解析（解析失败 `/v1/execute` 400 `SECRET_REF_UNRESOLVED`） |

### 效果断言
- `tests/test_vision_secret_ref.py`（10 例）：
  - 解析成功 → `provider.api_key == "VISION-KEY-222"`；
  - 引用未注入 → `provider is None` 且原因含引用名、不含主密钥；
  - 主模型有密钥但视觉无独立密钥 → 拒绝（reason 含「拒绝复用主模型密钥」）；
  - `FA_VISION_API_KEY` → 用环境密钥；主模型无密钥（本地模型）→ 允许空密钥；
  - `secrets.json` 权限 `0600`、重启可读、空 map 覆盖；
  - `/v1/execute` 在主模型 `api_key_ref` 未解析时 400，detail 只出现引用名；
  - **Console CONFIG_FETCH 实收** `secrets == {"vision-secret": "..."}` 且 `body` 里 `VISION-KEY-222` 0 次出现；
  - 引用不存在的密钥 → `validate_version` 不通过，版本停在 draft。
- `tests/test_wecom_media_inbound.py::test_dual_provider_vision_endpoint_gets_its_own_secret`（端到端）：
  推图片 → 视觉端点实收 `Authorization: Bearer VISION-KEY-222`，主模型实收 `Bearer MAIN-KEY-AAA`
  （mock-llm 现在记录 Authorization 头，密钥错位可被直接证伪）。

---

## 3. M3 —— 图片多模态注入绕过上下文预算

### 根因
`service._prepare` 先 `fit_context`，之后才 `prepare_media_input` 读图 → 图片 token 不计入预算；
图片总量只受 `max_images≤10 × max_bytes≤10MiB` 约束（最坏 ~133MiB base64），且 `path.read_bytes()` 整块读取。
审查 E6 实测：1024 token 窗口下请求体 2,797,742 字节未被裁剪。

### 修复
- `ContextBudget` 新增 `media_tokens`（**固定占用**，`history_tokens` 相应收缩，`__post_init__` 校验总和不超窗）与
  `media_token_capacity`（= `min(total//8, total - system - tools - output - min_history)`）；
- `media_context.plan_image_injection` 四道闸：`max_images` → 单张 `max_bytes` → **单请求图片总字节硬上限**
  （`FA_VISION_MAX_TOTAL_BYTES`，默认 8MiB）→ `token_budget`；越界即跳过并记录原因；
- `estimate_image_tokens`：`max(85, ceil(bytes/512))`（确定性保守估算，不引入 PIL）；
- 顺序改为：解析附件 → 算图片计划 → `budget = replace(budget, media_tokens=plan.tokens)` → `fit_context` → 按计划注入；
- `image_data_url` 改**分片读取 + 分片 base64**（不再 `read_bytes()` + 整块编码），视觉旁路 `_describe_with` 复用同一实现；
- 降级口径：一张都放不下 → 「已保存至工作区（原因：图片超出上下文预算，已降级为只保存不解析）」，回执如实。

### 效果断言
- `tests/test_media_budget.py`（12 例）：估算单调/下限；预算收缩历史窗口；4K 窗口 `media_token_capacity == 0`；
  四道闸逐条（token/总字节/张数/单张）；分片 base64 与整块编码**逐字符一致**（1/2/3/4/5/64K+1/200K 字节）；
  按计划降级时 content 仍是字符串且回执含「上下文预算」。
- `tests/test_wecom_media_inbound.py::test_oversized_image_cannot_bypass_context_budget`（端到端）：
  `context_window=4096` + 2MiB 图 → 请求体 < 200KB（旧实现 ~2.7MB）、多模态不注入、回执如实降级、
  图片仍完整落盘（降级只影响注入，不影响保存）。

---

## 4. M4 —— 媒体下载器 SSRF（安全）

### 根因
`HttpMediaFetcher.fetch` 只校验 scheme ∈ {http,https}，`follow_redirects=True`，无主机/地址白名单。
审查 P3b/P3c：明文 http 可下载；307 到 `http://127.0.0.1:<port>/secret` 被**跟随**并取回 `INTERNAL-SECRET-42`
→ 内网探测 + 数据外带（响应还会落盘到 `/workspace` 再进模型上下文）。

### 修复
- 新增 `MediaHostPolicy`（`from_env`）：
  - scheme：`https` 放行；`http` **仅**当主机在 `FA_MEDIA_HTTP_ALLOWED_HOSTS`（支持 `*.suffix`）；其它 scheme 拒绝；URL 内嵌凭据拒绝；
  - 地址：解析目标（`socket.getaddrinfo`，可注入 resolver 便于测试）后拒绝私网 / 回环 / 链路本地（含
    `169.254.169.254`）/ CGNAT `100.64/10` / 保留 / 组播 / 未指定 / IPv6 ULA / **IPv4-mapped IPv6**（按内层地址判）；
  - `FA_MEDIA_ALLOW_PRIVATE_HOSTS` 只用于测试/联调显式登记主机（生产不得放内网）；
- 下载器改为 `follow_redirects=False` + **手工逐跳跟随**：每跳先 `policy.validate`（scheme + 解析地址）再请求，
  重定向上限 `FA_MEDIA_MAX_REDIRECTS`（默认 3），超限 `TOO_MANY_REDIRECTS`；
- 新增稳定错误码并落到回执：`BLOCKED_HOST` / `BAD_URL` / `DNS_FAILED` / `TOO_MANY_REDIRECTS`；
- 已知边界：校验与连接之间存在 DNS rebinding 的固有 TOCTOU 窗口，已在 `MediaHostPolicy` 文档中标注，
  生产需在网络层同时阻断 Runtime → 内网/元数据网段（本卡不改部署）。

### 效果断言
`tests/test_media_ssrf.py`（28 例）：
- 内网/回环/链路本地/元数据/ULA/CGNAT/`::ffff:127.0.0.1` 全部命中 `blocked_address_reason`；公网地址放行；
- 默认策略下明文 http → `BAD_SCHEME`；白名单 http 放行；`file://`/`gopher://`/`ftp://` 拒绝；
- **内网 URL 被拒且真实服务命中数 0**（未发出任何请求）；
- **307 → 内网端点：首跳命中 1 次、内部端点命中 0 次**（校验失效时内层服务会被真实命中，用例可证伪）；
- 307 → 元数据主机被拒；重定向环被 `TOO_MANY_REDIRECTS` 截断（首跳 + 2 次跟随 = 3 次请求后停止）；
- 受控白名单主机下载行为不变（修复不误伤真实媒体）；
- `MediaIngestor` 把拒绝如实记为 `BLOCKED_HOST` 且零落盘。

---

## 5. B1 出站工具 —— 集成核实（子卡 t_60bdbd4e）

- 子卡 worktree `/opt/data/projects/flash-agent/.worktrees/t_60bdbd4e`（tip `3559cb2`）重跑
  `tests/test_wecom_outbound_media.py` → **19 passed**（真实 ws Mock + 真实 Runtime：未审批 0 上传 0 帧且如实回执；
  批准后**企微侧实收** file/image 帧，`uploaded sha256 == 工作区文件`；6 类路径越界全拒；init/chunk/finish 三段失败如实回执）。
- **未把 B1 分支合入 main**：B1 基座是 `f9d4236`，与当前 main 在 `runtime/service.py` /
  `runtime/channels/wecom.py` / `runtime/channels/manager.py` 有冲突（与 t_fd917460 合入时的同一批热点文件）。
  本卡不擅自处理该合并（会吞掉 AUD 审批链语义），建议单独开集成卡，按「双方改动全保留」处理。

---

## 6. 全量回归与归属

| 运行 | 结果 |
|---|---|
| 本卡 4 个媒体文件定向 | **69 passed**（media_ssrf 28 / media_budget 12 / wecom_media_inbound 15 / vision_secret_ref 10，日志 `targeted_media_suites.log`） |
| 相关集（config_center / context_budget / control_protocol / secrets_api / def016 / wecom_channel / wecom_protocol / wecom_runtime_wiring / def014 / profile_injection / mocks） | 143 passed + 1 failed（`test_console_channel_commands_dispatch_to_runtime`，**干净 main `21bf326` 同样失败**：`AttributeError: 'Channel' object has no attribute 'enabled'` @ `console/api/routes/resources.py:943`，主仓该文件存在他卡未提交改动；单独对照日志 `baseline_wiring.log` = 1 failed） |
| 全量（第一次） | **940 passed / 1 skipped / 16 failed**（957 例，728.84s，`full_suite_run1.log`） |
| 全量（定稿复跑） | **940 passed / 1 skipped / 16 failed**（957 例，539.90s，`full_suite.log` / `full_suite.xml`；与第一次 **16 条 FAILED 逐行完全相同**，`diff` 为空 → 结果可复现） |

**16 条失败的归属（全部既存，无一条由本卡引入）**

| 归因 | 条数 | 用例 | 证据 |
|---|---|---|---|
| 既存：`runner.mode='flash'` 已不在 `EXECUTION_MODES` 枚举内（并行卡改枚举未回改用例） | 10 | `test_fr012_no_duplicate_write` ×4、`test_fr013_dry_run_compare` ×4、`test_bug_r3_001_provider_failure` ×1、`test_m08_m11_contract` ×1 | 干净 main `21bf326` 隔离 worktree 跑同一批用例 → **11 failed / 71 passed**，FAILED 集合与上表逐行相同（`baseline_main_21bf326_same_tests.log`） |
| 既存：他卡在途改动（`Channel.enabled` 不存在） | 1 | `test_wecom_runtime_wiring::test_console_channel_commands_dispatch_to_runtime` | `baseline_wiring.log`（干净 main 单跑该文件 = 1 failed） |
| **既存顺序污染**：`test_rt001_startup_schema` 的 5 条 caplog 断言 | 5 | `test_startup_refuses_to_serve_when_critical_fields_missing` ×4（`assert "STARTUP_SCHEMA_INVALID" in caplog.text` → 捕获为空）+ `test_applied_invalid_falls_back_to_last_good`（`assert "STARTUP_CONFIG_FALLBACK" in caplog.text` → 捕获为空） | `baseline_rt001_caplog_ordering.log`（干净 main `21bf326` 四组隔离实验，见下） |

**caplog 5 条的口径更正（相对本日志草稿）**

草稿曾把 5 条 rt001 caplog 失败写成「本卡新增 Console 用例建 app/跑迁移污染 caplog」，**该归因不成立**，现更正为
**既存顺序污染**：污染源是同在 `tests/` 里的 `test_m08_m11_contract`，与本卡新增用例无关。干净 main `21bf326` 上的四组实验
（`baseline_rt001_caplog_ordering.log`，同一解释器、同一 `-o addopts=""` 口径）：

| 实验 | 结果 | 结论 |
|---|---|---|
| `rt001` 单跑 | **13 passed** | 用例本身在干净树上全绿 |
| `m08` + `rt001` | **6 failed**（1 条 m08 既存 + **5 条 rt001 caplog**） | m08 就是触发源 |
| `fr013` + `rt001` | 4 failed（全是 fr013 自身既存）+ rt001 全绿 | fr013 不触发 |
| `fr013` + `m08` + `rt001` | **10 failed**，其中 5 条 rt001 与全量失败**完全相同** | 与全量顺序一致，可复现 |

机制：m08 建 app 时触发 alembic 迁移，`console/migrations/env.py:20` 的 `fileConfig(config.config_file_name)`
（alembic 默认 `disable_existing_loggers=True`）把已存在的 `flashagent.runtime.store` logger 置 `disabled`，
之后 rt001 的 `caplog` 只捕获到空串。本卡 4 个 MAJOR 的改动全部在 `runtime/`、`console/services/`、`console/control/`
与媒体相关测试，与 `test_rt001_startup_schema` / `test_m08_m11_contract` 无交集。

> `tests/test_vision_secret_ref.py` 里保留的 logger 保存/恢复 autouse fixture 是**防御性加固**（避免本文件自己的用例
> 受同样机制影响），它不是这 5 条失败的修复项——定稿全量里 5 条依然出现，属既有技术债，建议由 `test_m08_m11_contract`
> 或 `test_rt001_startup_schema` 的归属卡（在自身用例内重置 logger）单独收口。

---

## 7. 变更文件

| 类别 | 文件 |
|---|---|
| 新增 | `runtime/secret_ref.py`、`console/services/secret_injection.py`、`tests/test_media_ssrf.py`、`tests/test_media_budget.py`、`tests/test_vision_secret_ref.py` |
| 修改（Runtime） | `runtime/channels/wecom_protocol.py`（M1）、`runtime/channels/wecom.py`（M1 文案）、`runtime/channels/media.py`（M4）、`runtime/context_budget.py`（M3）、`runtime/media_context.py`（M3）、`runtime/service.py`（M2+M3 编排）、`runtime/config_store.py`（M2 注入值落盘）、`runtime/control_client.py`（M2 落盘时机） |
| 修改（Console） | `console/services/config_service.py`（M2 校验期 fail-fast）、`console/control/handlers.py`（M2 CONFIG_FETCH 注入） |
| 修改（Mock/测试） | `mocks/mock_llm.py`（记录 Authorization 头）、`tests/test_wecom_media_inbound.py`（回环白名单 fixture + video/预算/凭证隔离用例） |
| 文档/契约 | `docs/deployment/07_config_secrets.md`、`docs/deployment/10_security_checklist.md`、`docs/deployment/README.md`（`api_key_ref` 从「未接线」改为实际口径） |

契约影响：**无新增/变更 HTTP 路由**（`docs/contracts/openapi.json` 未改）；Runtime 控制协议 CONFIG_FETCH 应答
新增 `secrets` 字段（Runtime 侧兼容：缺失即视为无注入，fail-closed）；`ContextBudget.as_dict()` 新增
`media_tokens`/`media_token_capacity` 两个统计项。

## 8. 已知限制 / 后续

1. 视觉图片 token 估算按字节保守折算（未解析像素尺寸），对大尺寸低压缩比图片偏保守（宁可少注入）；
2. SSRF 校验存在 DNS rebinding TOCTOU 窗口，需网络层同时兜底；
3. `FA_MEDIA_ALLOW_PRIVATE_HOSTS` 是联调开关，生产部署必须留空（已在文档标注）；
4. B1 出站工具仍需单独集成卡合入 main（见 §5）。
