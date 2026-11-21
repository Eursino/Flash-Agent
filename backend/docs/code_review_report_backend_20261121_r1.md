# 代码审查报告 · FlashAgent 后端 · 测试R1修复批 + NFS加固批复审（R1）

- **任务**：`t_517bd2b9`（复审 `6edca1c` 之后的全部后端变更）
- **审查对象**：`/opt/data/projects/flash-agent/backend/flash-agent-backend` @ `20ab0bc`（工作树 clean，未 push）
- **范围**：24 个 commit（`6908053`…`20ab0bc`）中 `6edca1c..HEAD` 的全部后端差异
  - ① NFS 加固 + 上轮复审 MAJOR-01/MAJOR-02 等修复（`4ed732c`/`7c38a5b`/`19b3cc3`）
  - ② 测试 R1 六项缺陷修复（DEF-005/001/002/003/006/004，`6c5b2ec`…`f06633b`）
  - ③ 企微 Runtime 接线（DEF-008，`199a9b8`…`07eb297`）与 R2 前置证据（`20ab0bc`）
- **审查人**：backend_reviewer（唯一 worker，串行）
- **审查时间**：2026-11-21T07:20Z ~ 08:35Z
- **结论**：**approved = false** —— 0 BLOCKER / **3 MAJOR** / 8 MINOR / 4 INFO。
  六项缺陷修复与加固批**逐项核销通过**（全部由本报告作者独立复跑，不采信自报）：
  DEF-005 12 并发写 503=0/locked=0；DEF-001/002 回滚后 Runtime 落盘=目标版本 body；DEF-003 坏配置不提升 last_good；
  DEF-006 及时终态；DEF-004 stage 同步；NFS 守卫各 URL 形式 fail-closed、容器内自查命令真实执行。
  判 `false` 的原因是**企微接线的三个新问题**（真实协议未对齐、多 Runtime 重复建连、通道数上限与生效配置不一致），
  它们不在六项缺陷范围内，但直接决定 DEF-008 能否在 R2 真实机器人测试中闭环。

> 本轮**只审查，未修改任何产品代码**；报告与复跑证据进入仓库 `docs/`（本地 commit，未 push）。
> 容器/镜像/临时目录用后即清（见 §7）。

---

## 0. 审查方法（独立验证，不采信自报）

| 手段 | 说明 |
|---|---|
| 静态审查 | 逐行读 `console/db/base.py`(723) `console/db/fsguard.py`(424) `console/services/config_service.py`(1161) `provider_health.py`(111) `test_service.py`(283) `runtime/channels/{manager,wecom,transports}.py`(554/505/139) `runtime/control_client.py`(847) `console/api/routes/resources.py`(792) `shared/protocols/channel_schema.py`(344) |
| 自建探针 | `probe_review_r1.py`（自写，不复用修复方脚本）：真实 HTTP API 发布/回滚/读取 + CONFIG_FETCH 处理函数 + Runtime `RuntimeStateStore` 落盘 + 心跳 + 测试中心 + 企微契约/RBAC |
| 复跑修复方探针 | `scripts/probes/probe_def005_concurrency.py`（12 并发，独立跑一次） |
| 真实进程 | `python -m console.db.fsguard` 15 种 URL 写法矩阵（真实 nfs4 / tmpfs） |
| 真实容器 | `fa-review-check:r1` + `docker cp` 本轮 fsguard，`docker exec` 三种自查写法（用后删容器） |
| 全量回归 | `.venv/bin/python -m pytest -o addopts="" -q`（junitxml 计数）与 `python -m tests.e2e.run_story`，输出重定向后读摘要 |
| 契约可复现 | `scripts/export_openapi.py` 重新导出 → 与 `docs/contracts/openapi.json`（项目级/仓库副本）**逐字节比对** |
| 环境事实 | 宿主 `/opt/data/projects`、`/opt/data/profiles` 为 **nfs4**；`/dev/shm` tmpfs；Python 3.13.5（venv）；容器 `/app` overlayfs |

