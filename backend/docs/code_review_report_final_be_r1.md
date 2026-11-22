# FlashAgent 后端 · 交付前终审核验 R1

- 审查人：backend_reviewer（独立新会话，前序卡 t_f1828573 两次平台崩溃，本卡从头执行）
- 审查时间：2026-11-22（UTC）
- 审查对象：`backend/flash-agent-backend`，基线 `6465a28` 之后 3 个 commit
  - `2b27275` feat(console): GET /secrets/{id}/referrers（DEF-016）
  - `e44db8d` fix(runtime): 失败重试不再重复注入同一 user 指令（BUG-R3-001 MINOR-01/02）
  - `f6e8a6a` docs(DEF-016): 修复日志 + 探针/变异/全量证据归档（纯文档，`--stat` 核对无代码改动）
- 工作树状态：干净（`git status --short` 空），HEAD = `f6e8a6a`

## 1. 结论

**approved = true**

| 级别 | 数量 | 说明 |
| --- | --- | --- |
| BLOCKER | 0 | — |
| MAJOR | 0 | — |
| MINOR | 2 | 均为健壮性/边界语义，不影响本次交付行为 |
| INFO | 4 | 记录性 |
| security_issues | 0 | — |

前序复审遗留的 BUG-R3-001 MINOR-01/02 **核销**；DEF-016 缺陷（只读侧无引用查询、UI 误报「可安全删除」）**修复有效**。

## 2. 验证方法：不采信实现方自报

实现方证据（`docs/evidence/def016/*`、`docs/evidence/bug_r3_001/*`）只作为线索阅读，**结论全部来自本轮自建的独立探针与亲跑**：

| 独立验证 | 方式 | 结果 |
| --- | --- | --- |
| `probe_refs_review.py`（本轮新写） | 真实 alembic 迁移（0001→0006）→ 真实 `console.main.create_app` → `TestClient` → 真实登录/CSRF/RBAC → 真实 service/SQLite | **15/15 PASS**，0 FAIL |
| `probe_retry_review.py`（本轮新写） | 真实 `runtime.service.create_app` + uvicorn + 真实 HTTP `/v1/execute` + 真实 `OpenAICompatibleProvider` + 真实 HTTP `mocks.mock_llm` + 真实 `RuntimeStateStore` 会话文件 | **21/21 PASS**，0 FAIL |
| 全量 pytest | `.venv/bin/python -m pytest`（输出重定向后只读 tail） | **623 passed, 1 skipped, 0 failed**，EXIT=0（190.49s） |
| 定向 pytest | `tests/test_def016_secret_referrers.py tests/test_bug_r3_001_provider_failure.py` | **14 passed**，EXIT=0 |
| 契约重导出 | `scripts/export_openapi.py` 输出到 scratch，两副本逐字节 diff | 82 paths，两副本 **==** 重导出 |

## 3. 核销表 — DEF-016：GET /api/v1/secrets/{secret_id}/referrers

| # | 核验点 | 期望 | 实测证据（本轮） | 判定 |
| --- | --- | --- | --- | --- |
| 1 | 有引用（仅 channel，人类实测场景） | 200 + 1 条 channel | `A1`: `references=[{channel, ch-a1, wecom-prod-bot}]`, count=1 | 核销 |
| 2 | 三类引用方 + 稳定排序 | provider→mcp→channel，同类按 name | `A2`: `[(provider,alpha-provider),(provider,zeta-provider),(mcp,alpha-mcp),(channel,mike-bot)]` count=4 | 核销 |
| 3 | 无引用 | `references=[]`、`count=0`（不得 404 冒充） | `A4`: 精确等于 `{secret_id, [], 0}`，且随后 DELETE 真的 204 | 核销 |
| 4 | 不存在 / 已删除 | 404 `SECRET_NOT_FOUND` | `A5`: 404 + code 正确；`A6`: 删除后再查仍 404（无幽灵行） | 核销 |
| 5 | 权限如实 | 与 `GET /secrets` 同为 `secrets:read`（global） | `A7`: viewer 403 `FORBIDDEN`、匿名 401、401 体不含引用数据；`A9`: viewer 查不存在 id 仍 403（无存在性预言机） | 核销 |
| 6 | 与 delete_secret 守卫同源 | 查询清单 == 409 `details.references` | `A3`: 409 `SECRET_IN_USE`，两侧 `(type,id,name)` 集合完全相等（同一 `secret_referrers()`） | 核销 |
| 7 | 只读脱敏 | 无明文/密文/nonce | `A1`: 响应文本不含明文值、不含 `encrypted`/`nonce` 字段 | 核销 |
| 8 | 无回归 | `GET /secrets` 分页信封不变 | `A8`: 200 + `items` 信封 | 核销 |
| 9 | 契约同步两副本 | 项目级与仓库内逐字节一致，且含新路径 | 重导出 82 paths；`docs/contracts/openapi.json`（项目级）与仓库 `docs/contracts/openapi.json` 均与重导出 **逐字节相同**，`secrets/{secret_id}/referrers` 各出现 1 次 | 核销 |
| 10 | 性能/注入 | ORM 参数化、无 N+1 | `secret_referrers()` 固定 3 条按 `secret_ref_id` 过滤的 `select`（无循环查询、无字符串拼 SQL） | 核销 |

