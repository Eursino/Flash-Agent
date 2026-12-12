# 03 · 前端部署

前端是纯静态产物（Vue 3 + Vite 7 + Element Plus），没有服务端。部署 = 构建 `dist/` + 静态托管（推荐 nginx）+ 反代 `/api/v1`。

> **审校基线**：本章由 frontend_dev 于 2026-11-20 在前端 HEAD `2c88330` 上逐条复核并端到端实测：
> `npm ci` + 三次生产构建、vitest 215/215、同源反代与跨源 `vite preview` 两条路径对真实 Console
> （fadoc 环境：2 Node + 3 Runtime online）完成登录/列表/写操作/CSRF/Origin/WS/登出全链路验证。
> 本机无 nginx 二进制，nginx 配置按**语义等效的 Node 反代**逐项实测（SPA fallback、缓存头、MIME、
> `/api/v1` 转发、WS upgrade 透传）；nginx 配置本身为标准语法，未在真实 nginx 上跑过，如实标注。

---

## 1. 构建环境

| 项目 | 要求 | 本机实测 |
|---|---|---|
| Node.js | `>= 20.19.0`（`package.json` 的 `engines`） | **v26.12.1** ✅ |
| npm | 随 Node 提供 | **12.0.2** |
| 包管理 | npm（仓库已提交 `package-lock.json`，**用 `npm ci`**） | `npm ci` EXIT=0 ✅ |

```bash
cd frontend/flash-agent-frontend
node -v && npm -v
npm ci          # 仓库有 package-lock.json，优先 npm ci（可复现安装）
```

> 本机 npm registry 可达（`npm ping` → pong），依赖安装正常。
> 若你的测试服务器不能出网，请在能出网的机器上 `npm ci` 后把整个 `node_modules` 一起同步，
> 或使用内部 npm 镜像。

---

## 2. 环境变量（共 4 个 VITE_*）

前端只认 `VITE_` 前缀变量（`src/vite-env.d.ts` 声明全集，构建期注入，**改完必须重新 build**）：

| 变量 | 建议值（生产） | 说明 |
|---|---|---|
| `VITE_API_BASE_URL` | 留空 | **不含** `/api/v1` 前缀；留空 = 同源相对路径（推荐，nginx 反代）。跨源直连时填 Console 完整源，如 `http://localhost:8000` |
| `VITE_USE_MOCK` | `false` | 是否启用 MSW Mock 层；生产构建里被**硬关闭**（见 §3.1） |
| `VITE_WS_URL` | 留空 | 后端**没有**浏览器侧 `/ws/events` 端点（V1 缺口）。真实后端模式下**仅当显式配置本变量才尝试 WS**，否则有界轮询为权威通道；不要乱填 |
| `VITE_DEMO_PASSWORD` | 不设置 | **仅 Mock 模式**使用的演示口令（`src/mocks/db.ts` 种子账号、登录页演示提示）。生产无 Mock，此变量无效；**不要**把真实口令写进任何 VITE_ 变量（会打进 bundle 公开可见）。Mock 场景下值含 `#` 必须加引号（dotenv 否则截断） |

判定规则（`src/api/client.ts` `useMock()`，原文）：

```ts
export function useMock(): boolean {
  if (import.meta.env.PROD) return false        // 生产硬门控
  const explicit = import.meta.env.VITE_USE_MOCK
  if (explicit === 'true') return true
  if (explicit === 'false') return false
  return !import.meta.env.VITE_API_BASE_URL     // 未设置时：有 API 地址 → 真实后端，否则 Mock
}
```

生产环境配置模板：

```bash
# .env.production
VITE_API_BASE_URL=
VITE_USE_MOCK=false
VITE_WS_URL=
```

> ⚠ `.gitignore` 忽略 `.env` 与 `.env.*`（仅保留 `.env.example`）：**`.env.production` 不进仓库**，
> 每台构建机都要自行创建。`cp .env.example .env.production` 后按上表修改即可
> （`.env.example` 里的 `VITE_DEMO_PASSWORD` 示例行生产可删可留，无效果）。