---

## 1. DEF-005（P0）写闸并发失效 —— ✅ 核销

### 1.1 独立复跑（12 并发，14.2s）

```
$ .venv/bin/python scripts/probes/probe_def005_concurrency.py --out …/def005_review.json --seconds 14
{"elapsed": 14.2, "503_total": 0, "5xx_total": 0, "database_is_locked": 0,
 "ready_non_200": 0,
 "per_endpoint": {"tests": {"202": 713}, "providers": {"201": 90, "204": 90},
                  "secrets": {"201": 45, "204": 45}, "configs": {"200": 46, "201": 46},
                  "burst": {"201": 10}}}
```

- **503 `DB_BUSY` = 0**、5xx = 0、`database is locked` = 0（日志逐行计数）、`/ready` 44 次采样全 200（p50 17ms / max 198ms）。
- 同一脚本在修复前（`27b4fb6`）的对照值 30/30 由修复方留存（`docs/evidence/test_r1_fix/def005/`），本轮独立复跑只验证"修复后归零"。

### 1.2 写闸持有区间 = SQLite 写事务生命周期（代码核销）

| 检查点 | 结论 | 证据 |
|---|---|---|
| 子事务结束不放闸 | ✅ | `_release_write_gate()` 在 `force=False` 时先看 `session.in_transaction()`，为真则 `gate_release_deferred` 直接返回（`console/db/base.py:527-537`）；`after_transaction_end`/`after_soft_rollback` 统一走该函数（`:689-695`） |
| 根事务结束才放闸 | ✅ | `GatedSession.commit/rollback` 的 `finally` 调 `_release_write_gate`，此时 `in_transaction()` 已为假 → 真正 `release()`；`close()` 才 `force=True`（连接回池必然 rollback）（`:595-617`） |
| 重试 `BEGIN IMMEDIATE` 期间不放闸 | ✅ | `begin_immediate()` 重试分支设 `_GATE_RELEASE_SUPPRESS_KEY`，`session.rollback()` 只清 SQLAlchemy 空会话事务（`:660-667`）；失败才 `force=True` 释放后抛错（`:653-655`） |
| 重复释放/漏持有 | ✅ | 以 `session.info[_WRITE_GATE_KEY]` 做幂等；`RuntimeError` 兜底；会话销毁强制放闸 |
| 只读路径不取闸 | ✅ | `execute()` 仅 `INSERT/UPDATE/DELETE/REPLACE/CREATE/DROP/ALTER/VACUUM/REINDEX` 取闸（`:102-103, :579-584`）；探针期间 `/ready` 44/44 200 佐证读路径未被写闸阻塞 |
| 尽力路径不受预算配置影响 | ✅ | `try_begin_immediate` 显式 `timeout=0.25`，`_acquire_write_gate(timeout=...)` 分支完全不读 `FA_WRITE_GATE_TIMEOUT_MS`（`:469-474`） |

### 1.3 `busy_timeout` 后备策略边界（独立实测）

| `FA_SQLITE_BUSY_TIMEOUT_MS` | `sqlite_busy_timeout_ms()` |
|---|---|
| 未设置（写闸预算 6000） | **500** |
| `250` / `1000` | 250 / 1000（显式覆盖，夹在 50~60000） |
| `inf` / `nan` / `abc` / 空 | 500（回落默认，带 WARNING） |

| `FA_WRITE_GATE_TIMEOUT_MS` | `write_gate_timeout_ms()` |
|---|---|
| 未设置 | 6000 |
| `100` / `250` / `6000` / `600000` | 原值（100 下限、600000 上限） |
| `inf` / `1e999` / `nan` / `abc` / 空 | **6000（不再抛 `OverflowError`）** —— 上轮 MINOR-01 已修 |