## 4. 核销表 — BUG-R3-001 MINOR-01/02：重试不重复注入同一 user 指令

| # | 核验点 | 期望 | 实测证据（本轮） | 判定 |
| --- | --- | --- | --- | --- |
| 1 | 故障尝试不落 user 轮 | `succeeded=false` 且会话为空 | `C1`: Provider 500 → `succeeded=false, state=failed`，会话 `messages=[]`，模型仅调用 1 次 | 核销 |
| 2 | 故障后重试上下文只有单份指令 | `roles=["user"]` | `C2`: 重试成功，上游 `messages.roles==["user"]`，指令文本出现 1 次 | 核销 |
| 3 | 成功后落盘正确 | `user→assistant` | `C2`/`C6`: 会话 `["user","assistant"]` | 核销 |
| 4 | 正常多轮不回归 | `user→assistant→user` | `C3`: 角色序列正确，第一条指令在历史中仅 1 份 | 核销 |
| 5 | 同文追问不误杀 | assistant 之后的同文 user 轮保留 | `C4`: `["user","assistant","user"]`，同文 2 份均在 | 核销 |
| 6 | 存量脏数据（读取侧兜底） | 历史末尾同文 user 轮被合并 | `C5`: 预置 `["user"]` 残留 → 上游只收 1 条 user | 核销 |
| 7 | 其他失败路径 | 429 也不落轮 | `C7`: `succeeded=false`，会话空 | 核销 |
| 8 | helper 语义 | 空历史/非 user/空内容/连续多条/无匹配均符合文档 | `H1..H6` 全 PASS，且返回新列表不改调用方 history | 核销 |
| 9 | 业务层不回归 | 审批 failed/重试/幂等由 ApprovalStore 承载 | 全量 623 passed 含 `test_bug_r3_001_provider_failure.py`（e2e error_500→failed→retry→already_executed）；本轮定向 14 passed | 核销 |

## 5. 新发现问题（本轮新发现，分级）

### MINOR-01 `_REFERRER_TYPE_ORDER` 直接下标，未来扩展会 KeyError
- 位置：`console/services/secret_service.py:171`（映射定义在 `:29`）
- 现状：排序键 `_REFERRER_TYPE_ORDER[item["resource_type"]]`。当前 `secret_referrers()` 只产出 provider/mcp/channel 三种，行为正确；但任何人以后往 `secret_referrers()` 加第四类（例如 `artifact`）而忘记同步映射，查询端点会直接 500，且失败点与「加类型」的改动不同文件，容易被漏掉。
- 建议：`_REFERRER_TYPE_ORDER.get(item["resource_type"], len(_REFERRER_TYPE_ORDER))`，并对未知类型打一次 warning。

### MINOR-02 去重按 role+content 逐字比较，边界语义需记录
- 位置：`runtime/service.py:48-72`（helper）、`:503`（落盘条件）、`runtime/config_store.py:368-372`（append 过滤空 content）
- 现状（`H1..H6`、`C4` 已实测）：只比较 `role` 与 `str(content)`。两个边界：
  1. 入站 user 消息若除 `content` 外还带附件/图片等额外键（当前 `_channel_runner` 只发纯文本，故不影响现网通道），历史中同文但不同附件的 user 轮会被丢弃；
  2. `succeeded=true` 但 `final_content` 为空时，`append_session_turn` 会过滤掉空 assistant，只留一条裸 user 轮；此后用户再发同一句，该 user 轮会被兜底逻辑从历史里去掉（少一轮上下文，不影响安全与正确性）。
