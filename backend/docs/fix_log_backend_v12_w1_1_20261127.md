# 工程日志：v1.2 W1-1（F2 `http_policy` SSRF guard + `http_request` 读工具）

- **卡片**：`t_8a4359a1`；**日期**：2026-11-27（UTC）
- **分支**：`v1.2/w1-1-http-tool`（基线 `main@b1a0828`）；**代码 commit** `b403321`；证据 commit 见证据包
- **证据包**：`docs/evidence/v12_w1_1/README.md`
- **纪律**：只 `git add --` 本卡路径；未 push、未改 main、未触碰前端

## 1. 时间线

| 时间（UTC） | 动作 | 结果 |
|---|---|---|
| 09:0x | 读卡 + 设计 `02_http_tool.md`（§4/§5/§12.2）+ `00_index.md` D2/D3 + `03_rollout_and_tasks.md` W1 拆解 | 确认本卡边界：只做 guard + 读工具；注册/预算在 W1-2、Schema/能力门控 W1-3、审计 W1-4 |
| 09:0x | 取证基线：`main@b1a0828` 干净（仅 `.worktrees/`、`var/` 未跟踪） | 建分支 `v1.2/w1-1-http-tool` |
| 09:1x | 读既有实现：`runtime/local_tools.py`、`local_exec.py`、`console/services/url_policy.py`、`shared/protocols/urls.py`、nanobot `security/network.py` | 确认 Console 口径**放行内网**、不能复用；确认 nanobot 拦截表 11 项 |
| 09:1x | 探测环境：httpx 0.28.1 / httpcore 1.0.9；`httpcore` 支持 `extensions["sni_hostname"]` | 决定用 sni_hostname + URL host 改写做 DNS 固定（不碰 httpx 私有属性） |
| 09:2x | 写 `runtime/http_policy.py` | 702 行；纯函数 + `PolicyDecision` |
| 09:3x | 写 `runtime/http_tool.py` | 466 行；`PinnedIPTransport` + 手动重定向 + 截断 |
| 09:3x | 写两个用例文件（118 + 57 = 175 例） | 首轮 3 红：`Host` 头拼成 `host:None`（httpx 默认端口返回 `None`）、`"get "` 归一后合法（改测 `TRACE`）→ 修完 175 绿 |
| 09:4x | commit `b403321`（只 add 本卡 4 个文件） | 检查点落盘 |
| 09:5x | 基线红：`b1a0828` worktree 里模块不存在（2 collection errors）→ 再用「朴素实现」变体跑 | 朴素变体 **62 failed / 113 passed** |
| 09:5x | 三个变异逐个实跑并回滚 | ①删 10/8 → 5 failed；②`follow_redirects=True` → 6 failed；③去截断 → 1 failed |
| 10:0x | 真实外网冒烟（`https://example.com` / `httpbin.org` 两跳重定向 / 元数据 / 环回） | 200 + 重定向链正确 + 拦截码正确 |
| 10:0x | 静态检查：venv 未装 ruff（`No module named ruff`），改用 `py_compile` 全量编译 + 逐行 ≤110 字符（仓库 `[tool.ruff] line-length = 110`）检查 | 4 个文件 0 处超长、编译通过 |
| 10:0x | PG 全量矩阵（独立 worktree @ `b403321`） | **1757 tests / 0 failures / 9 skipped（909.24s）** |
| 10:1x | 证据包 + 复跑脚本（4 种模式实跑验证）+ 凭据扫描 | `verdict=NONE` |

## 2. 关键实现决策

1. **DNS 固定用 `sni_hostname`，不改 httpx 私有属性。** `PinnedIPTransport` 把请求 URL 的 host 改成
   已校验 IP，同时补回原始 `Host` 头并写 `extensions["sni_hostname"]`；httpcore 的 `start_tls`
   用该值做 SNI 与证书校验（`httpcore/_async/connection.py:107,151`）。这样不依赖 `httpx.AsyncHTTPTransport._pool`
   这类私有实现，升级 httpx 不会静默失去 pinning（真断了会直接连不上/证书失败）。
2. **`trust_env=False` 是安全要求而不是洁癖。** 环境代理会让「拨号目标」变成代理，pinning 名存实亡；
   客户端与 transport 都关掉。
