# 03 · 前端部署

前端是纯静态产物（Vue 3 + Vite），没有服务端。部署 = 构建 `dist/` + nginx 托管 + 反代 `/api`。

---

## 1. 构建环境

| 项目 | 要求 | 本机实测 |
|---|---|---|
| Node.js | `>= 20.19.0`（`package.json` 的 `engines`） | **v26.12.1** ✅ |
| npm | 随 Node 提供 | **12.0.2** |
| 包管理 | npm（仓库内有 `package-lock.json` 时用 `npm ci`） | — |

```bash
cd frontend/flash-agent-frontend
node -v && npm -v
npm ci          # 有 lock 文件时优先；无则 npm install
```

> 本机 npm registry 可达（`npm ping` → pong），依赖安装正常。
> 若你的测试服务器不能出网，请在能出网的机器上 `npm ci` 后把整个 `node_modules` 一起同步，
> 或使用内部 npm 镜像。

---

## 2. 环境变量

前端只认三个变量（`VITE_` 前缀，构建期注入，**改完必须重新 build**）：

| 变量 | 建议值（生产） | 说明 |
|---|---|---|
| `VITE_API_BASE_URL` | 留空 | **不含** `/api/v1` 前缀；留空 = 同源相对路径（推荐，nginx 反代） |
| `VITE_USE_MOCK` | `false` | 是否启用 MSW Mock 层；生产构建里被**硬关闭**（见 §3） |
| `VITE_WS_URL` | 留空 | 后端**没有**浏览器侧 `/ws/events` 端点（V1 缺口），留空即走轮询；不要乱填 |

判定规则（`src/api/client.ts`）：

```ts
export function useMock(): boolean {
  if (import.meta.env.PROD) return false        // 生产硬门控
  const explicit = import.meta.env.VITE_USE_MOCK
  if (explicit === 'true') return true
  if (explicit === 'false') return false
  return !import.meta.env.VITE_API_BASE_URL     // 未设置时：有 API 地址 → 真实后端
}
```

生产环境配置模板：

```bash
# .env.production
VITE_API_BASE_URL=
VITE_USE_MOCK=false
VITE_WS_URL=
```

---

## 3. 构建

```bash
cd frontend/flash-agent-frontend
cp .env.example .env.production   # 按上一节填写
npm run build
```

`npm run build` = `vue-tsc --noEmit && vite build`（**类型检查不通过就不会产出产物**）。

实测输出（本次验证）：

```
dist/assets/index-DwHzrZzS.js        23.69 kB │ gzip:   8.42 kB
dist/assets/vendor-BD7WPW2A.js      173.74 kB │ gzip:  66.24 kB
dist/assets/element-plus-BkT02ruZ.js 1,074.24 kB │ gzip: 338.64 kB
(!) Some chunks are larger than 500 kB after minification. ...
✓ built in 11.77s
```

> 那个 chunk 体积告警是 element-plus 的已知体量问题，**不是错误**，构建成功。

### 3.1 验证「生产包无 MSW」

代码里做了两层保证：

1. `useMock()` 在 `import.meta.env.PROD` 下直接 `return false`，MSW 运行时代码不进 bundle；
2. Vite 插件 `stripMockServiceWorker`（`apply: 'build'`）在 `closeBundle` 阶段删除
   `dist/mockServiceWorker.js`。

实测校验命令（都应为空输出）：

```bash
cd frontend/flash-agent-frontend
find dist -name "*mockServiceWorker*" -o -name "*msw*"
grep -rl "mockServiceWorker" dist/
```

实测结果：

```
$ ls dist
assets  index.html
$ find dist -name "*mockServiceWorker*"
（无输出 = 通过）
$ grep -rl "mockServiceWorker" dist/
（无输出 = 通过）
```

### 3.2 产物清单

```
dist/
├── index.html
└── assets/
    ├── index-<hash>.js
    ├── vendor-<hash>.js
    ├── element-plus-<hash>.js
    ├── <ViewName>-<hash>.js      # 路由级代码分割
    └── *.css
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

    # SPA 路由：刷新深链不 404
    location / {
        try_files $uri $uri/ /index.html;
    }

    # 带 hash 的静态资源可长缓存
    location /assets/ {
        expires 30d;
        add_header Cache-Control "public, immutable";
    }

    # index.html 不缓存，保证发版后立刻生效
    location = /index.html {
        add_header Cache-Control "no-cache, no-store, must-revalidate";
    }

    # ---- 管理面 API ----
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

**WebSocket 反代三个必要项**（少任何一个都会在握手阶段 400/426）：

1. `proxy_http_version 1.1;`
2. `proxy_set_header Upgrade $http_upgrade;`
3. `proxy_set_header Connection "upgrade";`

浏览器侧没有 WebSocket（见 §2 `VITE_WS_URL`），因此 `/api/v1/control/connect/` 这段**只服务设备**。

---

## 5. Cookie / CSRF 同源注意事项

这是前端联调最容易踩的坑，逐条说明：

| 现象 | 原因 | 处理 |
|---|---|---|
| 登录成功后立刻 401 | Cookie 是 `SameSite=Lax`，跨站请求不带 | 前端与 API 必须**同源**（都走 `https://fa.example.com`） |
| 写操作 403 `CSRF_INVALID` | 没带 `X-CSRF-Token`，或带了旧值 | 前端已实现双提交：优先读 `fa_csrf` Cookie；跨域时 Cookie 读不到就会失败 |
| 写操作 403 `ORIGIN_REJECTED` | `Origin` 不在 `FA_ALLOWED_ORIGINS` | 把真实 Origin（含协议/端口，无尾斜杠）加进后端环境变量 |
| 登录后刷新又掉线 | Cookie 被设成 `Secure` 但你在 http 下访问 | http 环境 `FA_COOKIE_SECURE=false`；https 环境必须 `true` |
| 上传/大请求 413 | nginx `client_max_body_size` 小于后端上限 | nginx 设 2m（后端默认 1 MiB） |