**边界观察（MINOR-08）**：驱动忙等下限固定 250ms，而写闸预算可配到 100ms —— 预算 < 250ms 时，单次驱动层忙等会超过配置预算最多 150ms（且忙等不释放 GIL）。默认（6000/500）不受影响，属配置极端值的口径不一致。

---

## 2. DEF-001 / DEF-002 回滚内容与漂移 —— ✅ 核销

自建探针（真实 HTTP）：创建 runtime → 发布 v1（`max_model_calls=2`）→ 应用 v1 → 发布 v2 → 应用 v2 → 发布 v4（`http://127.0.0.1:9/v1` / `no-such-model`，`max_model_calls=9`）→ 应用 v4 → `POST /runtimes/{id}/config:rollback {target_version_id: v1}`。

| 观测点 | 结果 | 判定 |
|---|---|---|
| rollback HTTP | **202**，`from=v4`、`target=v1`、`target_version_no=1` | ✅ |
| `/state` desired / applied | desired=`v1`、applied=`v4` | ✅ 指针如实 |
| `/state` `reconcile.has_drift` | **true** | ✅（修复前 in_sync） |
| `/state` `reconcile.reconcile_status` | **pending** | ✅ |
| `/state` `desired_manifest.version_id` | v1 | ✅ |
| `/state` `desired_manifest.sha256` | `0b51acf0…91664` = **v1 body sha** | ✅（修复前是 v4 sha `68a68e28…`） |
| `/state` `reconcile.evaluated_sha256` | `0b51acf0…91664` | ✅ |
| `GET /config:effective` `body` | **与 v1 body 完全相等**（`provider.model=mock-small`、`max_model_calls=2`） | ✅（修复前是 v4 的 `no-such-model`/9） |
| `GET /config:effective` `sha256` | 与 v1 `body_sha256` 一致 | ✅ |
| CONFIG_FETCH（Runtime 拉取路径，`control.handlers._handle_config_fetch`） | `version_id=v1`、`sha256=v1`、`version_sha256=v1`、`body==v1` | ✅ |
| Runtime 落盘（`RuntimeStateStore.apply_config()` → `config.json`） | `applied.version_id=v1`、`applied.sha256=v1`、`applied.body==v1`、`provider.model=mock-small` | ✅ **Runtime 真实落盘内容=目标版本 body** |
| 分层解析锚点 | `layers` 中 runtime 层 = 指针版本 v1（global 层取最新已发布） | ✅ `runtime_layers(source="desired")` |
| 反向对照 | `promote_last_good` 在探测关闭（`FA_LAST_GOOD_PROBE=0`）时会把坏 v4 提为 last_good | ✅ 说明 §3 的拒绝来自探测本身 |

代码侧：`_pinned_version()` + `runtime_layers(source=desired|applied)` 把"锚版本"与"其余层最新已发布"分开；
`effective_config_detail` / `desired_manifest` / `reconcile_view` / drift 各用其源；指针模板不在命中范围时显式补层（`config_service.py:496-567, 610-691, 1036-1059`）。

---

## 3. DEF-003 坏配置固化 —— ✅ 核销

自建探针（真实本地 HTTP `/models` 返回 200 作为"可达 Provider"）：

| 步骤 | 观测 |
|---|---|
| 发布 v1（provider=`http://127.0.0.1:<mock>/v1`），心跳 `applied=v1,last_good=v1` | last_good **提升到 v1**（探测通过） |
| 发布 v4（provider=`http://127.0.0.1:9/v1`），心跳 `applied=v4,last_good=v4` | last_good **保持 v1**；`last_error_code=LAST_GOOD_PROBE_FAILED`；applied=v4（如实） |
| 对照：同一场景 `FA_LAST_GOOD_PROBE=0` | last_good **被提升为坏 v4** |

