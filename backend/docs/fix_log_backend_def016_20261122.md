# 修复日志 — DEF-016 密钥引用查询端点（+ BUG-R3-001 复审 MINOR-01/02 同批核销）

- 日期：2026-11-22
- 缺陷来源：人类 Console 实测（DEF-016）+ 后端快审 R1 新发现 2 MINOR
- 工作目录：`/opt/data/projects/flash-agent/backend/flash-agent-backend`
- 契约：`GET /api/v1/secrets/{secret_id}/referrers`（新增 1 个 path，82 paths）
- 未 push（按纪律只做本地 commit）

## 1. DEF-016：密钥引用查询端点

### 1.1 现象与根因

人类实测：密钥被 Channel 经 `secret_ref_id` 引用，Console 仍显示「无绑定，可安全删除」。

- 删除本身是安全的：`delete_secret()` 双查（`SecretBinding` + `secret_referrers()`），
  被引用时返回 `409 SECRET_IN_USE`。
- 误导来源是**只读侧**：`secret_referrers()`（`console/services/secret_service.py`）此前**只被删除守卫调用**，
  没有任何查询端点；Console 只能看到显式 `SecretBinding`（`GET /api/v1/secret-bindings`），
  于是把「被 Provider/MCP/通道配置引用」误报成「无绑定」。

### 1.2 修复

| 位置 | 变更 |
|---|---|
| `console/services/secret_service.py` | 新增 `list_referrers(db, secret_id)`：复用 `secret_referrers()`（与删除守卫**同源**），密钥不存在 → `404 SECRET_NOT_FOUND`；引用按 `provider → mcp → channel` + name 稳定排序 |
| `console/api/schemas.py` | 新增 `SecretReferrerOut`（`resource_type` 枚举 provider/mcp/channel、`resource_id`、`name`）与 `SecretReferrersOut`（`secret_id`、`references`、`references_count`） |
| `console/api/routes/secrets.py` | 新增 `GET /secrets/{secret_id}/referrers`，权限 `secrets:read`（与 `GET /secrets` 同权限），只读、脱敏、不审计不写库 |

方案选择：**独立子资源端点**而不是把 `references` 内嵌进 `SecretOut`。理由：
`SecretOut` 同时用于列表/创建/轮换/reveal，内嵌会让列表每行多 3 次查询、并把只读引用
塞进写路径响应；端点方案改动面最小，且 UI 可在展开行按需拉取。

响应示例：

```json
{"data": {"secret_id": "...", "references": [
  {"resource_type": "provider", "resource_id": "pp-1", "name": "openai-prod"},
  {"resource_type": "mcp", "resource_id": "mcp-1", "name": "crm-mcp"},
  {"resource_type": "channel", "resource_id": "ch-1", "name": "wecom-bot"}],
  "references_count": 3}, "request_id": "..."}
```

### 1.3 前端对接要点（供 `t_2be1bc0e`）

- 「有引用」= `references_count > 0`；与显式绑定（`GET /api/v1/secret-bindings?secret_id=`）
  合并展示后仍为空才可显示「无引用，可安全删除」。
- 有引用时提示「删除将被服务端拒绝（409 SECRET_IN_USE）」，明细直接用 `resource_type/name/resource_id`。

## 2. BUG-R3-001 复审 MINOR-01/02 同批核销

### 2.1 MINOR-01：失败重试把同一 user 指令注入两次

审查方实测：`error_500` → 批准 failed → 恢复重试，mock-llm 收到的重试请求
`messages.roles == ["user","user"]`（同一指令两次）。根因：失败尝试走的是
「`/v1/execute` 正常返回但 `succeeded=false`」，`_execute()` 末尾无条件
`append_session_turn()` 把该 user 轮落盘；重试时 `history + messages[-1:]` 又追加同一轮。

两层修复（写入口治本 + 读入口兜底）：

| 位置 | 变更 |
|---|---|
| `runtime/service.py::_execute` | 落盘条件改为 `payload.session_key and result.succeeded` —— **失败尝试不落 user 轮**（失败既无 assistant 回复也无业务结果；失败原因由 ApprovalStore `failed` 标记 + 审计承载） |
| `runtime/service.py::drop_trailing_duplicate_user_instruction` | 读取侧兜底：拼历史前丢弃「末尾连续、与本次指令逐字相同」的 user 轮，覆盖修复前已落盘的存量会话与未来回归；`user → assistant` 正常多轮、不同文本追问均不受影响 |

### 2.2 MINOR-02：测试缺口

`tests/test_bug_r3_001_provider_failure.py` 端到端用例新增断言：
失败后会话/恢复上下文为空（无残留 user 轮）、故障请求与重试请求的 `messages` 角色序列均为
`["user"]` 且指令只出现一次、成功后会话为 `user → assistant`；
新增 `test_legacy_duplicate_user_turn_is_merged_on_retry`（存量重复轮 → 真实 `/v1/execute` →
mock-llm 只收到 1 条 user）与 helper 语义用例（正常对话不被合并）。

