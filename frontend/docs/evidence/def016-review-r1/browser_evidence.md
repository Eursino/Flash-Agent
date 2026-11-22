# DEF-016 前端终审 —— 本轮（frontend_reviewer 独立会话）真实后端 + 浏览器证据

实例：`uvicorn console.main:app --host 127.0.0.1 --port 18100`
- DB：`sqlite:////opt/data/profiles/frontend_reviewer/cache/scratch/def016/console.db`（本轮新库，alembic 0001→0006 + bootstrap admin）
- `FA_DB_FS_GUARD_ENABLED=0`（NFS 逃生阀，与实现方探针同口径）、`FA_ALLOWED_ORIGINS=http://127.0.0.1:5173,http://localhost:5173`
- 前端：`vite --host 127.0.0.1 --port 5173`，`VITE_USE_MOCK=false VITE_API_BASE_URL=http://127.0.0.1:18100`
  （浏览器与后端同为 `127.0.0.1`：cookie 忽略端口，跨主机名会被 SameSite 拦下 → 首轮 `localhost:5173` 登录后 `/auth/me` 401，属环境工件，换同主机名后正常）

## 1. 种子（全部走真实 HTTP API，未直插库）
```
created wecom.bot.secret -> f4618224-80d6-4013-9119-f2d6852a3ccf
created unused.demo.key  -> 2673aa49-babe-452f-a301-fbf6ff25930a
POST /api/v1/channels {"name":"wecom-bot","channel_type":"wecom","secret_ref_id":<wecom>} -> 201
  channel id = a279d840-636c-430a-a44d-b645f41e7ff6
GET /api/v1/secrets/<wecom>/referrers  -> 200 {"secret_id":...,"references":[{"resource_type":"channel","resource_id":"a279d840-...","name":"wecom-bot"}],"references_count":1}
GET /api/v1/secrets/<unused>/referrers -> 200 {"secret_id":...,"references":[],"references_count":0}
```

## 2. 列表页引用数列（真实后端数据）
```
ref-count-f4618224-...=1
ref-count-2673aa49-...=0
```

## 3. 展开行 DOM innerText（逐字）
wecom.bot.secret（`[data-test=secret-expand-f4618224-80d6-4013-9119-f2d6852a3ccf]`）：
```
显式绑定（0）
无显式绑定
配置引用（1）
资源类型
名称
资源 ID
Channel
wecom-bot
a279d840-636c-430a-a44d-b645f41e7ff6
该密钥仍被引用，删除将被服务端拒绝（409）；请先解除绑定/引用
```
断言：`safe-delete-hint` 不存在（false）；`in-use-hint` 文案如上。

unused.demo.key（`[data-test=secret-expand-2673aa49-babe-452f-a301-fbf6ff25930a]`）：
```
显式绑定（0）
无显式绑定
配置引用（0）
无配置引用无引用，可安全删除
```
断言：`safe-delete-hint` = 「无引用，可安全删除」。

## 4. 删除被引用密钥 → 409 如实展示
确认框文案：`确认删除 Secret「wecom.bot.secret」？被 Provider / MCP / Channel 等引用时将拒绝删除。`
toast（`.el-message`）：`密钥仍被 Provider / MCP / 通道引用，先解除引用再删除`（与后端 message 逐字一致）
删除后列表仍含 `wecom.bot.secret`（True）。

## 5. 删除无引用密钥 → 成功
toast：`已删除`；列表不再含 `unused.demo.key`（False），`wecom.bot.secret` 仍在。

## 6. fail-closed：强制 `/referrers` 失败（页面内 XHR 故障注入，仅影响 referrers）
展开行 DOM：
```
显式绑定（0）
无显式绑定
配置引用（?）
配置引用未知
引用查询失败，无法确认是否可安全删除：配置引用查询失败
```
断言：`safe-delete-hint` 计数 0；`refs-error-hint` 1 条；引用数列 `未知`。

## 7. 后端访问日志（uvicorn 输出摘录）
```
GET /api/v1/secrets?page=1&page_size=20                                  200 OK
GET /api/v1/secret-bindings?page=1&page_size=100                         200 OK
GET /api/v1/secrets/f4618224-.../referrers                               200 OK
GET /api/v1/secrets/2673aa49-.../referrers                               200 OK
DELETE /api/v1/secrets/f4618224-...                                      409 Conflict
GET /api/v1/secrets?page=1&page_size=20                                  200 OK   ← 409 后 reloadAll
GET /api/v1/secret-bindings?page=1&page_size=100                         200 OK
GET /api/v1/secrets/f4618224-.../referrers                               200 OK
GET /api/v1/secrets/2673aa49-.../referrers                               200 OK
```

## 8. 审批主流程冒烟
`/channels/a279d840-.../approvals`：页面正常挂载（写操作审批页、状态筛选、空表「暂无待审批的写任务」），
`GET /channels/{id}` 200；`GET /channels/{id}/approvals?...` 409 `CHANNEL_RUNTIME_NOT_FOUND`
→ 本轮新库无 Runtime 绑定，页面把后端错误原样展示 + 「重试」，属环境工件（非回归）。
