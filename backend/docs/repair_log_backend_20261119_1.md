# 后端第 1 轮审查阻塞项 —— 修复工程日志

> 对应任务：`t_2459b120`（[修复] 后端第 1 轮审查阻塞项 B-01~03 / C-01~04 / M-01~11）
> 审查报告：`docs/code_review_report_backend_20261119_1.md`（approved=false，3 BLOCKER / 4 CRITICAL / 11 MAJOR）
> 原则：只改后端业务代码；不改前端；不 push；不删除/伪造 `tests/e2e/artifacts` 既有证据。

本文件按修复顺序**边修边记**，记录：改了什么、为什么这样改、可复现证据在哪里。
最终提交的「修复对照」章节另见审查报告追加章节。

---

## 0. 复现探针与基线

| 项 | 说明 |
|---|---|
| 探针脚本 | `scripts/probes/probe_fix_evidence.py`（真实 uvicorn + httpx 走 TCP，不做断言只记录） |
| 修复前输出 | `docs/evidence/b01_b02_b03_before.json`（在 commit `b9a9c3d` 的独立 worktree 上运行） |
| 修复后输出 | `docs/evidence/b01_b02_b03_after.json`（在修复工作树上运行） |
| 运行方式 | `.venv/bin/python scripts/probes/probe_fix_evidence.py --root <repo> --label before\|after` |

修复前（基线，与审查报告 §4 完全一致）：

```
B-01 unknown user        -> 500 {"code":"INTERNAL_ERROR","message":"VerificationError: Decoding failed"}
B-02 GET /nodes (scoped) -> ["node-a","node-b"]   而 GET /nodes/node-b -> 403（列表/详情自相矛盾）
B-03 POST /v1/execute    -> 200（真实执行，无 token）
     POST /v1/drain      -> 200 {"draining": true}
     POST /actions/restart -> 无 token 执行了 stop+start（backend_calls ["stop","start"]）
```

---

## 1. B-01 登录未知用户名 500 + 异常文本泄漏（账号可枚举）

### 改动
| 文件 | 内容 |
|---|---|
| `console/security/passwords.py` | `verify_password` 捕获改为 `(VerificationError, InvalidHashError, InvalidHash)`；新增 `dummy_password_hash()`（`functools.lru_cache` + `hash_password(secrets.token_urlsafe(32))`）与 `verify_dummy_password()`；`needs_rehash` 同样兜住 `InvalidHash` |
| `console/services/auth_service.py` | 未知用户分支改为调用 `verify_dummy_password(password)`，不再使用手工拼接的非法哈希 |

### 结论与证据
- 根因：手工拼接哈希的解码阶段即失败 → 抛 `argon2.exceptions.VerificationError`（`VerifyMismatchError` 的父类），
  而旧代码只捕获 `VerifyMismatchError`/`InvalidHashError`，于是 500。
- 现在未知用户与"存在但口令错"走同一条真实 Argon2 校验路径（`m=64MiB,t=3,p=4`），
  耗时比实测 1.00（`existing 0.0610s / missing 0.0611s`）。
- 新增用例：`tests/test_auth_rbac.py::test_login_unknown_username_is_401_invalid_credentials`、
  `::test_verify_password_swallows_malformed_hash`、`::test_login_timing_unknown_vs_existing_user_within_ratio`。
- 修复后真实 HTTP：`401 {"code":"INVALID_CREDENTIALS"}`，响应体不再含 `VerificationError` / `argon2` / `Decoding failed`。

## 2. B-02 `/nodes` 列表未做 scope 过滤

### 改动
| 文件 | 内容 |
|---|---|
| `console/security/rbac.py` | 新增结构性助手 `visible_runtime_ids()` / `visible_node_ids()` / `_grants_with()`：只统计**持有对应读权限**的授权；Node 可见性由其下 Runtime 推导，与 `resolve_node_scope_chain()` 语义一致 |
| `console/api/routes/fleet.py` | 删除路由内的重复实现，`list_nodes` 应用 `visible_node_ids()` 过滤；`list_runtimes` 复用同一助手 |

### 结论与证据
- 设计要点：`None`（全局可见）与 `[]`（无任何可见资源）严格区分；过滤用 `Node.id.in_(allowed or ["__none__"])`。
- 新增用例：`tests/test_console_api.py::test_node_list_respects_runtime_scope`（runtime-scope viewer
  列表只见 node-a、详情 node-b 403 —— 列表与详情结论一致）、`::test_node_list_global_admin_sees_all`。
- 修复后真实 HTTP：`GET /nodes -> ["node-a"]`，`GET /nodes/node-b -> 403 FORBIDDEN`。

## 3. B-03 Runtime/Node 管理口无鉴权 + compose 发布到宿主

### 改动
| 文件 | 内容 |
|---|---|
| `shared/protocols/internal_auth.py`（新增） | 统一 fail-closed 口径：口令已配置→常量时间比较；口令缺失→拒绝，仅 `FA_ALLOW_INSECURE_INTERNAL=1/true/yes` 放行 |
| `runtime/service.py` | `/v1/execute`、`/v1/drain` 改用 `_require_internal_token()`；401 带 `WWW-Authenticate` |
| `node/service.py` | `/actions/{action}` 改用 `_require_action_token()`；**同时补 M-10 归属校验**（见 §12） |
| `node/backends.py` | **M-10**：`normalize_docker_api_url()` 强制 TLS（`tcp://host:2376` → `https://host:2376`，`http://`/`unix:`/`docker.sock` 一律 `BackendUnavailable`） |
| `deploy/docker-compose.yml` | `FA_RUNTIME_INTERNAL_TOKEN` / `FA_NODE_ACTION_TOKEN` 用 `${VAR:?}` 强制注入；runtime/node 由 `ports:` 改为 `expose:`（不再发布到宿主） |
| `deploy/.env.example`（新增） | 记录两个必需口令与 TLS 要求 |

### 结论与证据
- 旧写法 `if token and x_token != token` 在口令为空时**整段校验被短路**，等价于"忘配口令 = 全网无鉴权"；
  现在口令缺失也拒绝，误配置只会导致不可用，不会导致裸奔。
- 新增用例（`tests/test_node_supervisor.py`）：`test_runtime_execute_requires_token_when_not_configured`、
  `test_runtime_execute_rejects_wrong_token`、`test_runtime_insecure_flag_must_be_explicit`、
  `test_node_action_requires_token`、`test_node_action_rejects_wrong_token`、`test_docker_backend_requires_tls`。
- 既有 3 条 Node HTTP 用例改为显式注入口令（原先依赖"无口令即放行"的不安全默认）。
- E2E harness 显式设置 `FA_RUNTIME_INTERNAL_TOKEN` 并携带 `X-Runtime-Token`。
- 修复后真实 HTTP：`/v1/execute`、`/v1/drain`、`/actions/restart` 均 401 且 `backend_calls == []`（未触达容器）。