### 2.1 ⚠ vite.config.ts 没有 server.proxy —— dev/preview 都不代理 /api

`vite.config.ts` 只有 `plugins`（vue、Element Plus 按需、`stripMockServiceWorker`）与 `build` 配置，
**没有任何 `server.proxy` / `preview.proxy`**。因此对真实后端只有两条路：

| 路径 | 做法 | 适用 |
|---|---|---|
| **A. 同源反代（推荐）** | `VITE_API_BASE_URL` 留空构建，nginx（或等效反代）托管 dist 并把 `/api/v1` 转给 Console | 测试/生产部署，Cookie/CSRF 天然可用，无 CORS 限制 |
| **B. 跨源直连（受限）** | `VITE_API_BASE_URL=http://<console-host>:<port>` 构建，静态托管与 API 不同源 | 仅临时联调；受 CORS 白名单与 SameSite 限制，见 §5.3 |

**实测故障证据**（路径 A 的产物误用 `vite preview` 直接打开）：

```
$ npm run preview        # vite preview --port 4173 --strictPort，无代理
$ curl -s -D- http://localhost:4173/api/v1/auth/me
HTTP/1.1 200 OK
Content-Type: text/html          ← SPA fallback 把 index.html 当 API 响应返回！
<!doctype html>...
```

axios 期望 JSON 却拿到 HTML → 登录页白屏/报错。**`vite preview` 只适合配合跨源 base（路径 B）
或纯 Mock 预览；同源产物必须经反代访问。**

---

## 3. 构建

```bash
cd frontend/flash-agent-frontend
cp .env.example .env.production   # 按 §2 填写（同源部署：模板三行留空/false 即可）
npm run build
```

`npm run build` = `vue-tsc --noEmit && vite build`（**类型检查不通过就不会产出产物**）。

实测输出（frontend_dev 复跑，与 backend_dev 首测产物哈希一致）：

```
dist/assets/index-DwHzrZzS.js        23.69 kB │ gzip:   8.42 kB
dist/assets/vendor-BD7WPW2A.js      173.74 kB │ gzip:  66.24 kB
dist/assets/element-plus-BkT02ruZ.js 1,074.24 kB │ gzip: 338.64 kB
(!) Some chunks are larger than 500 kB after minification. ...
✓ 1796 modules transformed.
✓ built in 11.95s
```

> 那个 chunk 体积告警是 element-plus 全量引入的已知体量问题（前端遗留项 MINOR-5，按需引入列后续），
> **不是错误**，构建成功。`build.target=es2022`、`chunkSizeWarningLimit=500`、
> manualChunks 拆 `element-plus` / `vendor`（vue/vue-router/pinia/axios）。

### 3.1 验证「生产包无 MSW」（三层门控）

代码里做了**三层**保证：

1. `src/api/client.ts` `useMock()` 在 `import.meta.env.PROD` 下直接 `return false`；
2. `src/main.ts` 仅当 `import.meta.env.DEV && useMock()` 才**动态 import** `mocks/browser`
   （Vite 静态消除 DEV 分支，MSW 运行时代码不进生产 bundle）；
3. `vite.config.ts` 插件 `stripMockServiceWorker`（`apply: 'build'`）在 `closeBundle` 阶段删除
   `dist/mockServiceWorker.js`（`public/` 里唯一文件就是它，否则会被原样拷进 dist）。

实测校验命令（都应为空输出/0）：

```bash
cd frontend/flash-agent-frontend
find dist -name "*mock*" -o -name "*msw*"          # 无输出 = 通过
grep -rl "mockServiceWorker" dist/ | wc -l         # 0 = 通过
grep -rl "setupWorker" dist/ | wc -l               # 0 = 通过
```

实测结果（2026-11-20 复跑）：

```
$ ls dist
assets  index.html
$ find dist -name "*mock*" -o -name "*msw*" | wc -l
0
$ grep -rl "mockServiceWorker" dist/ | wc -l
0
$ grep -rl "setupWorker" dist/ | wc -l
0
```

