# SEC-007 R1 修复日志 —— BLOCKER-1 + MAJOR-1 + MAJOR-2

| 项 | 值 |
|---|---|
| 被测卡 | `t_ded155a4`（审查卡报告 `docs/code_review_report_sec007_r1.md`，`approved=false`，security=2） |
| 基线 | `main@f39a4a3` + 并行卡未提交改动（共享工作区） |
| 改动模块 | `console/api/routes/resources.py`、`console/services/confirmation_service.py`、`console/services/resource_service.py` |
| 结论 | 3 项必修全部落地：`discover` 无法再无凭据升级 privileged；`mcp.server.delete` 执行即消费并把确认人写进审计；`intent_sha256` 改为服务端密钥 HMAC（存储摘要不可离线重算） |

```diff
修复前（审查 P3）：read_only 建服（免凭据） → POST /discover（免凭据）
   → fa_mcp_servers.risk_level = privileged，tool_cache 里 wipe_prod_db allowed=true，
     fa_confirmations 0 行。SEC-007 可被换路径绕过。
修复后：同一条路径 → 403 CONFIRMATION_REQUIRED，风险级仍 read_only、tool_cache 未写入、
   fa_confirmations 0 行、confirmation.denied 审计留痕；带凭据 → 200 且审计记确认人、凭据 consumed。
```

---

## 1. BLOCKER-1：`POST /mcp-servers/{id}/discover` 接入确认闸

**位置**：`console/api/routes/resources.py::discover_mcp_tools`（抓取成功后、写缓存之前）。

**为什么在「写缓存前」拦**：`resource_service.apply_discovery` 会同时做两件事——按版本重写
`tool_cache`（= 新的工具授权面）并把 `server.risk_level` 抬到 `classify_risk(...)`；这两件事
都必须在闸门之后，否则「先污染后报错」等于没拦。因此凭据校验放在 `apply_discovery` **之前**，
且拒绝时 `db` 里不产生任何派生行。

**闸门口径（避免一刀切）**：

```text
需要凭据 ⟺ classify_risk(本次发现的工具, 当前 risk_level) == "privileged"
          且 ( 当前 risk_level != "privileged"     # 风险级被提升
               或 本次写入的 privileged 工具里有「缓存里还没有的」 )   # 新增 privileged 授权
```

- 覆盖审查给的两种绕过：①`read_only` 建服 → discover 抬到 privileged；②已经是 privileged 的
  server 又发现**新**的 privileged 工具（等于新增高危工具授权）。
- 不误伤：privileged server 的**例行刷新**（工具集没变）不需要凭据，避免把日常操作卡死；
  低风险发现（read_only / business_write）完全不触发闸门（既有用例
  `test_mcp_discovery_cache_whitelist_and_risk`、`test_audit006_*` 未改一行仍全绿）。

**登记的动作**：复用 `GATED_ACTIONS` 里已有的 `mcp.server.update`（审查建议的最小改动口径），
`target_type="mcp_server"`、`target_id=<server_id>`。凭据因此天然继承「需要全局 `mcp:write` 才能
发起/确认」的既有限制；**没有**新增 action 枚举值，`POST /confirmations` 契约不变。

**intent**：`{"discover": true, "risk_from": "<当前 risk_level>"}`。

- 为什么不是工具名清单：发现结果由**远端 MCP 决定**，客户端在发起确认时不可知；把工具名放进
  intent 会造成「确认了 A 集 → 远端返回 B 集 → 必然 INTENT_MISMATCH」，让闸门变成随机失败。
  实际写入的 privileged 工具名由审计记录（见下）。
- 为了让前端不用猜摘要输入，`403 CONFIRMATION_REQUIRED` 的 `details` 里回显
  `required_action` / `required_intent` / `resulting_risk` / `new_privileged_tools`。

**审计**：`mcp.server.discover` 的 `detail` 新增
`{"discovered": {version, risk_level, risk_from, risk_upgraded, privileged_tools[]}, "confirmation": {...}}`。
`before/after` 只落哈希（既有审计机制），所以「到底写进了哪些 privileged 工具」放在 `detail`
里做成可判定的证据。带凭据执行后 `confirmation_service.consume` 落 `consumed`。