- 探测只探**目标版本真实 body**（`config_for_version` 复用指针锚定的分层），不是"最新已发布"（`config_service.py:894-911`）。
- 指针未变化不重复探测；TTL 60s 缓存（失败也缓存）。
- 探测失败只影响 last_good，不阻断 applied（符合"如实上报"）。

---

## 4. DEF-006 / DEF-004 状态机与计数 —— ✅ 核销

| 检查点 | 观测 | 判定 |
|---|---|---|
| 真实磁盘写入（`timeout_seconds=1`）→ 控制面 tick 兜底 | queued → **timed_out**，用时 **11.6s**（= timeout 1 + 宽限 10），`metrics.stage=timed_out`，`finished_at` 有值，`result.finish_reason=timeout` | ✅ 旧实现为 `2×timeout+10`=12s 起（L1 默认 10s 时为 30s） |
| `sweep_expired` 覆盖 queued 与 running | 代码：filter `status in TEST_OPEN`（`test_service.py:229`） | ✅ |
| ACK/结果落库失败的补偿 | `plane._pending_test_failures` + `_retry_pending_test_failures` 下一 tick 重试终态 | ✅（代码核销） |
| DEF-004 `metrics.stage` | 走 `apply_result`（`passed=True`）后：status=**succeeded**、stage=**succeeded**、`model_calls=1`、`finished_at` 有值 | ✅（修复前 stage 停留 running） |
| `_finish` 统一终态 | status/stage/result/finished_at 一处写入（`test_service.py:166-184`） | ✅ |
| `in_flight_tasks` | 终态后该 runtime 仍显示 1 —— 经查为**同 runtime 上一条 config_rollback Operation 仍 accepted**（等设备回执），非 test run 计数（`fleet.py:130-147,167`） | ✅ 口径正确（INFO：卡片未区分 operation/test） |

---

## 5. NFS 加固批（上轮 2 MAJOR + 5 MINOR 核销）—— ✅ 核销

### 5.1 MAJOR-02：`file:` URI 绕过（真实进程矩阵，15 种写法）

| 写法 | 探测/退出码 | 判定 |
|---|---|---|
| `sqlite:///<nfs>/var/x.db` | NFS → **exit 1** | ✅ |
| `sqlite:///file:<nfs>/var/x.db?uri=true` | **NFS → exit 1**（探测真实目录，不再探 CWD） | ✅ **绕过已关闭** |
| `sqlite:///file:///dev/shm/x.db` | tmpfs → exit 0 | ✅ |
| `sqlite:///file://remote/x.db?uri=true` | authority 非法 → **exit 1** | ✅ |
| `sqlite:///./var/x.db`（CWD 在 NFS） | 按 CWD 解析 → **exit 1** | ✅ |
| `sqlite://` / `sqlite:///:memory:` / `file::memory:?cache=shared&uri=true` / `?mode=memory&uri=true` | SKIP + "内存库豁免" → exit 0 | ✅ 显式豁免并打印原因 |
| `sqlite+pysqlite:////dev/shm/x.db` | tmpfs → exit 0 | ✅ |
| `postgresql://…` / 空串 / `sqlite:///%zz` | **exit 1**（fail-closed） | ✅ 上轮 I-01 已修 |

### 5.2 MAJOR-01：升级前自查命令（真实容器）

容器 `fa-rv2-check`（`fa-review-check:r1` + `docker cp` 本轮 `fsguard.py`），`FA_DATABASE_URL=sqlite:////data/flash_agent_console.db`：

```
# A 旧写法（宿主机展开）
[fsguard] 校验 URL=<空>
[fsguard] ERROR FA_DATABASE_URL 为空，… 拒绝启动（fail-closed）…   EXIT=1
# B 新写法（容器内展开，文档 §4.2/§2.5.1）
[fsguard] 校验 URL=sqlite:////data/flash_agent_console.db
[fsguard] OK 热库路径=/data 文件系统=overlayfs (f_type=0x794c7630)    EXIT=0
# C 写死路径
[fsguard] OK … overlayfs                                             EXIT=0
```

