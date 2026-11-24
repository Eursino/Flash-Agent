# 09 · 故障排查（实测经验）

每条都是「现象 → 原因 → 解决」。带有 **实测** 标记的是本套文档验证过程中真实遇到的。

---

## 1. 端口与网络

### 1.1 宿主机 `curl 127.0.0.1:18000` 被拒绝

**实测**：在**另一个容器**的 shell 里访问宿主发布端口失败：

```
$ curl -sv http://127.0.0.1:18100/health
* connect to 127.0.0.1 port 18100 ... failed: Connection refused
```

**原因**：compose 的 `ports:` 把端口发布在 **Docker 宿主机的命名空间**，不是你的容器。

**解决**：

```bash
# 方案 1：在宿主机执行
curl -s http://127.0.0.1:18000/health

# 方案 2：在 compose 网络内的任意容器里用服务名访问
docker exec flash-agent-console-1 python -c \
  "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8000/ready').read().decode())"

docker run --rm --network flash-agent_default curlimages/curl -s http://console:8000/health
```

### 1.2 端口冲突（18000/18090/18091 已被占用）

**现象**：`docker-compose up` 报 `bind: address already in use`。

**解决**：改端口而不是杀进程：

```bash
FA_CONSOLE_PORT=18100 FA_MOCK_LLM_PORT=18190 FA_MOCK_MCP_PORT=18191 \
  docker-compose -f deploy/docker-compose.yml up -d
```

或换项目名整套隔离（本次验证就是这么做的）：

```bash
docker-compose -p fadoc -f deploy/docker-compose.yml up -d
```

---

## 2. 数据库相关

### 2.1 `database is locked`

**原因**（按概率排序）：

1. `/data` 放在网络共享盘（NFS/SMB）—— SQLite 文件锁在网络上不可靠；
2. 有第二个写入者（你手工开了 `sqlite3` 连上去写、或跑了两个 Console）；
3. 长写事务（大批量导入/备份）与写请求争锁。

**排查**：

```bash
docker exec flash-agent-console-1 python -c "
import sqlite3
c=sqlite3.connect('/data/flash_agent_console.db',timeout=2)
print(c.execute('PRAGMA journal_mode').fetchone())
print(c.execute('PRAGMA busy_timeout').fetchone())"
# 期望 ('wal',) 和 (250,) 之类非 0 值
```

**解决**：

- 把 `/data` 换回本地盘（这是唯一正确的长期解）；
- 确认只有一个 Console 容器在跑：`docker ps | grep console`；
- `database is locked` 在 API 层会映射成 `503 DB_BUSY` + `Retry-After: 1`，客户端重试即可（事务已回滚）。

### 2.2 `/ready` 一直 503 `status=migrating`

**原因**：迁移没跑完/失败。

**解决**：

```bash
docker logs flash-agent-console-1 | grep -E "alembic|迁移"
docker exec -it flash-agent-console-1 python scripts/migrate_and_bootstrap.py \
  --database-url "$FA_DATABASE_URL"
```

### 2.3 表数量不对（`table_count` 不是 28）

**实测**：旧镜像跑起来 `table_count=26`，而当前代码迁移链产出 28。

**原因**：镜像比代码旧（构建后又有迁移提交）。

**解决**：按 `01_prerequisites.md` §4 重建镜像（Docker Hub 不可达时用增量构建）。

### 2.4 演练脚本 `no such table: fa_roles`

**实测**：

```
[FAIL] 演练未抛异常
OperationalError: (sqlite3.OperationalError) no such table: fa_roles
```

**原因**：`console/migrations/env.py` 优先读 `FA_DATABASE_URL`；容器里它指向主库，
导致演练库没有被迁移。

**解决**：

```bash
docker exec flash-agent-console-1 env -u FA_DATABASE_URL \
  python scripts/backup_restore_drill.py --workdir /tmp/fa-drill --report /tmp/drill.json
```

### 2.5 恢复后报 `disk I/O error`

**原因**：进程还持有被替换掉的库文件句柄。

**解决**：恢复后**必须重启 Console 进程**（`docker restart`/重建容器）。

### 2.6 直接执行 `scripts/*.py` 报 `ModuleNotFoundError: No module named 'console'`

**实测**（80ec0fbb 及更早镜像，容器内无 `PYTHONPATH`）：

```
File "/app/scripts/migrate_and_bootstrap.py", line 43, in main
    from console.db.fsguard import ...
ModuleNotFoundError: No module named 'console'
```