- 建议：比较用 `content` 的规范化结果并对非 str content 直接跳过去重；或对「成功但空回复」显式写一条占位 assistant（`final_content or ""` 不入库的现状建议在注释里点明）。

### INFO-01 referrers 无分页/上限
- `list_referrers()` 一次性返回全部引用。当前引用方是配置资源，数量级很小（三张表各一行级）；若未来单密钥被上千资源引用，响应体会变大。可在返回体加 `limit` 参数或在文档标注上限。

### INFO-02 OpenAPI 未声明 401/403/404
- 新端点只声明 200/400，实际会返回 401/403/404。与仓库既有端点（rotate/reveal/delete 同样只声明 400）一致，属既有约定；前端生成类型时需按 `ErrorEnvelope` 兜住。不构成缺陷。

### INFO-03 查询与删除之间的 TOCTOU
- 「查询无引用 → 删除前被新引用 → 删除返回 409」是可能且**正确**的：守卫以删除时点为准，UI 只需按 409 刷新。记录以免前端把 409 当异常。

### INFO-04 该端点在当前角色矩阵中等价 system_admin-only
- `shared/protocols/roles.py:79-114` 中只有 `SYSTEM_ADMIN` 含 `SECRETS_READ`（viewer 有 `channels:read` 但无 `secrets:read`），故引用方名称不会越权泄露给低权角色；与 `GET /secrets`、`:reveal` 一致。**无安全问题**。

## 6. 安全清单核验

| 项 | 结论 |
| --- | --- |
| SQL 注入 | 全部走 SQLAlchemy 参数化 `select(...).where(col == value)`，无字符串拼 SQL |
| 权限校验 | 新端点 `require_global(Permission.SECRETS_READ)`，先鉴权后查存在性（`A9` 无存在性预言机） |
| 敏感信息泄露 | 响应仅 type/id/name；实测无明文、无密文、无 nonce；匿名 401 体无数据 |
| 硬编码凭据 | 无新增；探针中的测试主密钥仅存在于测试/证据脚本 |
| 错误信息 | 404/409 文案为业务语义（密钥不存在 / 仍被引用），不含堆栈或内部路径 |
| CSRF | 只读 GET 不要求 Token；写操作沿用既有 CSRF 机制（本轮未改动） |
| 事务/一致性 | `list_referrers()` 只读不写、不审计；`delete_secret()` 守卫顺序未变 |
| N+1 | 引用查询固定 3 条语句；查询端点未批量放大 |

## 7. 复现方式（本轮证据）

```bash
cd /opt/data/projects/flash-agent/backend/flash-agent-backend
# 1) referrers 独立探针（真实迁移 + 真实 app + 真实 RBAC）
.venv/bin/python docs/evidence/final_be_r1/probe_refs_review.py      # 15/15 PASS
# 2) 重试上下文独立探针（真实 runtime + 真实 mock-llm HTTP）
.venv/bin/python docs/evidence/final_be_r1/probe_retry_review.py     # 21/21 PASS
# 3) 全量
.venv/bin/python -m pytest                                           # 623 passed, 1 skipped
# 4) 契约
cd /tmp && python /path/to/scripts/export_openapi.py \
  --output /tmp/openapi_project.json --repo-output /tmp/openapi_repo.json
diff /tmp/openapi_project.json /opt/data/projects/flash-agent/docs/contracts/openapi.json
```

证据文件：
- `docs/evidence/final_be_r1/probe_refs_review.py` + `probe_refs_stdout.txt`（15 PASS / 0 FAIL）
- `docs/evidence/final_be_r1/probe_retry_review.py` + `probe_retry_stdout.txt`（21 PASS / 0 FAIL）
- `docs/evidence/final_be_r1/pytest_full_tail.txt`（623 passed / 1 skipped / EXIT=0）
- `docs/evidence/final_be_r1/pytest_targeted.txt`（14 passed）
- `docs/evidence/final_be_r1/openapi_regen_check.txt`（82 paths，两副本 == 重导出）

## 8. 交付建议

- 可交付。MINOR-01/02 建议在下个迭代顺手修（各一行级改动），不阻塞本次发布。
- 前端对接注意：无引用时 `references=[]`（不是 404）；删除被拒时按 409 `SECRET_IN_USE` 展示 `details.references`；401/403/404 未在契约声明，错误类型请按 `ErrorEnvelope` 兜底。