- 旧写法从"SKIP + exit 0"变为"ERROR + exit 1"：即使有人照抄旧命令也当场失败（代码侧兜底）。
- 文档已写明三种写法对照（✅/✅/❌）与判读表"OK 通过 / SKIP 未通过 / ERROR 未通过"、以及"自查真的执行了"三条硬指标（`docs/deployment/02_console.md §4.2`、`08_operations.md §2.5.1`）。
- 项目级 vs 仓库副本 `diff -r docs/deployment` → **无差异**。

### 5.3 其余 MINOR/INFO

`inf/1e999 → 6000`（实测，不抛错）；`c_ulong` 无符号读取；非 Linux fail-closed；`FA_DB_FS_GUARD_ENABLED` 空/非法值按开启（`field_validator(mode="before")`）；`migrate_and_bootstrap.py` 迁移前守卫（exit 2）；OCFS2 入拒绝清单；NCP 魔数补齐 —— 与修复日志一致，代码逐条核对通过。

---

## 6. 企微 Runtime 接线（DEF-008）—— 接线核销通过，但暴露 3 个 MAJOR

### 6.1 已核销项（独立验证）

| 验收点 | 观测 | 判定 |
|---|---|---|
| channels 进生效配置 | `GET /config:effective` 的 `body.channels` 含已登记通道；键集合 `{id,name,channel_type,enabled,settings,secret_ref,secret_ref_name}`；**无密钥明文**（探针内 secret 值 `rv2-plaintext-secret-value` 在 body/settings/响应中均未出现） | ✅ |
| 覆盖/剔除语义 | 有登记 → 覆盖模板残留；无登记 → 显式 `pop("channels")`（`config_service.py:610-619`） | ✅ |
| 契约权威声明 | `GET /channels/settings-schema` → wecom **15 键**；`reconnect_max_seconds` min 1/max **30**、默认 30；`app_id/agent_id` `deprecated=true`；`unknown_key_behavior` 明确 | ✅ |
| OpenAPI 定稿质量 | 重新导出 openapi.json → 与项目级/仓库副本 **逐字节一致**（79 paths，5 个通道端点 + operation 级 `x-channel-settings-extension`） | ✅ 前端可据此对齐 |
| 未知键行为 | `allow_from/max_message_length/mention_required/retry_max/session_isolation` → **400 `INVALID_CHANNEL_SETTING`**，message 列全 5 键 | ✅（DEF-009 后端侧闭环） |
| 边界 | `reconnect_max_seconds=31` → 400（POST/PATCH 均拒）；`heartbeat_seconds=1` → 400；`long_connection_url=http://…` → 400；`outbound_url=http://169.254.169.254/…` → 400 | ✅ |
| secret 纪律 | 创建通道 `secret_configured=true`，响应无明文；`secret_env` 只出现"环境变量名" | ✅ |
| Runtime 能力/调度 | `control_client` 声明 `wecom_ws`+`channels`；`service.py` 启动时 `channel_manager.apply_config(effective)`；配置应用成功后按设置指纹增/改/删；`CHANNEL_COMMAND` 同步执行后 ACK（真实结果） | ✅ 代码核销 |
| 出站/测试端点 | `status/connect/test/send` 四端点：未在线 503、命令失败 502、超时 504，`ChannelCommandOut` 允许扩展字段 | ✅ |
| mock_wecom 集成 | 仓库内真实 WebSocket 服务（连接/心跳/重连/去重/入站→Runner→分段/写审批/出站两形态/凭据缺失），全量 pytest 覆盖 | ✅ |
| **未用真实凭据** | 仓库/证据中无 `ww[0-9a-f]{16}`、无 `FA_WECOM_BOT_SECRET=` 值；`docs/evidence/test_r2_wecom` 明确"部署前禁止真实连线"；本环境无 `FA_WECOM_*` 注入 | ✅ 纪律遵守 |