浏览器侧同步验证：生产包登录后 F12 Console **零** MSW 日志（无 `[MSW]` 前缀输出）。

### 3.2 产物清单

```
dist/                     # 实测 65 个 assets 文件，共 2.1 MB
├── index.html            # 入口，引用带哈希的 assets
└── assets/
    ├── index-<hash>.js          # 主包
    ├── vendor-<hash>.js         # vue/router/pinia/axios
    ├── element-plus-<hash>.js   # UI 库（最大 chunk）
    ├── <ViewName>-<hash>.js     # 路由级代码分割（18 个页面按需加载）
    ├── <ViewName>-<hash>.css
    └── index-<hash>.css
```

---

## 4. 静态资源部署（nginx 示例）

```bash
sudo rsync -a --delete frontend/flash-agent-frontend/dist/ /opt/flash-agent/frontend-dist/
```

nginx 配置（可与 02 章的 Console 反代合并成一个 server 块）：

```nginx
server {
    listen 443 ssl http2;
    server_name fa.example.com;

    ssl_certificate     /etc/nginx/certs/fa.crt;
    ssl_certificate_key /etc/nginx/certs/fa.key;

    root /opt/flash-agent/frontend-dist;
    index index.html;
    include /etc/nginx/mime.types;      # 必须：module script 强制 MIME 校验，见 §9.4
    default_type application/octet-stream;

    # 可选：压缩（产物 gzip 后体积见 §3，element-plus 1.07MB → 339KB）
    gzip on;
    gzip_types text/css application/javascript application/json image/svg+xml;
    gzip_min_length 1024;

    # SPA 路由：刷新深链不 404
    location / {
        try_files $uri $uri/ /index.html;
    }

    # 带内容哈希的静态资源可长缓存（发版换哈希，旧缓存自然失效）
    location /assets/ {
        expires 30d;
        add_header Cache-Control "public, immutable";
    }

    # index.html 不缓存，保证发版后立刻生效（深链 fallback 内部重写到这也命中此规则）
    location = /index.html {
        add_header Cache-Control "no-cache, no-store, must-revalidate";
    }

    # ---- 管理面 API（/api/v1/* 全部：auth/nodes/runtimes/configs/backups/...）----
    location /api/ {
        proxy_pass http://127.0.0.1:18000;
        proxy_http_version 1.1;
        proxy_set_header Host              $host;
        proxy_set_header X-Real-IP         $remote_addr;
        proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        client_max_body_size 2m;
        proxy_read_timeout 120s;
    }

    # ---- 设备控制通道（仅当设备也走 nginx 时才需要）----
    # Runtime / Node 的 WSS 是设备侧长连接；若设备直连 console:18000 可删掉这段。
    # 前缀比 /api/ 更长，nginx 最长前缀匹配会优先命中这里。
    location /api/v1/control/connect/ {
        proxy_pass http://127.0.0.1:18000;
        proxy_http_version 1.1;
        proxy_set_header Upgrade    $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host       $host;
        proxy_set_header X-Real-IP  $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 3600s;      # 长连接：必须大于离线阈值 45s 的若干倍
        proxy_send_timeout 3600s;
    }
}
```

**WebSocket 反代三个必要项**（少任何一个都会在握手阶段失败）：

1. `proxy_http_version 1.1;`
2. `proxy_set_header Upgrade $http_upgrade;`
3. `proxy_set_header Connection "upgrade";`

浏览器侧没有 WebSocket（见 §2 `VITE_WS_URL` 与 §7），因此 `/api/v1/control/connect/` 这段**只服务设备**。

**实测佐证**（语义等效 Node 反代，转发 upgrade 头到真实 Console）：

```
# 未带设备凭证经反代发起 WS 握手 → 上游返回 HTTP 403（而不是 404/400）
# 说明 upgrade 请求确实透传到了控制通道端点 /api/v1/control/connect/{node|runtime}
# 带正确 X-Device-Credential 的设备连接由 04/05 章验证（fadoc 环境 2 Node + 3 Runtime 全部 control_connected=true）
```

