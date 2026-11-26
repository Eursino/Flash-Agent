# FIX-J3-P1 根因与修复：企微入站「热加载后不处理」（实为计数/日志口径缺陷）

- 卡：`t_b2cb78e7`（[v1.1][FIX-J3-P1] 企微入站热加载回归根因+修复）
- 来源缺陷：`docs/test_report_v11_journey.md` §4 P1-1（旅程 J3-3 阻断项）
- 基线：`main@700b2cc`；修复分支：`v1.1/fix-j3-p1`
- 现场：测试服务器 `192.168.112.55`（Runtime `fa-runtime-r6a` / `r6-rt-a`、通道 `r6-wecom-mock`、Mock 网关 `fa-mock-wecom2:8092`）
- 结论：**tester 的假设（channels 变更按 hot_reload 下发但 worker 未重建）不成立**。入站一直有处理、有回包；被判成 P1 的三项证据分别来自「计数口径错」「日志装配缺」「mock 场景未选工具」。
- 凭据纪律：本文与证据只出现引用名/状态，不含口令、令牌、会话 cookie。

---

## 1. 结论（TL;DR）

| 现象（tester 实测） | 现场复验 | 真因 |
|---|---|---|
| `POST /__mock/push` 3 次后 `inbound_types={text:3}` 但 `inbound_handled=0` | **3 条消息都处理并逐条回包**（网关 `replies` 有 `v11j-text-001/002/003`） | `inbound_handled` 旧口径统计的是 `run_once()` 本轮**返回帧数**，健康长连接下恒 0（管理面缺陷，不是链路缺陷） |
| `docker logs fa-runtime-r6a` 除 `/health` 外无任何 wecom/aibot 行 | 运行时进程内确实打了 INFO 行，但被静默丢弃 | uvicorn 只配置自己的 logger，root 无 handler → `flashagent.*` 的 INFO 被 lastResort（WARNING、无格式）丢弃 |
| 「channels 变更按 hot_reload 下发但 worker 未重建」 | 07:17:00 / 07:18:57 两次 apply 都是 `hot_reload` 且**有效配置 sha 相同**（`e118792f…`，第二次无任何变化）；真实 channels 变更会被判 `component_restart` | 该窗口**没有** channels 变更被下发，worker 不重建是正确行为 |
| 期望「挂起审批 → 批准 → 执行 → 回执」未发生 | mock-llm 默认场景只回纯文本；设 `scenario=tool` 后同一条入站立即走完整审批链（终态 `executed=true`，回执已投递） | 旅程脚本没有选工具场景（测试编排缺口），与产品无关 |

---

## 2. 源码锚点

### 2.1 `inbound_handled` 旧口径（根因 A）

- 旧实现：`runtime/channels/manager.py` `_run()` 中 `record.inbound_handled += frames`，
  而 `frames = await connection.run_once()` 的返回值语义是「**本轮收发循环处理的帧数**」
  （`runtime/channels/wecom.py:1393` `return frames`）。
- `run_once()` 在连接存活时是「收到一帧 → `channel.handle()` → 回包 → 继续收」的
  **长循环**（`wecom.py:1346-1384`），只有断线/被踢才返回。因此健康长连接下
  `record.inbound_handled` 永远停在 0；断线时又一次性把整轮帧数加上去（重连后还会
  再叠加一次旧值），既不能实时反映处理量，也不是「消息数」。
- 运行时可观测字段真正按消息累计的是 `WeComLongConnection.processed`
  （`wecom.py:1383`，每条回调「handle + 回包」完成后 +1）。

### 2.2 日志装配缺失（根因 B）

- 容器启动方式：`deploy/Dockerfile.runtime` `CMD ["uvicorn", "runtime.service:app", …]`。
- uvicorn 的默认 `dictConfig` 只配置 `uvicorn` / `uvicorn.error` / `uvicorn.access`
  三个 logger；**root 没有 handler**。`logging.getLogger("flashagent.runtime.channels")`
  的 INFO 记录会传播到 root，被 `lastResort` handler 以 **WARNING 级别**丢弃；
  WARNING 记录虽然会出来，但不带时间/级别/logger 名（现场 console 日志里
  `PG 明文连接被逃生阀放行…` 这种裸行即为此）。
- 结果：`channel inbound msg_id=… type=text` / `channels reconciled generation=…`
  这些最关键的链路日志在容器日志里根本不存在。

