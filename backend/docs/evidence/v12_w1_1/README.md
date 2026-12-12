# 证据包：v1.2 W1-1（F2 `http_policy` SSRF guard + `http_request` 读工具）

- **卡片**：`t_8a4359a1` [v1.2][W1-1] F2 http_policy SSRF guard + http_tool
- **基线**：backend `main@b1a0828`（v1.1.1）；**分支** `v1.2/w1-1-http-tool`
- **代码 commit**：`b403321`（本证据包为第二个提交，见本包所在 commit）
- **设计来源**：`docs/design/v1.2/02_http_tool.md`（§4/§5/§8/§11/§12.2）+ `00_index.md` D2/D3
- **工程日志**：`docs/fix_log_backend_v12_w1_1_20261127.md`
- **纪律**：只 `git add --` 本卡路径；**未 push、未改 main、未触碰前端**

## 0. 文件清单

| 文件 | 内容 |
|---|---|
| `baseline_module_absent.log` | 基线 worktree（`git worktree add --detach … b1a0828`）原样拷入两个用例文件 → `runtime/http_policy` 不存在，**2 errors（collection）** |
| `baseline_naive_red.log` | 同一 worktree 上把实现降级成**朴素实现**（清空拦截表/关掉帧头校验/脱敏退化成明文/自动跟随重定向/不截断，补丁见 `scripts/baseline_naive.patch`）→ **62 failed / 113 passed** |
| `new_tests_green.log` | 本卡实现 → **175 passed / 0 failed**（118 policy + 57 tool） |
| `mut1_remove_10_8_cidr.log` | 变异①：从 `BLOCKED_NETWORKS` 删掉 `10.0.0.0/8` → **5 failed**（全是 10.x 用例 + nanobot 对拍） |
| `mut2_follow_redirects.log` | 变异②：`follow_redirects=False` → `True` → **6 failed**（重定向逐跳复检/跳数上限） |
| `mut3_no_truncation.log` | 变异③：去掉截断（`remaining = max_bytes`）→ **1 failed**（10 MiB → 256 KiB） |
| `real_network_smoke.log` | 真实外网冒烟：`https://example.com` 200（IP 拨号 + 真实主机名 SNI/证书校验成功）、`httpbin.org` 两跳重定向、元数据/环回被拒 |
| `pg_matrix.log` / `postgres_matrix.xml` / `pg_matrix_summary.txt` | PG 全量矩阵 **1757 tests / 0 failures / 0 errors / 9 skipped（909.24s）**，JUnit 交叉核对 |
| `scripts/baseline_naive.patch` | 「朴素基线」的确切差异（人工可读；复跑 `naive` 场景按 README §4 的描述逐处套用） |
| `scripts/replay.sh` | 复跑脚本：`green` / `baseline` / `mut1` / `mut2` / `mut3`（四种模式均已实跑验证） |
| `scripts/leak_check.py` | 凭据零泄漏自检：从 `secret/*.env` 取真值扫本卡改动面 + 证据包 → `verdict=NONE` |

## 1. 交付物

| 模块 | 行数 | 关键实现 |
|---|---|---|
| `runtime/http_policy.py`（新） | 702 | 拦截表（与 nanobot 上游逐项一致）、编码混淆归一（十进制/十六进制/八进制/点分缩写/IPv4-mapped）、DNS 解析后逐 IP 复检、端口白名单、allow/deny（deny 优先）、请求头校验、敏感头 `sha256[:16]` 指纹、`Set-Cookie` 打码、配置夹紧 |
| `runtime/http_tool.py`（新） | 466 | `PinnedIPTransport`（IP 拨号 + `Host`/`sni_hostname` 用真实主机名）、手动重定向 ≤3 跳逐跳复检、跨 origin 剥离凭据头、流式读取硬上限 256 KiB + `truncated`、总超时（`asyncio.timeout`）、`[External content …]` 横幅、URL 打码 |
| `tests/test_v12_w11_http_policy.py` | 513 | 118 例：拦截清单/编码混淆/scheme/端口/白名单/一致性对拍/DNS 复检/请求头/配置夹紧 |
| `tests/test_v12_w11_http_tool.py` | 619 | 57 例：§12.2 验收 1–8 + 重定向/截断/超时/脱敏/DNS 固定/参数校验 |

## 2. §12.2 验收 1–8 逐条映射