3. **总超时用 `asyncio.timeout` 而不是只靠 httpx per-op timeout。** 慢速滴流会把每次读超时重置，
   没有整体 deadline 时 run 会被拖住（§12.2 第 6 条）。
4. **`allowed_hosts` 的「已配置」是独立标记。** 初版 `_host_patterns` 会把非法项 `*` 丢掉，
   `["*"]` 变成空列表 = 公网任意 —— 典型的 fail-open。现在 `allowed_hosts_defined` 记录「管理员配过」，
   非法项清空后是「全拒」；用例 `test_configured_but_all_invalid_allowlist_fails_closed` 守这条。
5. **编码混淆在字面量阶段就归一。** `parse_literal_ip` 用 `socket.inet_aton`（与 libc `getaddrinfo`
   同源）解析 `2130706433` / `0x7f.0.0.1` / `0177.0.0.1` / `127.1`，避免「Python 不认识、连接器认识」。
6. **重定向体不读。** 命中 3xx + `Location` 时直接返回，不拉 body（顺带堵住「302 → 超大响应」）。
7. **结果 URL 与 `Set-Cookie` 一律打码**（`redact_url` / `***`），日志只留 `sha256[:16]` 指纹。

## 3. 与设计文档的偏差（详见证据包 §6）

- §5.1「Content-Length 超限直接拒」 vs §12.2 第 5 条「10 MB → 只读 256 KiB + `truncated=true`」**冲突**：
  按验收条款实现截断，`HTTP_TOO_LARGE` 保留给写工具/将来的流式拒绝。
- §8「每 handler 复用一个进程级 `httpx.AsyncClient`」：pinning 的 IP 集合是**每目标**的，进程级 client
  需要主机→IP 映射表且跨请求会串（同进程多 Runtime），故改为每跳构造；连接复用留 W1-2 评估。
- 新增 `HTTP_INVALID_METHOD` / `HTTP_INVALID_ARGUMENT` 两个参数级错误码（§11 只有业务码），
  §11 的码全部保留。
- 未实现预算（W1-2）、未接入 `_local_tools`（W1-2）、未加配置 Schema（W1-3）、未加 `TOOL_AUDIT`（W1-4）。

## 4. 交给后续卡的东西

| 后续卡 | 本卡已就位的内容 | 需要它做的 |
|---|---|---|
| W1-2 | `make_http_request_handler(config_provider, resolver=None, transport_factory=None)`；`PARAMETERS`/`DESCRIPTION`/`TOOL_NAME`；`HttpPolicyConfig.from_config` 已能读 `tools.http_request` | 用 `LocalTool(name=TOOL_NAME, handler=..., read_only=True, risk_level="read_only", enabled_for=...)` 包一层并接入 `runtime/service.py::_local_tools`；写工具复用 `PinnedIPTransport` 与 `validate_request_headers`；预算/并发/效果账本 |
| W1-3 | 策略读取对**缺失键完全兼容**（默认公网 + 强制 SSRF + 端口 80/443） | `tools.http_request` Schema（值域与 `HttpPolicyConfig` 的夹紧一致：1..30 / 1024..262144 / 0..3 / 1..16） |
| W1-4 | `sensitive_header_fingerprints` / `hash_secret` / `redact_url` 出口已统一 | `TOOL_AUDIT` 信封 + Console `record_audit(before=NO_PRIOR_VALUE, after=…)` + 本地 JSONL |
| W1-5（审查） | 变异/朴素基线证据可一键复跑（`scripts/replay.sh`） | 重点复核：`allowed_hosts` fail-open 边界、重定向跨 origin 剥离、`sni_hostname` 依赖（httpx 升级） |

## 5. 未决/风险

- **httpx 升级**：`sni_hostname` 是 httpcore 的扩展点（1.0.9 已确认）。若将来 httpcore 移除该扩展，
  行为是「TLS 用 IP 做 SNI 与证书校验 → 直接失败」而不是静默放行（fail-closed），但会让工具不可用；
  已在 `PinnedIPTransport` 的 docstring 写明依赖点。
- **每跳新建 client**：重定向链上每次都会新建 TCP/TLS 连接（当前 ≤4 跳，可接受）。W1-2 若引入
  连接复用，必须保证 pinning 的主机→IP 映射不跨调用泄漏。
- **`HTTP_TOO_LARGE` 目前未被触发**：按验收条款「截断优先」，该码只在写工具/流式拒绝时使用。
