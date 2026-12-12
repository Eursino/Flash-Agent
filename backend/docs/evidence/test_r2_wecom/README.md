# R2 企微真实机器人端到端 — 前置阻塞取证与部署后执行手册

- 任务：`t_6575db74`（测试 R2，承接 DEF-008 / `t_f8d2eae6`）
- 执行时间：2026-11-21T06:34Z ~ 06:40Z（UTC）
- 环境：测试服务器 192.168.112.55（Console `:18000`、Runtime 容器 `fa-runtime-1`、镜像 tag `6edca1ce`）
- 结论：**BLOCKED（前置条件未满足）**。lead 已采纳本卡并确认：等人类重新部署后由 lead unblock，
  与测试 R2 全量回归同轮执行；**部署前禁止任何真实连线**。
- 本目录只在部署前做「只读探测 + 执行器准备」，未建立任何企微连接、未使用任何真实凭据。

---

## 1. 前置条件核销（缺一不可，当前 0/3）

| # | 前置条件 | 现状 | 证据 |
|---|---|---|---|
| 1 | Runtime 在线且声明 `wecom_ws` | ❌ 未声明。capabilities = `flash, mcp, config_two_phase, telemetry, fast_runner` | `00_precondition_probe.json` → `runtimes[0].capabilities` |
| 2 | 凭据以 SecretRef 注入 Runtime 进程 | ❌ 容器内无 `FA_WECOM_*` 变量 | `docker exec fa-runtime-1 env` 键名过滤为空 |
| 3 | 只在部署环境做真实连线 | ✅ 未执行任何连线 | 本目录全部为只读 API/网络探测 |

补充事实：

- 部署版本仍为 DEF-008 修复前：Console `resources.py` 中 `/channels/{id}/status|connect|test|send`
  **全部 404**（`04` 见 `03_harness_dryrun_blocked.json` 与 `02_deployed_vs_head_routes.md`）。
- 本地 HEAD 已有这 4 个端点 + `settings-schema`（`3c77857`，6 个 commit，**未 push**）。
- 部署宿主 `/servers/flash-agent/backend` 无 git（rsync/构建产物部署），因此新版本必须由人类
  重新构建镜像（tag 不能仍是 `6edca1ce`）。
- 通道列表为空（`GET /api/v1/channels` → 0 条），即尚未登记企微通道。
- 网络出口正常：Runtime 容器内 DNS + TCP 443 到 `qyapi.weixin.qq.com`、`open.work.weixin.qq.com`
  均通（`01_network_path.json`）→ **障碍不是网络**。
- `compose.env` 中无任何 `FA_WECOM_*` 键 → SecretRef 注入点尚未配置。

## 2. 逐项核销状态（R2 五步）

| 步骤 | 状态 | 说明 |
|---|---|---|
| 1 建链 + ≥1 心跳周期 | 未执行（前置阻塞） | 端点 404，无从建链 |
| 2 长文本出站分段 | 未执行（前置阻塞） | 同上 |
| 3 入站端到端（需人类） | 未执行（前置阻塞 + 需人类配合） | 见 §5 操作指引 |
| 4 凭据/日志无明文 | 未执行（前置阻塞） | 执行器阶段 `secret` 已就绪 |
| 5 故障路径（credential_missing/重连） | 未执行（前置阻塞） | 执行器阶段 `fault` 已就绪 |

## 3. 部署后最小前置校验（人类/lead 执行，约 3 分钟）

```bash
# 3.1 版本必须是新构建（不能是 6edca1ce）
ssh root@192.168.112.55 'docker ps --format "{{.Names}}\t{{.Image}}"; ls /servers/flash-agent/releases'

# 3.2 Runtime 声明 wecom_ws + channels（Console API，本地执行即可）
#     需要会话 cookie + CSRF，见 probe_precondition.py 的登录实现
curl -s http://192.168.112.55:18000/api/v1/runtimes | python3 -m json.tool | grep -A3 capabilities

# 3.3 SecretRef 注入点存在（只看键名，绝不打印值）
ssh root@192.168.112.55 'docker exec fa-runtime-1 env | cut -d= -f1 | grep -i wecom'
# 期望看到 FA_WECOM_BOT_SECRET（名字以通道 settings.secret_env 为准）

# 3.4 通道已登记且 secret_env 指向上面那个变量
curl -s http://192.168.112.55:18000/api/v1/channels | python3 -m json.tool
```