### 6.2 新发现问题（判 false 的原因）

#### MAJOR-01 · 长连接传输层是"Mock 自洽协议"，未与真实企微机器人协议对齐

`runtime/channels/transports.py` + `wecom.py` 的帧格式为自定义 JSON：`hello` / `{"type":"message","msg_id","user_id","text"…}` / `{"type":"ack"}` / `{"type":"ping"}`；
鉴权为 `Authorization: Bearer <secret>`。这套协议与仓库内 `mocks/mock_wecom.py` 完全一致，因此集成测试全绿。
但真实企微智能机器人长连接是**订阅式**协议（connect 后发 `aibot_subscribe`（bot_id+secret）→ 回调 `aibot_msg_callback`（消息体嵌套在 `body`）→ 回包需带原 `req_id`），
端点也是专用 ws 网关；`docs/deployment/07_config_secrets.md §4.2` 里"实测 201"的示例甚至用的是 `https://qyapi.weixin.qq.com/cgi-bin/websocket`（**当前契约会 400**，见 MINOR-02）。

- **影响**：DEF-008 在"库级+配置下发+运行时调度+控制面端点"层面已闭环，但**真实机器人连线大概率不通**；R2 真实端到端（人类配合）会直接失败。
- **性质**：修复日志 §2.4 与 R2 证据（`docs/evidence/test_r2_wecom/README.md`）已明确"真实 SDK 验证留到部署后测试阶段"，属**已知延后项**；
  但需求 WC-001 要求"使用与企业微信实际 SDK 匹配的协议"，因此不能据此判定 DEF-008 生产闭环。
- **建议**：R2 前按真实协议补一个 `WeComBotTransport`（subscribe/heartbeat/callback/respond + req_id 关联 + 消息体映射），
  并把 `mocks/mock_wecom.py` 改成该协议的协议级 mock（现在的 mock 是自定义协议，无法证伪）。

#### MAJOR-02 · channels 是全局资源，多 Runtime 会重复建连

`config_service.channels_section()` 取 `select(Channel)` **全表**（不按 runtime 过滤），`Channel` 表也没有 `runtime_id`/scope 字段
（`console/db/models.py:420-438`）；每个 Runtime 的 `ChannelManager.apply_config()` 会把**所有** wecom 通道实例化并建长连接。

- **影响**：单 Runtime（当前部署）无问题；一旦上第二个 Runtime（灰度/分组是已支持拓扑），两台会用同一 bot_id 同时建连 →
  企微侧互踢 → 无限重连风暴（退避上限 30s，仍会持续抖动），消息可能重复/丢失。
- **建议**：给 Channel 增加 runtime 归属（或复用 `RuntimeGroup`），`channels_section(db, runtime_id)` 只下发命中项；
  在能力/readiness 上补"同一 bot_id 只允许一个 Runtime 建连"的约束。

#### MAJOR-03 · 通道数量无写入侧上限，第 17 个通道会让配置下发整体 409

生效配置 schema `channels.maxItems = 16`（`shared/protocols/config_schema.py:82-84`），但 `create_channel` 没有任何数量限制。
实测：连续创建 **17 个**通道全部 **201**；随后 `validate_effective_config()` →

```
valid=false, errors=["channels: [...17 条...] is too long"]
```

`CONFIG_FETCH` 在 `validate_effective_config` 失败时抛 **409 `CONFIG_INVALID`**（`console/handlers.py:222-227`）→
该 Runtime 的所有配置应用/回滚全部被卡住，直到删掉通道为止。

- **建议**：`create_channel` 里按 `channel_type` 或总数做 400 拒绝（与 schema 同源常量），或把 `maxItems` 提到运营上限并同步文档。

---

## 7. 全量回归（本报告作者亲自复跑）