### 4.1 缓存策略（为什么这样配）

| 资源 | 策略 | 原因 |
|---|---|---|
| `/assets/*`（内容哈希文件名） | `public, immutable` + 30d | 内容变 → 哈希变 → URL 变，长缓存不会拿到旧内容 |
| `index.html` | `no-cache, no-store, must-revalidate` | 入口必须每次校验，否则发版后用户仍加载旧哈希引用 → 资源 404 白屏 |
| `/api/*` | 不加缓存头（后端默认 `Cache-Control: no-store`） | 动态数据 |

实测响应头（等效反代）：

```
GET /assets/index-DwHzrZzS.js → 200  Content-Type: application/javascript; charset=utf-8
                                     Cache-Control: public, max-age=2592000, immutable
GET /index.html               → 200  Cache-Control: no-cache, no-store, must-revalidate
GET /runtimes（深链刷新）      → 200  SPA fallback 返回 index.html，页面正常渲染
```

### 4.2 请求体大小

nginx `client_max_body_size 2m` 是**实际生效**的上限。后端 `FA_MAX_REQUEST_BODY_BYTES`
默认 1 MiB，但注意：**HEAD 代码只声明了该配置项，尚未实现统一的请求体限制中间件**
（`console/config.py:55`，全仓库无消费点），不要依赖它做 413 防护；大请求实际由 nginx 与各端点自身约束。

---

## 5. Cookie / CSRF / Origin（同源与跨源）

### 5.1 会话与 Cookie 事实（后端实测）

登录 `POST /api/v1/auth/login` 响应同时下发两个 Cookie（实测 Set-Cookie）：

| Cookie | 用途 | 标志（实测） |
|---|---|---|
| `fa_session` | 会话凭证 | `HttpOnly`（JS 不可见）、`SameSite=Lax`、`Path=/`；`Secure` 取决于 `FA_COOKIE_SECURE`（默认 false） |
| `fa_csrf` | CSRF 双提交令牌 | **非 HttpOnly**（前端要读）、`SameSite=Lax`、`Path=/` |

- 会话 TTL 默认 8h（`FA_SESSION_TTL_SECONDS`）；过期后 API 401，前端跳登录页。
- **`FA_ENV=production` 时强制 `FA_COOKIE_SECURE=true`**，否则 Console 启动直接失败
  （`console/config.py:92`）——生产必须 HTTPS。
- `SameSite=Lax` 为代码硬编码，不可配置。
- 登录响应体同时带 `data.csrf_token`（curl 脚本可从 body 提取，见 §6）。

### 5.2 同源部署（推荐）常见问题

| 现象 | 原因 | 处理 |
|---|---|---|
| 登录成功后立刻 401 | Cookie 没被浏览器保存/发送：`Secure` 与访问协议不匹配，或反代丢 Cookie | http 环境 `FA_COOKIE_SECURE=false`；https 必须 `true`；检查反代未改写 `Set-Cookie` |
| 写操作 403 `CSRF_INVALID` | 没带 `X-CSRF-Token`，或带了旧值 | 前端已实现双提交（见下）；curl 脚本要从登录响应/`fa_csrf` Cookie 取令牌 |
| 写操作 403 `ORIGIN_NOT_ALLOWED` | 请求 `Origin` 不在 `FA_ALLOWED_ORIGINS` | 把真实 Origin（含协议/端口，无尾斜杠）加进后端环境变量。**注意：浏览器对同源 POST 也会带 Origin**，所以即使同源部署，`FA_ALLOWED_ORIGINS` 也必须包含实际访问源（compose 下写在 `deploy/.env` 的 `FA_ALLOWED_ORIGINS`，compose 默认回退只有 `http://localhost:5173,http://localhost:8000`） |
| 登录后刷新又掉线 | 同上 Secure 问题，或会话过期（8h） | 核对协议与 `FA_COOKIE_SECURE` |
| 上传/大请求 413 | nginx `client_max_body_size` 太小 | nginx 设 2m（后端声明上限 1 MiB 但未实现强制，见 §4.2） |

