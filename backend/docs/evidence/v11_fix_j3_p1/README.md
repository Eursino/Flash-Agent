# 证据包 — v1.1 FIX-J3-P1（企微入站「热加载后不处理」= 计数/日志口径缺陷）

- 任务：`t_b2cb78e7`（根因+修复）、`t_cfd1ff53`（收尾：停临时容器 + 证据 + commit）
- 分支：`v1.1/fix-j3-p1`；基线 `main@700b2cc`；**未 push、未改 main**
- 来源缺陷：`docs/test_report_v11_journey.md` §4 P1-1（旅程 J3-3 阻断项）
- 现场：测试服务器 `192.168.112.55`（Runtime `fa-runtime-r6a`、通道 `r6-wecom-mock`、Mock 网关 `fa-mock-wecom2:8092`）
- 凭据纪律：本目录只含布尔断言、计数与引用名；所有口令/令牌均为 `***`/引用名，`scripts/leak_check.py` 扫描结论见 §5。

## 1. 结论（tester 的 P1 假设被证伪）

消息**一直有处理、有回包**；被判成 P1 的三项证据分别来自「计数口径错」「日志装配缺」「mock 场景未选工具」：

| 现象（tester 实测） | 现场复验 | 真因 |
|---|---|---|
| 3 次 `POST /__mock/push` 后 `inbound_types={text:3}`、`inbound_handled=0` | Mock 网关 `GET /__mock/state` 的 `replies` 里有 `v11j-text-001/002/003` 三条回包，`req_id` 与推送一一对应 | `inbound_handled` 旧口径统计 `WeComLongConnection.run_once()` **本轮返回帧数**，健康长连接下恒 0（管理面口径缺陷，非链路缺陷） |
| `docker logs fa-runtime-r6a` 除 `/health` 无 wecom/aibot 行 | 进程内确实打了 INFO，但被静默丢弃 | uvicorn 只配自己的 logger、root 无 handler → `flashagent.*` INFO 被 `lastResort`（WARNING、无格式）丢弃 |
| 「channels 变更按 hot_reload 下发但 worker 未重建」 | 失败窗口两次 apply 均 `hot_reload` 且有效配置 sha 相同（`e118792f…`，第二次 literally 无变化）；真实 `channels.` 变更判 `component_restart`（`shared/protocols/config_merge.py:33`） | 窗口内没有 channels 变更被下发，worker 不重建是正确行为（非 R6-P2-2 回归） |
| 期望「挂起审批 → 批准 → 执行 → 回执」未发生 | mock-llm 默认场景只回纯文本；设 `/__mock/scenario/tool` 后同一条入站走完整审批链（终态 `executed=true`，回执已投递） | 旅程脚本未选工具场景（测试编排缺口），与产品无关 |

根因/源码锚点/复验路径的完整报告见 `docs/fix_log_backend_v11_j3p1_20261126.md`
（`wecom.py:1346-1393`、`config_merge.py:33/181-206`、`channel_manager.apply_config():190-233`、
`node/control_client.py:74/87` fail-closed Label 校验等）。

## 2. 修复清单

| 文件 | 改动 |
|---|---|
| `runtime/channels/manager.py` | `ChannelRuntime.inbound_handled` 语义改为「**已处理入站消息数**」：`_sync_inbound_handled()` 取 `connection.processed` 连接累计值与已记录值的较大者；`_run()` 每轮同步 + `_describe()` 快照时实时同步（长连接存活即增长，重连不重复计数/不清零） |
| `shared/logging_setup.py`（新增） | `configure_logging(component)`：仅当镜像 ENV `FA_LOG_LEVEL` 存在时给 root 装 stderr handler（带时间/级别/logger 名）并把 `flashagent` 命名空间提到目标级别；root 已有 handler（宿主注入/pytest）不重复装；幂等；测试/本地未设置 = no-op |
| `runtime/service.py` / `console/main.py` / `node/service.py` | `create_app()` 入口调用 `configure_logging(...)` |
| `deploy/Dockerfile.{runtime,console,node}` | `ENV FA_LOG_LEVEL=INFO` |
| `deploy/docker-compose.yml` | runtime/node 服务补 `FA_LOG_LEVEL: ${FA_LOG_LEVEL:-INFO}`（console 原有） |
| `tests/test_fix_j3_p1_channel_hot_reload.py`（新增 8 例） | 计数口径 / hot_reload apply 后入站继续处理 / 通道设置变更重建 worker / `channels → component_restart` 分类锁 / 入站→审批→执行→回执全链 / 部署面日志级别 / 日志装配可见性与 no-op |

未做的事（避免误改语义）：没有把 channels 变更「改成 component_restart」（分类本来正确），
也没有让 hot_reload 强制重建 worker（设置未变时复用是正确语义）。

## 3. 回归数字

### 3.1 新用例：基线红 → 修复绿

同一文件、同一命令（基线在 `main@700b2cc` 的 detached worktree 上用主仓解释器跑）：

```bash
PYTHONPATH=$PWD <venv>/bin/python -m pytest -o addopts="" tests/test_fix_j3_p1_channel_hot_reload.py
```