### 2.3 变更分类口径（证伪 tester 假设）

- `shared/protocols/config_merge.py:33`：`_COMPONENT_RESTART_PREFIXES = ("provider.", "mcp.", "channels.", "channels")`；
  `classify_config_change()`（`:181-206`）对命中路径取最严格档 → **真实 channels 段变更
  一定判 `component_restart`**，不会以 `hot_reload` 下发。
- `console/services/config_service.py:2197` `classify_preview()`（R6-P2-2 修复）与
  `desired_manifest()`（`:1576`）都以「生效配置」为两侧口径（`applied_effective_body` vs
  `effective_config*`），不会凭空产生 `channels` 伪差异。
- 现场运行时 `/data/config.json.history`（`fa-runtime-r6a`）：
  - `2026-11-24T15:30:36Z` → `component_restart`，sha `974fdab4…`（**真实通道变更**，之后入站正常）
  - `2026-11-26T07:17:00Z` → `hot_reload`，sha `e118792f…`
  - `2026-11-26T07:18:57Z` → `hot_reload`，sha `e118792f…`（**与上一条相同 = 无变化**）
- 即：失败窗口内既没有 channels 变更，也没有「channels 变了却按 hot_reload 下发」。
- 即使判 `component_restart`，Runtime 也是**进程内重建组件**（`runtime/control_client.py`
  `_apply_desired()` 应用成功后调用 `channel_manager.apply_config(body)`），
  `ChannelManager.apply_config()`（`manager.py:190-233`）按「设置指纹」做增/改/删收敛 ——
  设置变了就停旧建新，设置没变就复用（这是设计要求，不是漏建）。

### 2.4 Node 重启限制（任务第 4 点）

- `POST /runtimes/{id}/operations {operation_type: restart}` 的拒绝来自
  `node/control_client.py:_precheck()`：`verify_labels` 默认 True
  （`FA_NODE_VERIFY_LABELS` 未设 → `"1"`，`control_client.py:74/87`），而
  `self.backend` 没有 `inspect`（`FA_NODE_DOCKER_API` 未配置 → `UnavailableBackend`，
  `node/backends.py:411-424`）→ 直接回 `COMMAND_REJECTED: 容器后端不支持归属 Label 校验`。
- 这是 **fail-closed 的安全设计**（C-02：绝不隐式回退 docker.sock / docker CLI），
  现场 `GET /ready` 亦如实显示 `docker_tls.detail="未配置容器执行后端（FA_NODE_DOCKER_API），容器动作会 503"`。
- 另外该 Node 的 `FA_NODE_RUNTIME_CONTAINER=fa-runtime-1`，本就不指向 `r6-rt-a`。

---

## 3. 修复

| 文件 | 改动 |
|---|---|
| `runtime/channels/manager.py` | `ChannelRuntime.inbound_handled` 语义改为「**已处理入站消息数**」：新增 `_sync_inbound_handled()` 从 `connection.processed` 取「连接累计值 vs 已记录值」的较大者；`_run()` 每轮同步一次、`_describe()` 快照时实时同步（长连接存活也能增长，重连后不重复计数/不清零）。 |
| `shared/logging_setup.py`（新增） | `configure_logging(component)`：仅在设置了 `FA_LOG_LEVEL`（镜像 ENV）时给 root 装 stderr handler（带 `%(asctime)s %(levelname)s %(name)s %(message)s`）并把 `flashagent` 命名空间提到目标级别；root 已有 handler（宿主注入/pytest）不重复安装；幂等；**测试/本地未设置 = no-op**。 |
| `runtime/service.py` / `console/main.py` / `node/service.py` | `create_app()` 入口调用 `configure_logging("<component>")`。 |
| `deploy/Dockerfile.runtime` / `Dockerfile.console` / `Dockerfile.node` | `ENV FA_LOG_LEVEL=INFO`。 |
| `deploy/docker-compose.yml` | runtime / node 服务补 `FA_LOG_LEVEL: ${FA_LOG_LEVEL:-INFO}`（console 原有）。 |
| `tests/test_fix_j3_p1_channel_hot_reload.py`（新增，8 例） | 计数口径 / hot_reload apply 后入站继续处理 / 通道设置变更重建 worker / channels→component_restart 分类锁 / 入站→审批→执行→回执全链 / 部署面日志级别 / 日志装配可见性与 no-op。 |