| 项 | 命令 | 结果 | 留存 |
|---|---|---|---|
| 全量 pytest | `.venv/bin/python -m pytest -o addopts="" -q --junitxml=…` | **515 passed, 1 skipped, 0 failed**（516 collected，350.12s，EXIT=0） | `pytest_full.log`（本轮） |
| E2E | `.venv/bin/python -m tests.e2e.run_story` | **44 `[PASS]` / 0 `[FAIL]` / `RESULT: PASS` / EXIT=0** | `e2e_review.log`（本轮） |
| DEF-005 专项 | `scripts/probes/probe_def005_concurrency.py` | 503=0 / locked=0 / 5xx=0 / `/ready` 44/44 200；713 派发全 202 | `def005_review.json` |
| 契约 | `scripts/export_openapi.py` → `cmp` | 与 `docs/contracts/openapi.json`（项目级+仓库）**逐字节一致** | — |
| 攻击探针抽查 | 未认证 `GET /channels`、`/channels/settings-schema` → **401**；viewer `GET /channels` → 200、`POST /channels` → **403**、`POST /channels/{id}/send` → **403**；密钥明文扫描（响应/生效配置/日志）→ 未命中；`169.254.169.254` 出站 → 400 | 通过 | `probe_review_r1.json` |

---

## 8. 新发现问题清单（分级）

### MAJOR（3）
| ID | 问题 | 位置 | 影响 |
|---|---|---|---|
| MAJOR-01 | 长连接是 Mock 自洽协议，未对齐真实企微机器人协议 | `runtime/channels/transports.py`、`wecom.py`、`mocks/mock_wecom.py` | R2 真实连线大概率失败；DEF-008 不能判定生产闭环 |
| MAJOR-02 | channels 全局下发，多 Runtime 重复建连同一 bot | `config_service.channels_section()`、`models.Channel`、`manager.apply_config()` | 多 Runtime 拓扑下互相踢线/重连风暴；消息重复或丢失 |
| MAJOR-03 | 通道数无写入侧上限 vs 生效配置 `maxItems=16` | `resource_service.create_channel` + `config_schema` | 第 17 个通道 → `CONFIG_FETCH 409 CONFIG_INVALID`，配置下发整体阻塞 |

### MINOR（8）
| ID | 问题 | 证据/位置 |
|---|---|---|
| MINOR-01 | NaN 数值设置被契约放行 → `settings_json` 写入 `NaN` → SQLite `json_valid=0` 触发 CHECK → **500「数据库错误」**（应 400） | 实测 `heartbeat_seconds="nan"` → 500；`_coerce_number`/`_check_range` 未拒绝 NaN（`channel_schema.py:262-279`） |
| MINOR-02 | 部署文档"实测 201"示例的 `long_connection_url=https://qyapi.weixin.qq.com/…` 按现行契约**必 400**（只允许 ws/wss） | `docs/deployment/07_config_secrets.md §4.2`；实测 `normalize_channel_settings` → `INVALID_CHANNEL_SETTING: long_connection_url 必须是 ws(s) URL` |
| MINOR-03 | `WeComChannel.approve()` 无原子 claim：两次并发 approve 可在 `await runner()` 期间都通过 `executed=False` 检查 → **重复执行业务写** | `wecom.py:360-392`（decide 与 mark_executed 之间有 await） |
| MINOR-04 | last_good 主动探测在**写事务内**做网络 I/O（默认 1500ms，`FA_LAST_GOOD_PROBE_TIMEOUT_MS` 可到 10s），持写闸期间阻塞全部写；不同 provider 签名时串行放大 | `config_service.promote_last_good` → `provider_health.probe_provider`；心跳走 GatedSession 写事务 |
| MINOR-05 | 通道默认值双源：契约 `channel_settings_defaults()` 与 Runtime `WeComConfig.from_settings()` 各自硬编码默认值 | `channel_schema.py:109-177` vs `wecom.py:80-101`（契约漂移风险） |
| MINOR-06 | `wecom_ws`/`channels` 能力无条件声明（即使 `channel_manager` 未注入），Console readiness 的 `CAPABILITY_WECOM_MISSING` 因此永远不触发 | `control_client.py` 默认 capabilities；`service.py` 注入点可为 None |
| MINOR-07 | 成功重连后 `connection.last_error` 不清零 → `/channels/{id}/status` 可能长期显示陈旧错误 | `wecom.py:444-453`（connect 成功未清 last_error） |
| MINOR-08 | 驱动忙等下限 250ms > 写闸预算下限 100ms：预算 < 250ms 时单次忙等超出预算最多 150ms（且不释放 GIL） | `sqlite_busy_timeout_ms()` = `max(250, min(budget,500))` vs `MIN_WRITE_GATE_TIMEOUT_MS=100` |