> 凭据来源：项目 `secret/wecom.env`（`FA_WECOM_CORP_ID` / `FA_WECOM_BOT_ID` / `FA_WECOM_BOT_SECRET`），
> 由人类注入部署环境；**明文不得写进通道配置、日志、卡面**。BotID 属非密钥的设置项
> （`settings.bot_id`），密钥只经 `secret_env` 指向的环境变量注入。

## 4. 执行器用法（第 1、2、4、5 步）

`r2_wecom_e2e.py` 已就绪并做过真实 dry-run（当前环境在端点层 404 干净失败，
见 `03_harness_dryrun_blocked.json`，证明鉴权、探针、取证落盘链路本身可用）。

在部署环境（或能访问 Console API 的机器）执行：

```bash
cd docs/evidence/test_r2_wecom
# 第 1 步（建链 + 16s 心跳观察）
python3 r2_wecom_e2e.py --channel-id "$CH" --phase connect --out r2_connect.json

# 第 2 步（长文本 > max_segment_chars，断言 segments>1）
python3 r2_wecom_e2e.py --channel-id "$CH" --chat-type group --chat-id "$GROUP_ID" \
        --phase send --out r2_send.json

# 第 4 步（响应 + Runtime 日志无 Secret 明文；--scan-logs 需在部署宿主执行）
python3 r2_wecom_e2e.py --channel-id "$CH" --phase secret --scan-logs \
        --secret-env-name FA_WECOM_BOT_SECRET --out r2_secret.json

# 第 5 步（凭据缺失 → credential_missing → 恢复自动重连，退避 ≤30s）
python3 r2_wecom_e2e.py --channel-id "$CH" --phase fault --out r2_fault.json
```

Runtime 侧补充取证（每步都截）：

```bash
ssh root@192.168.112.55 'curl -s http://127.0.0.1:18000/ready'                 # Console
ssh root@192.168.112.55 'docker exec fa-runtime-1 curl -s http://127.0.0.1:8080/ready'
ssh root@192.168.112.55 'docker logs --since 10m fa-runtime-1 | grep -Ei "wecom|channel|credential_missing|reconnect"'
```

判定口径：`/ready` 的 `channels[].connected=true` 且 16s（≥1 心跳）内不断连；
`send` 响应 `segments>1` 且企微侧分段顺序与 `[段NN]` 标记一致。

## 5. 第 3 步入站端到端 — 人类配合操作指引

> 需 lead 先安排人类，测试期间**只用一个专用测试群**，避免真实业务群被打扰。

**准备**：机器人已在测试群内；`require_mention=true`（默认），必须 @ 机器人才响应。

| 动作 | 在哪 | 发什么 | 预期应答 | 观察点 |
|---|---|---|---|---|
| A 只读问答 | R2 专用群 | `@<机器人名> 请回复：R2-INBOUND-A` | 先 ack（若配置 `ack_message`），随后按 `max_segment_chars` 分段回复含 `R2-INBOUND-A` | Console `GET /channels/{id}/status` 的 inbound/segments 计数 +1；Runtime 日志出现 trace_id |
| B 写类指令（审批） | R2 专用群 | `@<机器人名> 新建一个测试任务：R2-WRITE-B` | 挂起提示（审批中等），**不应立即执行** | Runtime 日志 `approval` / `approval_id`；`write_approval_required=true` |
| C 分段长输入 | R2 专用群 | 贴一段 > `max_segment_chars` 的文本（约 1500 字） | 分段回复，段序不乱 | 企微侧逐条到达顺序；段数 = Console 返回 segments |
| D 重复投递 | 同上 | 由人类在企微侧**重发 A 的消息** | 第二次回复（企微会生成新 msg_id，属正常新消息） | 真机无法构造同一 msg_id 重复投递，去重需用 mock 证据（见下「已知限制」） |

