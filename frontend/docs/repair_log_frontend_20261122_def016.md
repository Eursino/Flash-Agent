# DEF-016 前端修复工程日志 —— 密钥引用如实展示

- 日期：2026-11-22
- 任务：t_2be1bc0e [修复] FlashAgent 前端 - DEF-016 密钥引用展示
- 基线：HEAD c38054f（UI-01 审查报告入库后）
- 后端依赖：t_965170f9 已交付 `GET /api/v1/secrets/{secret_id}/referrers`（权限 secrets:read，复用 secret_referrers()，与删除守卫同源）

## 1. 缺陷与根因

`SecretsView.vue:205`（基线 273 行版本）仅以显式绑定（SecretBinding）数量判定「无绑定，可安全删除」。
当密钥被 Provider / MCP / Channel 经配置字段 `secret_ref_id` 引用（无 SecretBinding 行）时，
UI 误报可安全删除，而真实后端 `delete_secret()` 会返回 409 `SECRET_IN_USE`。
根因与后端卡一致：引用事实此前无查询端点，UI 只能看到绑定表。

## 2. 修复设计（与后端契约同源）

1. **契约同步**：`npm run generate:api-types` / `generate:contract` 重生成（契约副本 sha256
   `97571543a4eb959b269db6896a8a662145dce9df9a775139db4dc574f54c2809`，与后端交接逐字节一致，82 paths）。
   新增类型别名 `SecretReferrer = SecretReferrerOut`、`SecretReferrers = SecretReferrersOut`；
   `secretsApi.referrers(id)` → `GET /secrets/{id}/referrers`。
2. **视图（SecretsView.vue）**：
   - 展开行双区块：「显式绑定（N）」表（类型/ID/purpose，空则「无显式绑定」）+
     「配置引用（N）」表（资源类型/名称/资源 ID，空则「无配置引用」）。
   - **两者皆无**才显示「无引用，可安全删除」（`canSafelyDelete = totalRefCount(row) === 0`，
     totalRefCount = 绑定数 + references_count）。
   - 有引用时展示明细 + 警示「该密钥仍被引用，删除将被服务端拒绝（409）；请先解除绑定/引用」。
   - **fail-closed**：任一来源查询失败 → 引用数显示「未知」，绝不宣称可安全删除。
   - 引用数列 = 绑定 + 配置引用合计；创建/删除/轮换后 `reloadAll()`；409 捕获 `SECRET_IN_USE`
     （旧码 `IN_USE` 修正），逐字展示后端 message。
3. **mock 镜像真实契约**（handlers/resources.ts）：
   - `computeSecretReferrers(secretId)` 扫描 providers/mcp/channels 的 `secret_ref_id`，
     GET referrers 与 DELETE 守卫**共用同一函数**（同源保证）。
   - 排序镜像后端 `_REFERRER_TYPE_ORDER`：provider→mcp→channel，再 name、resource_id 升序。
   - 响应信封 `{secret_id, references:[{resource_type,resource_id,name}], references_count}`。
   - DELETE：bindings>0 或 refs>0 均 409 `SECRET_IN_USE`（文案与真实后端逐字一致，冒烟实证）；
     404 `SECRET_NOT_FOUND`；GET /secrets 权限修正 `configs:read`→`secrets:read`。
   - db.ts 固件：sec-provider / sec-wecom（**刻意无显式绑定**，chan-wecom「企微财务机器人（Mock）」
     经 secret_ref_id 引用）/ sec-mcp / sec-unused（两来源皆空）。

## 3. 测试（新增 20 例，全量 336）

- `tests/secretReferrers.test.ts`（wire 级，11 例）：真实 MSW handlers × 真实 api client。
  断言信封键形、sec-wecom 仅配置引用、排序镜像、404 SECRET_NOT_FOUND、viewer 403 FORBIDDEN、
  409 SECRET_IN_USE 的 details.references 与 GET 逐条一致、旧码 IN_USE/NOT_FOUND 不得出现。
- `tests/secretsViewReferrers.test.ts`（视图级，9 例）：真实 SFC × Element Plus(zhCn) ×
  memory router 挂载，secretsApi spy。覆盖：仅配置引用→明细+409 警示（DEF-016 核心场景）、
  两来源皆空→可安全删除、引用数合计、fail-closed「未知」（referrers 失败 / bindings 失败两路）、
  409 逐字 message。