| 目标 | 基线 `700b2cc` | 修复分支 |
|---|---|---|
| `tests/test_fix_j3_p1_channel_hot_reload.py`（8 例） | **7 failed, 1 passed** | **8 passed** |

基线失败的断言即缺陷本身（`inbound_handled == 3` 实得 0、hot_reload apply 后 `== 1` 实得 0、
重建 worker 后 `== 1` 实得 0、日志装配 3 例）；基线也通过的 1 例是分类锁
（`channels → component_restart`），证明分类口径本来正确。

### 3.2 定向 PG 复验（通道/控制面）

```
scripts/test_matrix.sh postgres tests/test_wecom_runtime_wiring.py tests/test_wecom_channel.py \
  tests/test_wecom_media_inbound.py tests/test_def014_wecom_reply_protocol.py \
  tests/test_wecom_creation_defaults.py tests/test_minor09_channel_atomic.py \
  tests/test_fix_j3_p1_channel_hot_reload.py
→ 104 passed
```

### 3.3 PG 全量矩阵（唯一发布基线）

```
scripts/test_matrix.sh postgres      # JUNIT_DIR 指向本目录
```

| 运行 | 结果 | 耗时 | 产物 |
|---|---|---|---|
| 最终（本机 `pgvector/pgvector:pg16` 临时客户端容器提供 `psql`） | **1475 passed, 1 skipped, 0 failed**（1476 collected） | 910.63s | `postgres_matrix.log` / `postgres_matrix.xml` |
| 对照（未提供 `psql` 客户端时） | 1468 passed, **8 skipped**, 0 failed | 882.76s | `postgres_matrix_without_pgclient.log` / `.xml` |

两次 0 failed；唯一稳定跳过项是 `tests/test_fs_guard.py::test_f_type_read_is_unsigned`
（文件系统权限环境相关，非本卡改动面）。两次差异的 7 例即依赖外部 `psql` 客户端的用例。

> 证据与代码对应：最终矩阵 `testsuite timestamp=2026-11-26T07:52:59Z`、耗时 910.63s，
> 起跑晚于本卡最后一次代码改动（07:45 UTC），即结果对应代码 commit `5b625b6`。
> 对照运行起跑于 07:36:18，仅用于说明「缺 `psql` 客户端时的 skip 差异」，不作为代码结论依据。

### 3.4 现场端到端（真实 Mock 网关）

- 修复前同一时刻：`inbound_handled=0` 但审批链已 `executed`、回执已投递（口径缺陷现场复现）。
- 修复代码在 `fa-runtime-r6a` 内临时进程（`/data/j3p1` 独立状态、`FA_CONTROL_ENABLED=0`、端口 8181）
  推送 3 条入站 → `{"inbound_handled": 3, "inbound_types": {"text": 3}, "connected": true}`，
  且容器日志首次出现 `flashagent.runtime.channels` INFO 行。
- 临时进程已终止，`/data/j3p1`、`/tmp/j3p1-code.tgz` 已清理；部署通道曾因同 `bot_id` 二次订阅被踢为
  `kicked`，已用 Console `POST /channels/{id}/connect` 恢复（`connected=true, subscribed=true`）。

## 4. 复验路径

- 观察新口径/新日志需把修复打进镜像并重建 Runtime 容器（部署动作）：
  `docker build -f deploy/Dockerfile.runtime -t flash-agent-runtime:<sha> .`，保持 4 个 `com.flashagent.*`
  Label 与 `FA_RUNTIME_ID` 不变。
- hot reload 的通道收敛是进程内的（`_apply_desired()` → `channel_manager.apply_config()`），
  复验本卡修复**不需要**重启容器。
- Node 侧 restart 的 `COMMAND_REJECTED` 是 fail-closed 设计（`FA_NODE_DOCKER_API` 未配置 →
  `UnavailableBackend`，绝不隐式回退 docker.sock）；要启用须按 `deploy/docker-tls/` 配 2376+mTLS
  并把 `FA_NODE_RUNTIME_CONTAINER` 指向目标容器，**不要**用 `FA_NODE_VERIFY_LABELS=0` 拆 C-02 校验。

## 5. 清理与凭据

- 宿主机临时客户端容器 `fa-j3p1-pgcli`（`pgvector/pgvector:pg16`，`--rm`）已停止：
  `stop_container.py fa-j3p1-pgcli` → `stop-status 204`，随后 `docker ps -a` 已不可见。
  本卡在宿主机上没有其他临时容器/进程残留（临时进程、`/data/j3p1`、code tarball 均已清）。
- 零泄漏自检（对**含矩阵日志的最终目录**重扫）：

```
.venv/bin/python docs/evidence/v11_fix_j3_p1/scripts/leak_check.py
scanned_files=17 secret_values=6 hits=0
verdict=NONE
```

## 6. 文件清单

| 文件 | 说明 |
|---|---|
| `postgres_matrix.log` / `.xml` | PG 全量矩阵最终运行（1475 passed / 1 skipped / 0 failed） |
| `postgres_matrix_without_pgclient.log` / `.xml` | 同矩阵在无 `psql` 客户端时的对照运行（1468 passed / 8 skipped） |
| `scripts/leak_check.py` | 本卡产物零泄漏自检（真实取值来自 `secret/*.env` 与项目 `.env`，只输出命中位置） |