> ⚠ 旧版文档此处误写错误码 `ORIGIN_REJECTED`，**实际代码为 `ORIGIN_NOT_ALLOWED`**
> （`console/api/middleware.py`，已实测复现 403）。

前端的 CSRF/幂等实现（`src/api/client.ts`）：

- 非安全方法（POST/PUT/PATCH/DELETE）自动带 `X-CSRF-Token`，值优先取 `fa_csrf` Cookie，
  回退 `sessionStorage(fa_csrf_token)`，再回退内存；
- 写操作自动生成 `Idempotency-Key`（后端对 `/runtimes/{id}/operations`、`/runtimes/{id}/tests`、
  `/runtimes/{id}/config:apply`、群组写操作**强制要求**，缺失 → 400 `IDEMPOTENCY_KEY_REQUIRED`，已实测）；
- axios `withCredentials=true`、timeout 30s；401 → 会话过期处理器跳 `/login?redirect=...`（已实测）。

**UI 写操作实测**（同源反代，备份创建）：浏览器自动附带 `X-CSRF-Token` 与 `Idempotency-Key`
两个请求头，`POST /api/v1/backups` → 201，列表立即出现新备份文件。

### 5.3 跨源直连（路径 B）的边界 —— 实测结论

`VITE_API_BASE_URL` 指向另一源时（如页面 `http://localhost:5173` → API `http://localhost:8000`）：

1. **CORS**：后端 `CORSMiddleware` `allow_credentials=true`、`allow_origins=FA_ALLOWED_ORIGINS`
   （回显具体源，非 `*`）、`allow_methods=GET/POST/PATCH/DELETE/OPTIONS`、
   `allow_headers=Accept,Accept-Language,Content-Language,Content-Type,Idempotency-Key,X-CSRF-Token,X-Request-ID`。
   前端源必须加进 `FA_ALLOWED_ORIGINS`，否则预检/写操作被拒。
2. **SameSite=Lax 的「同站」红利**：Lax 按**站点**（协议+注册域）而非端口判断。
   `localhost:5173` 与 `localhost:8000` 同站 → Cookie 正常发送，**实测登录/列表/写操作全部成功**。
   但**跨站**（不同主机名，如 `fa.example.com` → `api.example.com`）Cookie 一律不带 → 跨源直连不可用，
   必须走同源反代。
3. **⚠ 跨源模式的功能限制（实测）**：
   - `allow_headers` **不含 `If-Match`** → 配置草稿编辑（乐观锁 PATCH 带 `If-Match`）预检直接失败
     （实测浏览器 `TypeError: Failed to fetch`，请求到不了业务处理器）；
   - `allow_methods` **不含 PUT**（当前前端视图层无 PUT 调用，暂无实际影响，但属白名单缺口）。
   - 结论：**跨源直连只适合临时联调；正式部署用同源反代**（无预检、无白名单限制）。
4. `vite preview` 默认端口 **4173 不在后端默认 Origin 白名单**（默认只有 5173/8000）。
   用 preview 做跨源联调时要么 `npx vite preview --port 5173`，要么把 4173 加进 `FA_ALLOWED_ORIGINS`。

---

## 6. 与 Console 的集成验证

按顺序执行，全部通过即前端接入完成。（以下命令已在 fadoc 真实 Console 上逐条复跑，
仅把 `https://fa.example.com` 换成本机反代地址；`Origin` 必须在 `FA_ALLOWED_ORIGINS` 内。）