**效果断言**（`tests/test_sec007_confirmation_gate.py`）：

| 用例 | 断言 |
|---|---|
| `test_discover_privileged_tools_requires_confirmation` | 无凭据 → 403 `CONFIRMATION_REQUIRED`；`risk_level` 仍 `read_only`、`tools == []`、`tool_cache_version == 0`、`fa_confirmations` 0 行；`confirmation.denied` 审计含本次尝试；带凭据 → 200、`risk_level=privileged`、`wipe_prod_db` `allowed=true`、`detail.confirmation.confirmed_by` 非空、凭据 `consumed` |
| `test_discover_confirmation_is_single_use_and_replay_rejected` | 同一份凭据用于「又一批新 privileged 工具」→ 409 `CONFIRMATION_ALREADY_USED`，新工具未进缓存 |
| `test_discover_without_new_privileged_tools_stays_ungated` | 已是 privileged 且无新增 → 例行刷新 200（闸门精确，不夺权） |

---

## 2. MAJOR-1：`mcp.server.delete` 执行即消费凭据 + 审计记确认人

**位置**：`console/api/routes/resources.py::delete_mcp_server`。

**做法**：`_require_mcp_confirmation(...)` 的返回值不再丢弃 → 删除成功后
`confirmation_service.consume(...)`（与 create/patch 完全一致），`_audit(...)` 传
`detail={"confirmation": confirmation_service.audit_detail(confirmation)}`。
消费与删除在同一个事务里（删除失败则整体回滚，凭据可重试；删除成功才消费）。

**效果断言**（`test_mcp_delete_consumes_credential_and_audits_confirmer`）：

- `fa_confirmations.status == "consumed"` 且 `consumed_by` 非空；
- `GET /audit-events?action=mcp.server.delete` 的 `detail.confirmation.confirmed_by`
  非空且 `confirm_method="token"`；
- **重放**：按同 id 恢复一条 privileged server 行后用同一份旧凭据再删 → 409
  `CONFIRMATION_ALREADY_USED`，且该行仍在（审查 P12 的复现路径）。

---

## 3. MAJOR-2：`intent` 摘要改为服务端密钥 HMAC（不可离线穷举）

**位置**：`console/services/confirmation_service.py::intent_sha256` + 新增 `intent_hmac_key()`。

**问题复述**：`sha256(json.dumps({"action","target_type","target_id","intent"}))` 里前三项是
攻击者已知量，等价于 `sha256(明文值)`；`GET /confirmations` 只要求 `AUDIT_READ` 且回显
`intent_sha256`，于是审计员可用 4 个候选值命中真实密钥（审查 P5c）。

**做法**：`intent_sha256 = HMAC-SHA256(key, 规范化 payload)`，`key = HKDF-SHA256(来源密钥)`，
来源按优先级（**密钥本身永不入库、永不进日志、不进 API**）：

1. `FA_CONFIRMATION_INTENT_KEY`：显式注入，推荐（与主密钥解耦，轮换互不影响）；
2. `FA_MASTER_KEY` 派生的子密钥（HKDF salt/info 固定、与加密子密钥不同 label）——
   `secret.*` 类操作必然已注入主密钥，所以**密钥明文类 intent 天然受保护**：
   DB/备份泄露也拿不到可离线验证的摘要；
3. 兜底 `FA_SESSION_SECRET` 派生（仅用于「一个密钥都没配的高风险 MCP/重建场景」，
   这类 intent 不含任何密钥明文，摘要只防偷换）；走到这一档会打一条 warning。
   连会话密钥都缺 → 500 `CONFIRMATION_INTENT_KEY_UNAVAILABLE`（fail-closed，不退回裸哈希）。

**取舍（明确记录）**：主密钥/摘要密钥轮换会让**在途**凭据的 intent 摘要失配（凭据 TTL ≤ 1 小时，
重新发起即可）；`issue` 与 `enforce` 两侧都按「当前密钥」重算，不存在新旧混用。