- **定点变异 M1**：`canSafelyDelete` 退回只看绑定（复现原缺陷）→ 视图测试 **2 failed | 7 passed**
  （核心场景 + fail-closed 变红）；备份还原 `sha256sum -c` 一致，复跑两文件 **20 passed**。

## 4. 三门禁（顺序亲跑，输出重定向只读 tail）

| 门禁 | 结果 | 证据 |
|---|---|---|
| build（vue-tsc --noEmit && vite build） | EXIT=0，✓ built in 12.63s | evidence/def016/gate_build.txt |
| vitest | EXIT=0，Test Files 18 passed，**Tests 336 passed (336)** | evidence/def016/gate_vitest.txt |
| lint（eslint .） | EXIT=0，零输出（日志 71B 仅 npm 提示） | evidence/def016/gate_lint.txt |

## 5. 真实后端冒烟（非 mock）

1. **后端探针**：`BASE_URL=http://127.0.0.1:18099 .venv/bin/python docs/evidence/def016/probe_def016_referrers.py`
   → **21 PASS / 0 FAIL**（探针自包含临时库+服务；evidence/def016/probe_real.txt）。
2. **隔离实例 + 真实浏览器**（Chrome，vite dev `VITE_USE_MOCK=false`，API 直连 18099）：
   - 临时库 alembic upgrade head + bootstrap（6 角色 + admin）+ 经真实 API 建密钥 +
     直写三表 secret_ref_id（镜像探针 add_direct_references）：wecom.bot.secret 被
     provider(pp-smoke)/mcp(mcp-smoke)/channel(ch-smoke wecom-bot) 引用；unused.smoke.key 无引用。
   - 登录→密钥页：引用数列 wecom=**3**、unused=**0**。
   - 展开 wecom：显式绑定（0）/无显式绑定 + 配置引用（3）三行明细（含 **Channel wecom-bot ch-smoke**）
     + 409 警示；无 safe-delete-hint。✅ 任务验收点「企微 bot 密钥应显示 channel 引用」达成。
   - 展开 unused：「无引用，可安全删除」。
   - 真实点击删除 wecom → 确认 → 后端 **409 Conflict**（uvicorn 访问日志实证）→
     el-message--error 逐字后端文案「密钥仍被 Provider / MCP / 通道引用，先解除引用再删除」
     （与 mock 镜像逐字一致）→ 密钥仍在列表，UI 自动 reloadAll。
   - 证据：browser_real_backend_expand.png（vision 复核通过）、smoke_wire_log.txt、seed_smoke.py、seed_out.txt。
   - 环境备注：scratch 位于 NFS，存储守卫 fail-closed 拒绝 → 按后端探针同款逃生阀
     `FA_DB_FS_GUARD_ENABLED=0` 启动隔离实例（仅临时冒烟库，不触碰生产库）。

## 6. 清理

- 冒烟用 uvicorn（18099）与 vite dev（5173）均按 PID 停止（process_manage kill）。
- 临时库 smoke.db 及 wal/shm 已删除；浏览器会话仅用于本次冒烟。
- 本轮创建容器：0。

## 7. 变更文件

```
src/api/generated/openapi.d.ts      契约重生成（+SecretReferrerOut/SecretReferrersOut 等）
src/api/generated/contract-routes.ts 契约重生成（+referrers 路由）
src/api/types.ts                    +SecretReferrer/SecretReferrers 别名
src/api/modules/secrets.ts          +secretsApi.referrers(id)
src/mocks/db.ts                     secrets 固件 4 条（sec-wecom 无绑定仅引用 / sec-unused）
src/mocks/handlers/resources.ts     +computeSecretReferrers/GET referrers/DELETE 409 双检查/权限修正
src/views/SecretsView.vue           双区块展示 + canSafelyDelete + fail-closed + 409 文案 + reloadAll
tests/secretReferrers.test.ts       新增 wire 级 11 例
tests/secretsViewReferrers.test.ts  新增视图级 9 例
docs/evidence/def016/*              门禁/探针/变异/冒烟证据 10 件
```

## 8. 已知边界（如实记录）

- 视图测试的 409 文案断言基于 mock 镜像；真实后端文案一致性由第 5 节浏览器冒烟实证（逐字相同）。
- mock 的 secret-bindings 分页 page_size=100 与真实后端一致；超大绑定量（>100）场景未覆盖（与既有实现口径一致）。
- 工程日志与证据随修复 commit 入库；未 push。