**审批闭环**（B 的后续）：审批后**只执行一次**。当前部署契约只有
`status / connect / test / send`，**没有** `approvals` / `approve` 端点（见 §7 发现），
因此真机审批闭环在部署后需先确认审批入口，否则 B 只能验证“挂起”不能验证“批准只执行一次”。

## 6. 第 5 步故障路径的手动补充（执行器之外）

```bash
# 断网型：把 Runtime 从 compose 网络断开 30s，观察 reconnecting，再连回
DOCKER_NET=$(ssh root@192.168.112.55 'docker inspect fa-runtime-1 -f "{{range $k,$v := .NetworkSettings.Networks}}{{$k}}{{end}}"')
ssh root@192.168.112.55 "docker network disconnect $DOCKER_NET fa-runtime-1"
#   → Console status 应为 reconnecting（心跳 15s 内发现），退避 1,2,4,8,16,30 上限
ssh root@192.168.112.55 "docker network connect $DOCKER_NET fa-runtime-1"
#   → 恢复后 ≤30s + 心跳窗口内 connected=true
```

注意：`reconnect_max_seconds` 契约硬上限 30s，恢复耗时若 >30s 需结合心跳间隔解释，超出即记缺陷。

## 7. 执行前发现的候选缺陷（部署后需确认，暂不计入 R2 失败）

| 编号 | 等级 | 描述 | 证据 |
|---|---|---|---|
| R2-PRE-01 | P1 候选 | Console **无** `GET /channels/{id}/approvals`、`POST /channels/{id}/approve` 路由；Runtime 侧 `CHANNEL_COMMAND` 已实现 `approvals`/`approve` 动作（`runtime/service.py:149-158`、`manager.py:506-538`），控制面却无入口 → `write_approval_required=true` 的写类任务将永久挂起，无法从 Console 审批 | `grep -rn "approve\|approvals" console/ --include=*.py` = 0 命中；`resources.py` 通道路由仅 8 条 |

影响：R2 第 3 步验收项「审批后只执行一次」在控制面不可达，属接口缺口而非测试环境问题。

## 8. 已知限制

1. **去重（msg_id，TTL 300s）真机不可人工构造**：企微每次发送生成新 msg_id；Runtime 无入站注入端点
   （`runtime/service.py` 仅暴露 `POST /v1/channels/{name}/send`）。该项沿用 DEF-008 的 mock 协议级证据，
   R2 只能观测日志中的 dedupe 命中计数，不做真机判定，标注为「受限项」。
2. **应答内容是 mock 模型产出**：Runtime provider 当前指向 `mock-llm`，入站回复内容可预期但不代表真实
   模型质量；真实模型验收属另一条线。
3. **长连接互踢**：同一 BotID 只能有一个长连接，所有测试必须串行，禁止开发宿主与部署环境同时连。

## 9. 本目录文件

| 文件 | 用途 |
|---|---|
| `00_precondition_probe.json` | 部署前只读探测结果（能力/通道/端点/登录，已脱敏） |
| `01_network_path.json` | Runtime 容器到企微网关的网络可达性（无凭据） |
| `02_deployed_vs_head_routes.md` | 部署版本 vs 本地 HEAD 的通道路由对照 |
| `03_harness_dryrun_blocked.json` | 执行器真实 dry-run（当前环境 404 干净失败） |
| `probe_precondition.py` | 前置条件探针（只读，可复用） |
| `probe_net.py` | 容器内网络探针（stdin 喂给 `docker exec -i fa-runtime-1 python -`） |
| `r2_wecom_e2e.py` | 第 1/2/4/5 步执行器（失败即停，证据自动落盘） |