**效果断言**（`test_secret_intent_digest_is_keyed_and_not_offline_verifiable`）：

- 库里的 `intent_sha256` **不等于**用 R1 前口径（裸 sha256）对同一 payload 的重算结果；
- 用「原值 / 轮换值 / 相邻年份 / password」4 个候选按裸 sha256 穷举，一条都不命中
  （= 审查 P5c 的攻击路径失效）；
- 换 `FA_MASTER_KEY` 后同一 payload 的摘要改变 → 摘要确实由服务端密钥绑定；
- `secret.rotate` 审计与 `GET /confirmations` 响应里都**没有**密钥明文。

> 残留（属于审查的「附带建议 3」，本卡未做、不影响 MAJOR-2 结论）：`GET /confirmations`
> 仍对 `secret.*` 回显 `intent_sha256`（现在是 HMAC，无密钥不可反查）。

---

## 4. 兼容性 / 契约

- **无 action 枚举变更**：`ConfirmationCreate.action` 的 `Literal` 不变（discover 复用
  `mcp.server.update`），前端生成类型无需重生成；前端若要支持 discover 升级，只需在收到
  `403 CONFIRMATION_REQUIRED` 时按 `details.required_intent` 发起确认并带上
  `X-Confirmation-Id` / `X-Confirm-Token` 重试。
- **无契约变更**：`discover` 的凭据头在路由内读 `request.headers`，未加 `Header(...)` 参数；
  实测 `discover` / `mcp-servers/{id}` / `confirmations` 三条 operation 与「无本卡改动」的隔离树
  **逐字节一致**（`docs/evidence/sec007/r1_spec_diff.log`）。`docs/contracts/openapi.json` 正被
  并行卡改写，重导会把在途 diff 卷进本卡，故留给契约卡统一收口。
- **未触碰**：`runtime/confirmations.py`（dry-run 的独立凭据实现，属并行卡）、`secrets.py`
  既有凭据流程、`ops.py` recreate 闸门。

## 5. 本卡范围外（未处理，留给后续卡）

审查报告里的 MINOR-1…7 与 INFO-01 本次未动（本卡要求是 B1 + 2 MAJOR）。其中两条建议优先跟进：
MINOR-2（幂等 Key 重试被闸门前置拦截，涉及 AT-009 契约）、INFO-01（`consume` 改成
`UPDATE … WHERE status='confirmed'` 条件抢占，为多写者做准备）。此外 MINOR-4（TTL 配置越界
会让闸门整体 400）建议顺手加 `Field(ge=30, le=3600)`。

## 6. 测试与证据

| 证据 | 内容 |
|---|---|
| `docs/evidence/sec007/r1_sec007_targeted.log` | `tests/test_sec007_confirmation_gate.py` **24 passed**（原 19 + 本卡新增 5） |
| `docs/evidence/sec007/r1_full_pytest_tail.log` | 全量 `tests=964 / 15 failed / 948 passed / 1 skipped`（尾部摘要 + junit 统计；入库后终态采集） |
| `docs/evidence/sec007/r1_attribution.md` | 红灯逐族归因：隔离树（HEAD + 并行卡改动、**无**本卡 console/ 改动）同样失败；含两次采集对比与提交归属说明 |
| `docs/evidence/sec007/r1_spec_diff.log` | 三条相关 operation 的 spec 与隔离树一致（本卡未改契约） |
| 本卡范围内可能被改坏的用例 | `test_aud006_mcp_discovery` / `test_resources_api` / `test_secrets_api` / `test_sec005_*` / `test_governance_api` / `test_groups_canary` / `test_db_schema` / `test_console_api` → **79 passed** |

## 7. 复核命令

```bash
cd /opt/data/projects/flash-agent/backend/flash-agent-backend
.venv/bin/python -m pytest -o addopts="" tests/test_sec007_confirmation_gate.py -v   # 24 passed
.venv/bin/python -m pytest -o addopts="" --junitxml=/tmp/full.xml > /tmp/full.log 2>&1
grep -o 'tests="[0-9]*"\|failures="[0-9]*"' /tmp/full.xml
```