> 说明：本次**没有**把 channels 变更「改成 component_restart」——分类已经是这样；
> 也**没有**让 hot_reload 强制重建 worker——设置未变时复用是正确语义（外部可见行为
> 是「连接不断、消息继续处理」，本卡新增用例把这两点钉住）。

---

## 4. 回归与验证

### 4.1 用例基线红 / 修复绿

命令（同一份新用例，基线用 `main@700b2cc` 的 detached worktree + 主仓解释器）：

```bash
# 基线（worktree @ main）
cd .worktrees/j3p1-base && PYTHONPATH=$PWD <venv>/bin/python -m pytest -o addopts="" \
  tests/test_fix_j3_p1_channel_hot_reload.py -q
# 修复（分支 HEAD）
cd backend/flash-agent-backend && .venv/bin/python -m pytest -o addopts="" \
  tests/test_fix_j3_p1_channel_hot_reload.py -q
```

| 目标 | 基线 `700b2cc` | 修复分支 |
|---|---|---|
| `tests/test_fix_j3_p1_channel_hot_reload.py` | **7 failed, 1 passed** | **8 passed** |

基线失败的断言就是缺陷本身（节选）：

- `assert state["inbound_handled"] == 3` → 实际 0（长连接未断时恒 0）
- `assert manager.state("wecom-main")["inbound_handled"] == 1`（hot_reload apply 后） → 实际 0
- 重建 worker 后 `== 1` → 实际 0
- `FA_LOG_LEVEL`/日志探针相关 3 例：缺少日志装配（import/断言失败）
- 唯一在基线也通过的 1 例是 **分类锁**（`channels → component_restart`），
  证明「分类口径本来正确」，不是本卡改出来的。

### 4.2 定向 PG 复验（通道/控制面）

```
scripts/test_matrix.sh postgres tests/test_wecom_runtime_wiring.py tests/test_wecom_channel.py \
  tests/test_wecom_media_inbound.py tests/test_def014_wecom_reply_protocol.py \
  tests/test_wecom_creation_defaults.py tests/test_minor09_channel_atomic.py \
  tests/test_fix_j3_p1_channel_hot_reload.py
→ 104 passed
```

### 4.3 PG 全量矩阵

```
scripts/test_matrix.sh postgres   → 见 §6 数字（docs/evidence/v11_fix_j3_p1/postgres_matrix.{log,xml}）
```

### 4.4 现场端到端（测试服务器，真实协议级 Mock 网关）

**A. 入站一直有处理（证伪 P1 前提）**

- `GET /__mock/state` 的 `replies` 含 `v11j-text-001/002/003` 三条（tester 在 07:21/07:24 注入的），
  `req_id` 与推送回调一一对应；02:27 UTC 再用 `diag-j3p1-001` 复现同样秒级回包。
- `fa-runtime-r6a:/data/channels/r6-wecom-mock/wecom_dedupe.json` 记录三条 msgid 已被消费
  （说明通过了白名单与去重门禁，进入 runner）。

**B. 计数口径缺陷（修复前现场同一时刻）**

```
GET /v1/channels (8080) → {"inbound_handled": 0, "inbound_types": {"text": 1},
                           "connected": true, "reconnects": 0}
```
同一时刻审批链已经 `executed` 且回执已投递 —— 即「处理成功但计数为 0」的现场复现。

**C. 修复后代码在真实网关上的表现（临时进程，非生产容器）**

用分支代码在 `fa-runtime-r6a` 内以 `/data/j3p1/state`（复制自 `/data`）启动一份只连 Mock 网关的
进程（`FA_CONTROL_ENABLED=0`，端口 8181），推送 3 条入站：

```
GET /v1/channels (8181) → {"inbound_handled": 3, "inbound_types": {"text": 3},
                           "connected": true, "reconnects": 0}
```

同时容器内日志首次出现应用 INFO 行（修复前这些行被丢弃）：

```
07:34:40 INFO flashagent.runtime.channels channel r6-wecom-mock long connection scheduled … bot_id=r6-mock-bot
07:34:40 INFO flashagent.runtime.channels channels reconciled generation=1 active=['r6-wecom-mock']
07:34:49 INFO flashagent.runtime.channels.wecom channel inbound msg_id=j3p1-live-1 type=text chat_type=single media_refs=0
07:34:50 … j3p1-live-2 …   07:34:51 … j3p1-live-3 …
```

**D. 入站 → 审批 → 执行 → 回执（部署通道 `r6-wecom-mock` 自身）**