> 业务写副作用次数：本链路无写工具授权（`max_tool_rounds=0`），"重复工具调用"风险的
> 触发条件已被「上下文单份指令」直接消除，故以 `messages` 断言为准；写工具的跨调用去重
> （`EffectLedger` 幂等键）属另一议题，未在本卡扩围。

`docs/evidence/bug_r3_001/probe_after_fix.py` 随行为变更更新断言（失败后 `roles == []`，
并新增重试上下文/成功会话断言），重跑 **24/24 PASS**。

## 3. 验证证据（全部亲跑，证据在 `docs/evidence/def016/`）

### 3.1 真实后端探针（uvicorn + 真实 SQLite 迁移 + 真实 RBAC/CSRF）

```text
$ .venv/bin/python docs/evidence/def016/probe_def016_referrers.py
[PASS] × 21，[FAIL] × 0，EXIT=0
结论：referrers 查询与删除守卫同源，权限/404/空清单行为如实
```

覆盖：空清单 → 造 provider/mcp/channel 三条引用 → 查询返回 3 条（顺序/明细/non-plaintext）→
删除 409 且 409 的引用与查询逐条一致（同源）→ 不存在密钥 404 → viewer 403 → 未登录 401。

### 3.2 新增/扩展用例

```text
tests/test_def016_secret_referrers.py            5 passed（有引用/精确过滤/无引用可删/权限/404）
tests/test_bug_r3_001_provider_failure.py        9 passed（+2 MINOR-01 用例）
定向：test_def016 + test_bug_r3_001 + test_secrets_api + test_openapi_contract_sync
                                                 23 passed（exit 0）
```

### 3.3 变异验证（red → 还原 green）

| 变异 | 结果 |
|---|---|
| M1 `_execute` 去掉 `and result.succeeded`（失败也落 user 轮） | `test_end_to_end_provider_500_approval_failed_then_retry` **FAILED**（1 failed / 8 passed） |
| M2 去掉读取侧 `drop_trailing_duplicate_user_instruction` | `test_legacy_duplicate_user_turn_is_merged_on_retry` **FAILED**（1 failed / 8 passed） |
| M3 去掉 referrers 端点的 `secrets:read` 校验 | `test_referrers_requires_secrets_read` **FAILED**（1 failed / 4 passed） |
| M4 `list_referrers` 恒返回空清单 | `test_referrers_lists_provider_mcp_channel_and_matches_delete_guard` **FAILED**（1 failed / 4 passed） |

四例均以 `cp` 备份还原，还原后 `cmp` 逐字节一致、定向 23 passed。

### 3.4 契约同步

```text
$ .venv/bin/python scripts/export_openapi.py \
    --output ../../docs/contracts/openapi.json --repo-output docs/contracts/openapi.json
wrote .../docs/contracts/openapi.json (82 paths)
wrote .../backend/flash-agent-backend/docs/contracts/openapi.json (82 paths)
cmp → BYTE-IDENTICAL
sha256 = 97571543a4eb959b269db6896a8a662145dce9df9a775139db4dc574f54c2809（两副本同值）
```

### 3.5 全量回归

```text
$ .venv/bin/python -m pytest -o addopts="" -q --junitxml=<scratch>/junit_def016.xml
623 passed, 1 skipped, 1 warning in 476.77s   EXIT=0
junit 权威计数：tests=624 failures=0 errors=0 skipped=1 time=475.867
```

基线 617（616 passed / 1 skipped）+ 本卡新增 7 例（referrers 5 + MINOR-01 2）= 624，无回归。

## 4. 兼容性与风险

- 新增端点：无破坏性变更；`SecretOut` 未改，前端旧的密钥列表/reveal 契约不受影响。
- 行为变更（MINOR-01）：**失败尝试不再写会话历史**。影响面仅 `session_key` 路径且仅失败时：
  会话文件少一条「没人回答的 user 轮」；失败事实仍由 ApprovalStore `failed` 标记、审批列表与
  审计承载。读取侧兜底保证修复前落盘的存量会话不会重复注入。
- 权限：与 `GET /secrets` 同为 `secrets:read`（当前仅 `system_admin`），未放宽。
- 未 push；容器 0 个（本卡未创建容器）。

## 5. 全量 pytest（一次）

```text
$ .venv/bin/python -m pytest -o addopts="" -q --junitxml=<scratch>/junit_def016.xml
623 passed, 1 skipped, 1 warning in 476.77s   EXIT=0
junit：tests=624 failures=0 errors=0 skipped=1 time=475.867
```

日志 `docs/evidence/def016/pytest_full.log`，junit `docs/evidence/def016/junit_def016.xml`。