前端的 CSRF 实现（`src/api/client.ts`）：

- 登录响应里同时下发 `fa_session`（HttpOnly）和 `fa_csrf`（非 HttpOnly）；
- 写请求自动带 `X-CSRF-Token`，值优先取 `fa_csrf` Cookie，回退 `sessionStorage`；
- 写操作自动生成 `Idempotency-Key`（后端对 operations/tests/config:apply **强制要求**）。

---

## 6. 与 Console 的集成验证

按顺序执行，全部通过即前端接入完成。

```bash
# 1) 静态资源可访问
curl -sI https://fa.example.com/ | head -3
curl -s https://fa.example.com/ | grep -o '<title>[^<]*</title>'

# 2) API 反代可达（未登录应为 401，而不是 502/404）
curl -s -o /dev/null -w '%{http_code}\n' https://fa.example.com/api/v1/auth/me

# 3) 登录（Origin 必须是真实前端 Origin）
curl -s -c /tmp/fa.cookies -X POST https://fa.example.com/api/v1/auth/login \
  -H 'Content-Type: application/json' -H 'Origin: https://fa.example.com' \
  -d '{"username":"admin","password":"<你的口令>"}'

# 4) 带 Cookie 访问受保护接口
curl -s -b /tmp/fa.cookies https://fa.example.com/api/v1/auth/me

# 5) 写操作（验证 CSRF 链路）——从登录响应取 csrf_token
CSRF=$(curl -s -c /tmp/fa.cookies -X POST https://fa.example.com/api/v1/auth/login \
  -H 'Content-Type: application/json' -H 'Origin: https://fa.example.com' \
  -d '{"username":"admin","password":"<你的口令>"}' | sed -n 's/.*"csrf_token":"\([^"]*\)".*/\1/p')
curl -s -b /tmp/fa.cookies -X POST https://fa.example.com/api/v1/backups \
  -H "X-CSRF-Token: $CSRF" -H 'Origin: https://fa.example.com'
```

浏览器侧要点：

1. 打开 `https://fa.example.com`，登录后侧边栏能看到 Node/Runtime 列表；
2. F12 → Network：`/api/v1/*` 均为 200，**没有** 跨域错误；
3. F12 → Application → Cookies：存在 `fa_session`（HttpOnly ✅）与 `fa_csrf`；
4. F12 → Console：**不应**出现 `mockServiceWorker` 相关日志（生产包无 MSW）。

---

## 7. 前端在 V1 的能力缺口（必须知道，避免误判为故障）

| 能力 | 现状 | 表现 |
|---|---|---|
| 浏览器侧实时事件推送 `/api/v1/ws/events` | **V1 不交付** | 前端自动降级为有界轮询（`useJobWatch`），页面数据会"慢一拍"，不是断线 |
| MCP stdio 传输 | **V1 不交付**（后端 Schema 层直接拒绝） | UI 只能建 http 传输的 MCP Server |
| 配置跨 Runtime 批量下发 | 通过发布 + 逐 Runtime `config:apply` | 群组发布/灰度有接口，UI 流程按 07 章操作 |

> 前端的 `CapabilityUnavailableError`（`src/api/client.ts`）就是为"后端接口未就绪"准备的：
> 遇到 501 会明确显示「后端能力未就绪」，不会用 Mock 假装成功。

---

## 代码依据

- 构建脚本与依赖：`frontend/flash-agent-frontend/package.json`
- 构建行为、MSW 剔除插件：`frontend/flash-agent-frontend/vite.config.ts`
- 环境变量与 Mock 判定：`frontend/flash-agent-frontend/.env.example`、`src/api/client.ts`
- 事件通道降级：`frontend/flash-agent-frontend/src/utils/jobEvents.ts`
- 后端 CSRF/Origin/Cookie：`console/api/middleware.py`、`console/api/responses.py`、`console/config.py`
- 事件端点缺口：`console/api/routes/control.py`（仅 `control/connect/{device_type}`）