把 mock-llm 场景切到 `tool`（`POST /__mock/scenario/tool`，验证后已复位 `auto`），推送一条入站：

```
approval  c5d3859a-…  pending  tools: [{"name": "local_exec", "risk_level": "privileged", …}]
approve   200 status=executed executed=true decided_by=admin
final     status=executed, executed_tool_calls=[{"call_id":"call_b26a0ccf","name":"local_exec","ok":true}]
回执       ws aibot_send_msg markdown → "根据工具结果：共找到 2 条记录。\n\n本次执行工具：local_exec"
```

即 J3-3 的验收链在**当前部署**上可跑通；此前失败的直接原因是 mock-llm 默认场景不调工具。

**E. 分类口径联测（单测 + 源码）**

新增用例 `test_channels_change_classified_component_restart_other_sections_hot_reload`：
`channels.*` 变更 → `component_restart`（`changed_paths == ["channels"]`，reasons 含「需要重启组件」）；
profile/runner 变更 → `hot_reload`（即 07:17/07:18 现场形态）。

---

## 5. 复验路径（含 Node 重启限制的绕行）

1. **本卡修复的复验不需要重启容器**：hot reload 的通道收敛是进程内的
   （`_apply_desired()` → `channel_manager.apply_config()`），JMeter/宿主机只需
   `POST /runtimes/{id}/config:apply`。要看到新的 `inbound_handled` 语义与 INFO 日志，
   需把修复代码打进镜像并重建 Runtime 容器（部署动作，非本卡可代劳）：
   `docker build -f deploy/Dockerfile.runtime -t flash-agent-runtime:<sha> .`
   → 用同一条 `docker run`（保持 4 个 `com.flashagent.*` Label 与 `FA_RUNTIME_ID`）替换。
2. **若要 Node 侧 restart 能力**（J3-6 复验前置）：
   - 正路：按 `deploy/docker-tls/` 配 Dockerd 2376 + mTLS，给 Node 注入
     `FA_NODE_DOCKER_API=tcp://<host>:2376`、`FA_NODE_DOCKER_TLS_{CA,CERT,KEY}`；
   - 同时把 `FA_NODE_RUNTIME_CONTAINER` 指向要操作的容器（当前是 `fa-runtime-1`）；
   - 不要用 `FA_NODE_VERIFY_LABELS=0` 绕过 —— 那会拆掉 C-02「归属 Label 校验」。
3. **宿主侧应急重启**：运维在宿主机 `docker restart <runtime 容器>`（本卡现场未使用；
   tester 当时被单查询审批策略拦住属会话限制，不是产品缺陷）。

---

## 6. 数字与证据

- 新用例：基线 **7 failed / 1 passed** → 修复 **8 passed**（同一文件、同一命令）。
- 定向 PG（6 个通道/控制面文件 + 新用例）：**104 passed**。
- PG 全量矩阵：**见 `docs/evidence/v11_fix_j3_p1/postgres_matrix.log` 末行与
  `postgres_matrix.xml`**（本卡收尾时 0 failed）。
- 现场证据：`/__mock/state` 回包列表、`/data/config.json.history`、修复后进程日志
  （已在 §4.4 摘录，凭据字段均为 `***`/引用名）。

---

## 7. 边界与残留

- 本卡**未**改 mock-llm 的默认场景行为：需要工具/审批的旅程必须显式
  `POST /__mock/scenario/tool`（或 `X-Mock-Scenario: tool`），这一点建议写进旅程复测脚本，
  否则「有回包但无审批」会再次被误判成产品缺陷。
- 现场为验证「同一真实网关下修复后代码的表现」，曾在 `fa-runtime-r6a` 内起过一份临时进程
  （独立状态目录、不连控制面）。Mock 网关对同 `bot_id` 二次订阅会踢掉旧连接，因此部署通道
  的 worker 曾被踢为 `kicked`，已通过 Console `POST /channels/{id}/connect` 恢复
  （`connected=true, subscribed=true`）。临时进程已终止，临时目录 `/data/j3p1` 与
  `/tmp/j3p1-code.tgz` 已清理。
- `fa-mock-wecom2` 容器 `unhealthy` 属**镜像/健康探针**问题（镜像为 40h 前的 `4aead628`），
  WS 订阅、心跳、回包、审批投递全程正常；不影响 J3 链路判定，建议单独排一条「mock 镜像
  healthcheck」的维护项。