```bash
# 1) 静态资源可访问
curl -sI https://fa.example.com/ | head -3
curl -s https://fa.example.com/ | grep -o '<title>[^<]*</title>'
# 期望：<title>FlashAgent Console</title>

# 2) API 反代可达（未登录应为 401 JSON，而不是 502/404/HTML）
curl -s -o /dev/null -w '%{http_code}\n' https://fa.example.com/api/v1/auth/me
# 期望：401

# 3) 登录（Origin 必须是真实前端 Origin）
curl -s -c /tmp/fa.cookies -X POST https://fa.example.com/api/v1/auth/login \
  -H 'Content-Type: application/json' -H 'Origin: https://fa.example.com' \
  -d '{"username":"admin","password":"<你的口令>"}'
# 期望：200，Set-Cookie: fa_session(HttpOnly)/fa_csrf，body 含 data.csrf_token

# 4) 带 Cookie 访问受保护接口
curl -s -b /tmp/fa.cookies https://fa.example.com/api/v1/auth/me
# 期望：200，data.username=admin

# 5) 写操作（验证 CSRF 链路）——从登录响应取 csrf_token
CSRF=$(curl -s -c /tmp/fa.cookies -X POST https://fa.example.com/api/v1/auth/login \
  -H 'Content-Type: application/json' -H 'Origin: https://fa.example.com' \
  -d '{"username":"admin","password":"<你的口令>"}' | sed -n 's/.*"csrf_token":"\([^"]*\)".*/\1/p')
curl -s -b /tmp/fa.cookies -X POST https://fa.example.com/api/v1/backups \
  -H "X-CSRF-Token: $CSRF" -H 'Origin: https://fa.example.com'
# 期望：201，data.id 为备份 UUID、data.file_path 形如 /data/backups/flash_agent_console-<时间戳>-<短码>.db

# 6) 负例（应被拒绝，验证安全链路真的生效）
curl -s -b /tmp/fa.cookies -X POST https://fa.example.com/api/v1/backups \
  -H 'Origin: https://fa.example.com'                       # 缺 CSRF → 403 CSRF_INVALID
curl -s -b /tmp/fa.cookies -X POST https://fa.example.com/api/v1/backups \
  -H "X-CSRF-Token: $CSRF" -H 'Origin: http://evil.example' # 坏 Origin → 403 ORIGIN_NOT_ALLOWED

# 7) 登出
curl -s -b /tmp/fa.cookies -X POST https://fa.example.com/api/v1/auth/logout \
  -H "X-CSRF-Token: $CSRF" -H 'Origin: https://fa.example.com'
# 期望：200；随后 /auth/me → 401
```

浏览器侧要点（均已实测 ✅）：

1. 打开站点，未登录访问任意页 → 路由守卫重定向 `/login?redirect=...`；
2. 登录后总览显示真实数据（fadoc 环境：**3 个 Runtime online、2/2 Node online**）；
3. F12 → Network：`/api/v1/*` 均为 200，**没有**跨域错误；写请求自动带 `X-CSRF-Token` + `Idempotency-Key`；
4. F12 → Application → Cookies：存在 `fa_session`（HttpOnly ✅，`document.cookie` 读不到）与 `fa_csrf`（可读）；
5. F12 → Console：**零** `mockServiceWorker`/`[MSW]` 日志（生产包无 MSW）；
6. 深链刷新（如 `/runtimes`）不 404，页面正常渲染（SPA fallback）；
7. Runtime 详情页观察 Network：只有周期性 REST 轮询（约 2s 一次，有界 ~150 次），**无 WS 连接尝试**
   （未设 `VITE_WS_URL` 时前端根本不发起 WS，见 §7）；
8. 退出登录 → Cookie 清空 → 回到登录页。

**跨源路径 B 的补充验证**（`npx vite preview --port 5173` + `VITE_API_BASE_URL=http://localhost:8000`）：
登录/总览/备份创建全部成功（CORS 预检 200、Cookie 同站发送）；带 `If-Match` 的 PATCH 预检失败（§5.3 预期限制）。

---

## 7. 前端在 V1 的能力缺口（必须知道，避免误判为故障）