**原因**：`python scripts/xxx.py` 让 `sys.path[0]=/app/scripts`，**不含 `/app`**；pytest 以仓库根
为 rootdir 运行，`console` 天然可导入，所以单测发现不了（DEF-012）。

**解决**：升级到 2026-11-21 之后的镜像（脚本顶部自带 `sys.path.insert(0, str(ROOT))`）。
**不要**用 `PYTHONPATH=/app` 长期绕过：它会掩盖同类缺陷，且掩盖了 `--database-url` 被
`FA_DATABASE_URL` 覆盖的第二个问题（现在脚本用 `-x db_url` 显式压过环境变量）。
详见 08 章 §2.5.6。

---

## 3. 令牌与注册

### 3.1 `409 ENROLLMENT_CONSUMED`

**原因**：一次性令牌已经被用过（或你重放了同一个 curl）。

**解决**：重新签发：

```bash
curl -s -b /tmp/fa.cookies -X POST \
  http://127.0.0.1:18000/api/v1/runtimes/<id>/enrollment \
  -H 'Origin: http://localhost:5173' -H "X-CSRF-Token: $CSRF"
```

### 3.2 令牌过期

**现象**：注册返回 4xx，日志提示令牌无效/过期。默认 TTL 3600s，最大 86400s。

**解决**：重新签发，并注意签发与启动之间的时间差（先签发、后启动容器）。

### 3.3 设备注册后仍显示 `pending`

排查顺序：

1. Runtime/Node 容器日志是否有注册请求/错误：
   `docker logs flash-agent-runtime-1 | tail -50`
2. 容器内能否访问 Console：
   `docker exec flash-agent-runtime-1 python -c "import urllib.request;print(urllib.request.urlopen('http://console:8000/health').read().decode())"`
3. `FA_RUNTIME_ID` 是否与 Console 里的 id 一致（不一致会注册到别的行或报 404）；
4. Node 用的令牌是不是 **node** 类型（runtime/node 令牌不能混用）。

### 3.4 重启后设备反复 `offline`

- 凭证丢了：检查 `/data/credential.json` 是否存在且属主 10001；
- `FA_RUNTIME_STATE_DIR` 没设成 `/data`（最常见！默认 `./var/runtime` 落在容器可写层，重建即丢）；
- Console 刚重启：等 45s 再看（见 08 章 §6）。

---

## 4. WebSocket / 控制通道

### 4.1 `control_connected: false`

**现象**：`GET /health` 返回 `"control_connected":false`，Console 里设备离线。

**排查**：

```bash
# 1) 设备能否解析/访问 Console
docker exec fa-runtime-1 python -c "import urllib.request;print(urllib.request.urlopen('http://console:8000/health').read().decode())"
# 2) 凭证是否有效（换一个新的）
# 3) 反向代理是否正确升级（若设备走 nginx）
```

**常见原因**：

| 原因 | 处理 |
|---|---|
| `FA_CONSOLE_URL` 写成宿主机地址但设备在 compose 网络里 | 用服务名 `http://console:8000` |
| 经过 nginx 但没配 WebSocket upgrade | 见 `03_frontend.md` §4 三个必要项 |
| `X-Device-Credential` 失效（凭证被轮换/注销） | 重新签发令牌注册 |
| 时钟漂移 | 开 NTP（信封有 TTL 校验） |

### 4.2 WS 断连后不重连

实现有指数退避（`FA_RECONNECT_BASE_SECONDS` 0.5s → `FA_RECONNECT_MAX_SECONDS` 30s），
正常情况下会自愈。**长时间不恢复**时：

```bash
docker logs fa-runtime-1 2>&1 | grep -i -E "reconnect|control|enroll" | tail -30
```

若日志显示凭证被拒，按 3.1 重新签发；若显示 DNS/连接失败，先修网络。

### 4.3 浏览器收不到实时事件（页面"不刷新"）

**原因**：后端**没有** `/api/v1/ws/events` 端点（V1 不交付），前端降级为有界轮询。

**这不是故障**。页面上任务状态会滞后几秒；超过轮询上限（150 次）后需要手动刷新。
不要尝试配置 `VITE_WS_URL` 指到一个不存在的端点。

---

## 5. 镜像与容器

### 5.1 `docker pull` 卡住不动

**实测**：Docker Hub 不可达时 `docker pull alpine:3.20` 会一直"Pulling fs layer"直到超时。

**解决**：走 `01_prerequisites.md` §4 的内部 registry / `docker save|load` / 增量构建。

### 5.2 构建失败 `FROM python:3.13-slim` 拉不到