### INFO（4）
| ID | 说明 |
|---|---|
| INFO-01 | 复审探针在 app 连接池会话上观察到读一致性异常：`Session.get(TestRun, id)` 返回 None 而同一会话 `query().count()`=1（SQL 与参数均正确、行确实存在）；`GET /state` 偶发落后于刚写入的心跳。独立引擎与 HTTP 主路径正常，非本轮改动引入，建议专项排查连接池/快照一致性 |
| INFO-02 | Provider 探测把 4xx（含 404）视为"可达"，`last_good` 仍可能放过"端点可达但模型/路径错"的版本（探测只证明 TCP/HTTP 层） |
| INFO-03 | 写请求的 `db.commit()` 在依赖收尾执行（响应发出后）；实测创建后 ~10ms 内可见，但若 commit 失败客户端已收到 2xx（既有架构，非本轮引入） |
| INFO-04 | 企微 `allowed_users/allowed_groups` 默认为空 = 不限制用户/群；写任务默认 `write_approval_required=true` 兜底（安全默认可接受，建议文档明示） |

---

## 9. 纪律与清理

- 只审查：`git status` 仅包含本报告 commit；**未改产品代码、未 push**。
- 容器：`fa-rv2-check` 用后 `docker rm -f`，`docker ps -a | grep fa-rv2` = 0；未新建镜像。
- 临时目录：`/dev/shm` 下探针 DB/状态目录用后删除；仓库 `var/` 未被写入（openapi 导出定向到 `/dev/shm`，E2E artifacts 已 `git checkout` 还原）。
- 真实企微：**未建立任何真实连接、未使用真实凭据**；R2 证据目录仍为"部署前只读探测"。

---

## 10. 结论

```
approved        = false
blocking_issues = 0     （六项缺陷修复 + 加固批全部核销，无回归）
major_issues    = 3     （MAJOR-01 真实协议未对齐 / MAJOR-02 多 Runtime 重复建连 / MAJOR-03 通道数上限）
minor_issues    = 8
info_issues     = 4
security_issues = 0     （越权/密钥泄漏/SSRF 抽查通过；无硬编码凭据）
```

**为什么不是 true**：本轮的两个交付物（测试 R1 六项缺陷修复、NFS 加固批修复）质量达标，可放行进入部署/R2；
但同一批里的 **DEF-008 企微接线**在 mock 层闭环、在真实协议层未取证，且暴露出"多 Runtime 重复建连"与"通道数使配置下发整体失败"两个设计缺口。
若不先修 MAJOR-01/02，R2 的真实机器人测试与后续多 Runtime 灰度都会卡住；MAJOR-03 是一条低成本必堵的运营坑。

**放行建议**：
1. 允许**当前单 Runtime 部署**继续走部署流程（R2 的阻塞点是部署与真实协议，不是这六个缺陷）。
2. R2 前至少完成：MAJOR-01（真实协议 transport + 协议级 mock）、MAJOR-03（通道数写入侧拒绝）。
3. MAJOR-02 与 MINOR-01/02/03 排期在下一轮修复；MINOR-04~08 可与性能/可观测性优化合并。