| 能力 | 现状 | 表现 |
|---|---|---|
| 浏览器侧实时事件推送 `/api/v1/ws/events` | **V1 不交付**（后端只有设备控制 WS `/api/v1/control/connect/{node\|runtime}`） | 前端显式降级：未设 `VITE_WS_URL` 时**不尝试 WS**（实测零连接），有界轮询（`useJobWatch`，2s × 150 次 ≈ 5 分钟）为权威通道；页面数据"慢一拍"不是断线 |
| MCP stdio 传输 | **V1 不交付**（后端 Schema 层直接拒绝） | UI 只能建 http 传输的 MCP Server |
| 配置跨 Runtime 批量下发 | 通过发布 + 逐 Runtime `config:apply` | 群组发布/灰度有接口，UI 流程按 07 章操作 |

`src/utils/jobEvents.ts` 的 WS 地址推导（`wsUrl()`）：显式 `VITE_WS_URL` >
http base 换 ws 协议 + `/ws/events`（**此分支不带 `/api/v1`**）> 同源 `ws(s)://<host>/api/v1/ws/events`。
由于后端缺口，真实后端模式下只有显式配置 `VITE_WS_URL` 才会走 WS 分支（`jobEvents.ts:104` 门控）。

> 前端的 `CapabilityUnavailableError`（`src/api/client.ts`）就是为"后端接口未就绪"准备的：
> 遇到 501 会明确显示「后端能力未就绪」，不会用 Mock 假装成功。

---

## 8. 浏览器兼容与最小分辨率

| 项 | 结论 | 依据 |
|---|---|---|
| 构建目标 | `es2022`（`vite.config.ts` `build.target`） | 不支持 IE；需要原生 ES2022 语法支持 |
| 运行时 API | 用到 `Array.prototype.at`（`MetricsLogsView.vue`）等 | Chrome/Edge ≥ 94、Firefox ≥ 93、Safari ≥ 16.4 |
| 框架下限 | Vue 3 依赖 `Proxy` | 现代浏览器均可；IE 全系不可用 |
| **最小分辨率** | **1280 × 720**（`src/styles/index.scss:36-37` `body { min-width:1280px; min-height:720px }`） | 低于此值出现横向滚动条（布局不塌缩，但体验降级）；管理台按桌面设计，**不做移动端响应式** |
| 推荐分辨率 | 1440 × 900 及以上 | 实测 1280×720 视口下登录/总览/列表/详情/备份全流程渲染正常 |

> 测试服务器场景统一用桌面 Chrome/Edge 最新版即可；如需兼容旧浏览器，先改 `build.target`
> 并补 polyfill（属代码变更，不在本部署文档范围）。

---

## 9. 常见前端部署故障排查

### 9.1 白屏（页面空白或只有背景色）

| 可能原因 | 排查 |
|---|---|
| 资源 404（root 指错目录 / rsync 漏了 assets） | F12 Network 看红色请求；`curl -sI https://<host>/assets/<index哈希>.js` 应 200 |
| index.html 引用旧哈希（缓存了旧入口） | 响应头确认 `Cache-Control: no-store`；清缓存重试（§4.1） |
| JS MIME 错误（见 9.4） | Console 报 `Failed to load module script ... MIME type` |
| API 返回 HTML（反代没配 / 误用 vite preview 打开同源产物） | `curl -s https://<host>/api/v1/auth/me` 应返回 **401 JSON**；返回 `<!doctype html>` 即命中此坑（§2.1 实测） |
| 构建产物本身坏了 | 本地 `npm run preview` + Mock 模式能否打开；`npm run build` 是否 EXIT=0 |

### 9.2 登录成功但立刻 401 / 刷新掉线

1. F12 → Application → Cookies：`fa_session` 是否存在？HttpOnly ✅ 属正常（JS 读不到不代表没有）；
2. http 访问但 `FA_COOKIE_SECURE=true` → Cookie 被浏览器丢弃：改 false 或上 HTTPS；
3. 跨**站**直连（不同主机名）→ SameSite=Lax 不带 Cookie：改同源反代（§5.3）；
4. 反代改写了 `Set-Cookie`/`Cookie` 头：对照 §4 配置，`proxy_set_header` 不要动 Cookie；
5. 会话过期（默认 8h）：重新登录。