同 5.1。若机器上已有 `flash-agent-*` 同系列镜像，可用增量构建（只覆盖源码）。
**注意**：`requirements.txt` 变了就不能用增量构建（镜像里没装新依赖）。

### 5.3 容器启动即退出（非 root 权限）

**现象**：`/data` 写不进去，日志 `Permission denied`。

**原因**：具名卷目录属主是 `root:root`，容器进程是 uid 10001。

**解决**：

```bash
docker run --rm -u root -v <volume>:/data --entrypoint sh <同镜像> -c "chown -R 10001:10001 /data"
```

compose 创建的卷通常没问题（镜像里已 `chown` 过 `/data`），**手工 `docker run` 新建卷**最容易踩。

### 5.4 Node 动作返回 `503 BACKEND_UNAVAILABLE`

**原因**：`FA_NODE_DOCKER_API` 没配，或配置不合法（`http://`、裸 host、`docker.sock` 都会被拒）。
也可能是 mTLS 客户端证书材料缺失/损坏（Docker 26 的 `--tls` 要求客户端证书）。

**解决**：先看 `GET /ready` 的 `docker_tls`（**不用等第一次点"重启"才排查**）：

```bash
docker exec fa-node-a python -c "import json,urllib.request;d=json.load(urllib.request.urlopen('http://127.0.0.1:8092/ready'));print(d['status'], json.dumps(d['docker_tls'], ensure_ascii=False))"
```

| `docker_tls.state` | 处理 |
|---|---|
| `missing` | 三个 `FA_NODE_DOCKER_TLS_CA/CERT/KEY` 都没配：按 04 章 §4.3 配齐（compose 路径确认 `deploy/.env` 与 `FA_NODE_DOCKER_TLS_DIR`） |
| `error` | 看 `error` 字段：文件不存在/半套/`证书与私钥不匹配`/`加密私钥`；容器 uid 10001 读不到私钥 → `chown 10001:10001` + `chmod 600`，修好即自愈（无需重启） |
| `ok` 但仍 503 | 多半是地址不合法或 2376 被防火墙拦；按 04 章 §4.2.4a 验收 |

配置了 `docker.sock` 会被明确拒绝：`禁止使用 docker.sock；请配置 Docker API over TLS`。

### 5.5 升级 Operation `reconcile_required`

**原因**：回滚后仍不健康。

**解决**：按 08 章 §2.4 手工兜底；检查新镜像 `/health`、数据卷是否可写、配置是否兼容。

---

## 6. 配置与密钥

### 6.1 Secret 接口 503 `SECRET_BACKEND_UNAVAILABLE`

**原因**：没注入 `FA_MASTER_KEY`（或长度 < 32）。

**解决**：按 `02_console.md` §3 注入；compose 已用 `${FA_MASTER_KEY:?...}` 强制，缺失会直接起不来。

### 6.2 主密钥轮换后解密失败

**现象**：`409 SECRET_DECRYPT_FAILED` / 提示缺少 `key_version=N` 的主密钥。

**解决**：轮换期间必须同时提供 `FA_MASTER_KEY_PREVIOUS` + `FA_MASTER_KEY_PREVIOUS_VERSION`
（且版本号必须小于当前版本），然后跑 `POST /api/v1/secrets:rekey` 迁移密文。

### 6.3 发布配置 409 `VERSION_NOT_VALIDATED`

**实测**：先 `validate` 再 `publish`，若 validate 返回 `valid:false` 则 publish 被拒。

```json
{"data":{"valid":false,"errors":["provider: Additional properties are not allowed ('api_key' was unexpected)"]}}
```

**原因**：配置体里写了 `api_key`（Schema 明确禁止明文密钥）。

**解决**：删掉 `api_key`，密钥走 Runtime 环境变量 `FA_PROVIDER_API_KEY`（见 07 章 §5.6）。

### 6.4 `409 VERSION_NOT_APPLICABLE`

**原因**：版本所属模板的 scope 不覆盖该 Runtime（例如用了别的 Runtime 的专属模板）。

**解决**：用 `global` / 分组模板发布，或给该 Runtime 单独建模板。

### 6.5 Channel 400 `INVALID_CHANNEL_SETTING`

**实测**：`{"code":"INVALID_CHANNEL_SETTING","message":"未知设置: ['corp_id']"}`

**原因**：企微 Channel 的 settings 是**严格白名单**，没有 `corp_id` 这个键。

**解决**：按 `07_config_secrets.md` §4.1 的键名写（`bot_id`/`app_id`/`agent_id`/…）。