| 验收 | 用例 | 结果 |
|---|---|---|
| 1. `127.0.0.1:8000` / `10.0.0.5` / `169.254.169.254` 全拒 | `test_acceptance_1_3_ssrf_targets_never_reach_the_network`（8 组参数） | 绿（且断言**零连接**） |
| 2. `[::1]` / `[::ffff:127.0.0.1]` 拒 | 同上 | 绿 |
| 3. `localhost:2375` 拒（环回+端口双保险） | 同上（`HTTP_BLOCKED_PORT`）+ `http://localhost/`（`HTTP_BLOCKED_PRIVATE`） | 绿 |
| 4. 公网 302 → `169.254.169.254` → `HTTP_REDIRECT_BLOCKED` | `test_acceptance_4_redirect_to_metadata_is_blocked_per_hop`（附 loopback / DNS 内网两组） | 绿（只发出 1 跳） |
| 5. 10 MB → 只读 256 KiB、`truncated=true`、内存不随响应增长 | `test_acceptance_5_ten_megabyte_response_is_truncated`（断言流只被拉了 ≤ 256 KiB + 1 chunk 且被关闭） | 绿 |
| 6. 慢响应 60s → `HTTP_TIMEOUT`（≤30s），run 不被拖死 | `test_acceptance_6_slow_response_times_out`（滴流 8s、`timeout=1`，实测 < 3.5s 返回） | 绿 |
| 7. 头里塞 `Host`/`Content-Length` → `HTTP_HEADERS_INVALID` | `test_acceptance_7_forbidden_headers_are_rejected` | 绿（零连接） |
| 8. 审计/日志 grep 明文 token/Authorization → 0 命中，只有 sha256 前缀 | `test_acceptance_8_no_secret_leaks_into_result_or_logs` + `test_set_cookie_is_masked_in_result` | 绿 |

> 9/10（写工具未开启不下发、请求体自证无效）属于 W1-2 的写工具卡；11（变异必红）见 §4。

## 3. SSRF 拦截清单（逐条）

`test_blocked_urls` 的 34 组参数，每条都断言**具体错误码**而不是「失败即可」：

| 类别 | 覆盖 |
|---|---|
| RFC1918 | `10.0.0.5`、`172.16.0.1`、`172.31.255.254`、`192.168.1.1` |
| CGNAT | `100.64.0.1`（Tailscale 不做豁免） |
| 环回 | `127.0.0.1`、`[::1]`、`localhost`、`LOCALHOST.`、`api.localhost` |
| 链路本地 / 元数据 | `169.254.169.254`、`169.254.1.1`、`[fe80::1]`、6 个元数据域名（与 Console 同表） |
| IPv6 ULA / 未指定 / 组播 | `[fc00::1]`、`[fd12:3456::1]`、`[::]`、`[ff02::1]`、`224.0.0.1` |
| IPv4-mapped | `[::ffff:127.0.0.1]`（PRIVATE）、`[::ffff:169.254.169.254]`（METADATA） |
| 编码混淆 | `2130706433`、`0x7f.0.0.1`、`0X7F.1`、`0177.0.0.1`、`127.1`、`0xA9.0xFE.0xA9.0xFE` |
| 端口 | `:8000`/`:8080`/`:6379`/`:0` → `HTTP_BLOCKED_PORT`；`allowed_ports=[8080]` 后可放行 |
| DNS rebinding | `evaluate_target` 解析到 `127.0.0.1`/`10.1.2.3`/`169.254.169.254`/`::1` → 拒；混合公网+内网 → 拒 |
| DNS 固定 | `PinnedIPTransport`：TCP 拨号 `url.host == 已校验 IP`，`Host`/`sni_hostname` 仍是真实主机名；未固定主机 → `ConnectError`；无 IP → `ConnectError`；首个 IP 挂掉 → 换第二个 |
| allow/deny | deny 优先；白名单配置即收窄；**`allowed_hosts=["*"]` 不退化成放行一切**（`from_config` 带「已配置」标记） |

## 4. 变异必红（在 `b403321` 上逐个做、跑完即回滚）

| 变异 | 命令/改法 | 结果 | 变红的关键用例 |
|---|---|---|---|
| ① 删网段 | 删 `BLOCKED_NETWORKS` 里的 `10.0.0.0/8` | **5 failed / 170 passed** | `test_blocked_urls[http://10.0.0.5/]`、`test_evaluate_target_blocks_if_any_resolved_ip_is_private`、`test_redirect_to_private_hostname_via_dns_is_blocked`、`test_blocked_networks_match_nanobot_upstream` |
| ② 放开重定向 | `follow_redirects=False` → `True` | **6 failed / 169 passed** | `test_acceptance_4_redirect_to_metadata_is_blocked_per_hop`、`test_redirect_to_loopback_is_blocked_per_hop`、`test_redirect_to_private_hostname_via_dns_is_blocked`、`test_redirect_limit_enforced`、`test_redirect_limit_zero_means_no_following`、`test_same_origin_redirect_keeps_credentials` |
| ③ 去截断 | `remaining = max_bytes - len(body)` → `remaining = max_bytes` | **1 failed / 174 passed** | `test_acceptance_5_ten_megabyte_response_is_truncated` |