### 9.3 写操作 403

| 错误码 | 含义 | 处理 |
|---|---|---|
| `CSRF_INVALID` | 缺 `X-CSRF-Token` 或与 Cookie 不匹配 | UI 自动带；curl 按 §6 步骤 5 提取；跨源时 `fa_csrf` Cookie 读不到也会失败 |
| `ORIGIN_NOT_ALLOWED` | `Origin` 不在 `FA_ALLOWED_ORIGINS` | 加白名单（含协议/端口，无尾斜杠）；**同源 POST 也带 Origin**，别漏配实际访问源 |
| 400 `IDEMPOTENCY_KEY_REQUIRED` | 写操作缺 `Idempotency-Key` | UI 自动带；curl 手动加（见 06 章） |

### 9.4 MIME 错误（`Failed to load module script: Expected a JavaScript module script but the server responded with a MIME type of "text/plain"`）

- 原因：静态服务器没把 `.js` 映射为 `application/javascript`（module script 强制 MIME 校验）。
- nginx：确认 `include /etc/nginx/mime.types;`（默认 mime.types 已含 `application/javascript js`）；
  精简配置漏掉 include 是最常见诱因。
- 自查：`curl -sI https://<host>/assets/<任一>.js | grep -i content-type` 应为 `application/javascript`。
- 用对象存储/CDN 托管时，上传需显式设置 Content-Type（很多工具默认 octet-stream）。

### 9.5 WS 连不上

- **浏览器侧**：V1 根本没有 `/ws/events` 端点，前端默认也不发起 WS（§7）——看到"没有 WS"是**正常**，不是故障。
  若显式配了 `VITE_WS_URL` 才连不上：核对地址推导（§7）、反代 upgrade 三件套（§4）。
- **设备侧**（Node/Runtime 掉线）：按 09 章 §4 排查控制通道；经 nginx 时重点查
  `/api/v1/control/connect/` 段的三个必要项与 `proxy_read_timeout`（≥3600s）。

### 9.6 发版后用户看到旧页面 / 资源 404

- `index.html` 被缓存（违反 §4.1 no-store）→ 旧入口引用已被 `rsync --delete` 删掉的旧哈希文件 → 404 白屏。
- 处理：入口强制 no-store；发版用 `rsync -a --delete` 原子替换；必要时 CDN 刷新入口 URL。

> 后端/设备侧故障见 `09_troubleshooting.md`；本章只覆盖前端静态托管与浏览器侧问题。

---

## 代码依据

- 构建脚本与依赖：`frontend/flash-agent-frontend/package.json`（scripts/engines）
- 构建行为、MSW 剔除插件、es2022/分包：`frontend/flash-agent-frontend/vite.config.ts`
- 环境变量全集：`frontend/flash-agent-frontend/.env.example`、`src/vite-env.d.ts`
- Mock 判定/CSRF/幂等/401 处理：`frontend/flash-agent-frontend/src/api/client.ts`
- MSW 动态注入门控：`frontend/flash-agent-frontend/src/main.ts`
- 事件通道降级与 WS 门控：`frontend/flash-agent-frontend/src/utils/jobEvents.ts:104`、`src/composables/useJobWatch.ts`
- 最小分辨率：`frontend/flash-agent-frontend/src/styles/index.scss:36-37`
- 后端 CSRF/Origin/Cookie：`console/api/middleware.py`（`ORIGIN_NOT_ALLOWED`/`CSRF_INVALID`）、`console/api/responses.py`、`console/config.py:55,92`
- CORS 白名单：`console/main.py:80-92`（allow_methods/allow_headers 实测值见 §5.3）
- 事件端点缺口：`console/api/routes/control.py`（仅 `control/connect/{device_type}`）
- 备份端点与响应：`console/api/routes/ops.py:216`（`DataEnvelope[BackupOut]`）