### 6.6 Channel 400 `INVALID_URL`

**实测**：`long_connection_url` 必须是 **http(s)**，写 `wss://` 会被拒。

---

## 7. 测试（L1~L4）相关

| 现象 | 原因 | 处理 |
|---|---|---|
| L2 失败（provider） | Runtime 到模型端点不通 / 配置里 base_url 错 | 在 Runtime 容器内 `curl` 一次模型端点；确认用的是 `http://mock-llm:8090/v1` |
| L3 失败（mcp） | MCP 端点不可达或未配 `FA_MOCK_MCP_URL` | 检查 `http://mock-mcp:8091` 可达；MCP Server 必须是 http 传输 |
| L4 失败（agent_e2e） | 模型返回异常 / 工具策略过严 / 超时太短 | 提高 `timeout_seconds`；确认 `FA_ALLOW_WRITE_TOOLS=0` 时不要测写工具 |
| 测试一直 `running` | 设备离线 / 未回报 | 看 Runtime 日志；测试有服务端超时兜底（`timed_out`） |
| `409` 创建测试 | 缺 `Idempotency-Key` | 加 `-H "Idempotency-Key: <uuid>"` |

> 所有测试在独立 `test_session_id` 里跑，不会污染生产会话；L1 不产生模型调用（`model_calls=0` 是正常的）。

---

## 8. 前端相关

| 现象 | 原因 | 处理 |
|---|---|---|
| 页面空白，控制台报 404 资源 | nginx 没配 SPA fallback | `try_files $uri $uri/ /index.html` |
| 登录成功但马上 401 | 跨**站**导致 Cookie 不发送，或 Secure 与协议不匹配 | 前后端同源部署（详见 03 章 §5/§9.2） |
| 写操作 403 `CSRF_INVALID` | 缺 `X-CSRF-Token` 或值过期 | UI 自动带；curl 从登录响应提取（03 章 §6） |
| 写操作 403 `ORIGIN_NOT_ALLOWED` | Origin 不在白名单（同源 POST 也带 Origin） | 检查 `FA_ALLOWED_ORIGINS` 含实际访问源 |
| 控制台出现 `mockServiceWorker` 日志 | 用了 dev 构建产物 | 用 `npm run build` 的 `dist/`（生产包三层门控剔除 MSW） |
| 页面数据"不自动刷新" | 事件通道 V1 不交付 | 预期行为（有界轮询，03 章 §7） |
| JS 报 MIME 错误 / API 返回 HTML | 静态托管缺 mime.types / 反代未配 | 03 章 §9.4 / §2.1 |

> 前端部署故障的完整排查手册（白屏/401/403/MIME/WS/缓存）见 `03_frontend.md` §9。

---

## 9. 快速定位清单（照着敲）

```bash
# 1) 容器状态
docker-compose -f deploy/docker-compose.yml ps

# 2) Console 就绪
curl -s http://127.0.0.1:18000/ready | python3 -m json.tool

# 3) 设备在线
curl -s -b /tmp/fa.cookies http://127.0.0.1:18000/api/v1/nodes | python3 -m json.tool
curl -s -b /tmp/fa.cookies http://127.0.0.1:18000/api/v1/runtimes | python3 -m json.tool

# 4) 单个 Runtime 的状态与漂移
curl -s -b /tmp/fa.cookies http://127.0.0.1:18000/api/v1/runtimes/<id>/state | python3 -m json.tool
curl -s -b /tmp/fa.cookies http://127.0.0.1:18000/api/v1/config-drift | python3 -m json.tool

# 5) 日志
docker logs --tail=100 flash-agent-console-1
docker logs --tail=100 flash-agent-runtime-1
docker logs --tail=100 flash-agent-node-a

# 6) 磁盘
df -h /var/lib/docker
```

---

## 代码依据

- 数据库/锁/存储：`console/db/base.py`、`console/db/storage.py`
- 迁移 env 覆盖：`console/migrations/env.py`
- 注册与令牌：`console/services/runtime_service.py`、`console/api/routes/enroll.py`
- 控制通道：`console/control/hub.py`、`console/control/plane.py`、`runtime/control_client.py`
- 内部口令 fail-closed：`shared/protocols/internal_auth.py`
- 镜像校验：`shared/protocols/images.py`
- 配置校验与发布：`console/services/config_service.py`、`shared/protocols/config_schema.py`
- Channel 白名单：`console/services/resource_service.py`
- 前端降级：`frontend/flash-agent-frontend/src/utils/jobEvents.ts`