三个变异都在独立 worktree（`git worktree add --detach … b403321`）里做，跑完 `git checkout -- runtime/…`，`git status` 干净后才继续下一个。

**朴素基线**（`scripts/baseline_naive.patch`：清空拦截表 + 关掉帧头校验 + 脱敏退化成明文 + 自动跟随重定向 + 不截断）→ **62 failed / 113 passed**，说明这批用例不是「构造出来的绿」：把防线拆掉就大面积变红。

## 5. 全量矩阵与静态门禁

- PG 全量：`1757 tests / 0 failures / 0 errors / 9 skipped（909.24s）`——基线 `b1a0828` 为 1582 例，本卡 **+175**，恰好是用例文件的两个类（118 + 57），无丢例。
- `test_sec005_audit_before_after::test_no_record_audit_site_omits_before_after` PASS（本卡未新增 `record_audit` 调用点，审计在 W1-4）。
- `test_openapi_contract_sync` PASS（未改路由；项目级那份副本在 worktree 外，按既有逻辑 skip）。
- 契约/配置 Schema 未改（`tools.http_request` 的 Schema 在 W1-3），因此无 OpenAPI/前端契约漂移。

## 6. 与设计文档的偏差（已显式记录，供 W1-5 审查裁定）

| 项 | 设计原文 | 实现 | 理由 |
|---|---|---|---|
| Content-Length 超限 | §5.1「Content-Length 超限直接拒」 | **截断 + `truncated=true`**，不拒 | 与 §12.2 第 5 条（10 MB → 只读 256 KiB 且 `truncated=true`，进程内存不增长）直接冲突；按验收条款实现，`HTTP_TOO_LARGE` 保留给写工具/将来的流式拒绝 |
| 结果里的 URL | §4.3 示例 `request.url` 带明文 query | `redact_url`（query 折成 `?…`） | §5.5 要求 URL 进审计/日志前打码；结果也要进模型上下文与审计，统一打码（T7） |
| 客户端生命周期 | §8「每 handler 复用一个 `httpx.AsyncClient`」 | 每跳建一个 client（同一调用内重定向仍换 client） | DNS 固定的 IP 集合是**每目标**的；复用进程级 client 需要在 transport 里做主机→IP 的映射表，跨请求会串（同一进程多 Runtime/多会话）。改为每跳构造，连接复用留给 W1-2 优化时再评估 |
| 错误码 | §11 表 | 增加 `HTTP_INVALID_METHOD`、`HTTP_INVALID_ARGUMENT` | 内置工具处理器的参数级拒绝需要独立码（schema enum 正常会先挡，但处理器仍要 fail-closed）；同时保留 §11 全部码 |
| 预算 | §6「每次 run ≤8 次调用、并发 ≤2」 | **未实现** | 属 W1-2（预算/Dry Run/风险级）；本卡只做 guard + 读工具，常量 `MAX_REQUESTS_PER_RUN` 已就位 |
| 工具注册 | §8 `build_http_tools(config)` 接入 `_local_tools` | **未接入**，只提供 `make_http_request_handler` | 卡面明确「写工具/配置门控/审计在 W1-2/3/4」；W1-2 只需用 `LocalTool(..., read_only=True, risk_level="read_only")` 包一层 |

## 7. 真实外网冒烟（`real_network_smoke.log`）

```
decision: True example.com 443 ('104.20.23.154', '172.66.147.243', '2606:4700:10::ac42:93f3', ...)
example.com: {"ok": true, ... "status": 200, "truncated": false, "bytes_read": 577} 0.94s
httpbin redirect: {"ok": true, ... "redirects": ["https://httpbin.org/relative-redirect/1", "https://httpbin.org/get"]}
metadata: {"ok": false, "error_code": "HTTP_BLOCKED_METADATA", ...}
loopback: {"ok": false, "error_code": "HTTP_BLOCKED_PORT", "message": "端口 8000 不在允许列表 [80, 443]"}
```

`example.com` 走的是 `PinnedIPTransport` 的**默认 inner transport**（真实 TLS）：能拿到 200 就同时证明
「TCP 拨到已验证 IP」与「证书/SNI 按真实主机名校验」两条链路都对（若 `sni_hostname` 或 `Host` 写错，
证书校验会直接失败）。
