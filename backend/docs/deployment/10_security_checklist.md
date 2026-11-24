# 10 · 部署安全核对清单

上线前逐项打勾。每项都给出**验证命令**，不要凭印象勾。

---

## A. 管理面鉴权（fail-closed）

- [ ] **A1** 未登录访问管理 API 返回 401，而不是放行

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:18000/api/v1/runtimes   # 期望 401
```

- [ ] **A2** 写请求缺 CSRF 头返回 403

```bash
curl -s -o /dev/null -w '%{http_code}\n' -b /tmp/fa.cookies -X POST \
  http://127.0.0.1:18000/api/v1/backups -H 'Origin: http://localhost:5173'       # 期望 403
```

- [ ] **A3** 非法 Origin 被拒

```bash
curl -s -o /dev/null -w '%{http_code}\n' -b /tmp/fa.cookies -X POST \
  http://127.0.0.1:18000/api/v1/backups \
  -H 'Origin: https://evil.example' -H 'X-CSRF-Token: '"$CSRF"                  # 期望 403
```

- [ ] **A4** 登录限流生效（连续 6 次错误口令 → 429）
- [ ] **A5** 生产环境 `FA_ENV=production`；`FA_COOKIE_SECURE=true`；`FA_SESSION_SECRET` 不是默认值

```bash
docker exec flash-agent-console-1 python -c "
from console.config import get_settings
s=get_settings(); print(s.env, s.cookie_secure, s.is_production)"
# 期望：production True True
```

- [ ] **A6** 生产环境不暴露 API 文档

```bash
for p in /docs /redoc /openapi.json; do
  curl -s -o /dev/null -w "$p %{http_code}\n" http://127.0.0.1:18000$p;   # 期望 404
done
```

---

## B. 设备管理口不对外

- [ ] **B1** Runtime 的 8080 没有发布到宿主机

```bash
docker port flash-agent-runtime-1        # 期望：无输出
docker inspect flash-agent-runtime-1 --format '{{json .HostConfig.PortBindings}}'   # 期望 {}
```

- [ ] **B2** Node 的 8092 没有发布到宿主机

```bash
docker port flash-agent-node-a           # 期望：无输出
```

- [ ] **B3** 防火墙/安全组没有对外放行 8080 / 8092 / 2376（2376 只允许 Node 主机）
- [ ] **B4** Runtime 管理口口令已配置，缺失时 fail-closed

```bash
docker exec flash-agent-runtime-1 python -c "
import urllib.request,urllib.error,json
req=urllib.request.Request('http://127.0.0.1:8080/v1/execute',
  data=json.dumps({'messages':[{'role':'user','content':'x'}]}).encode(),
  method='POST',headers={'Content-Type':'application/json'})
try:
    urllib.request.urlopen(req); print('FAIL 未鉴权就放行')
except urllib.error.HTTPError as e: print('OK', e.code)"      # 期望 OK 401
```

- [ ] **B5** Node 动作口口令已配置，缺失时 fail-closed

```bash
docker exec flash-agent-node-a python -c "
import urllib.request,urllib.error
req=urllib.request.Request('http://127.0.0.1:8092/actions/health',method='POST')
try:
    urllib.request.urlopen(req); print('FAIL 未鉴权就放行')
except urllib.error.HTTPError as e: print('OK', e.code)"      # 期望 OK 401
```

- [ ] **B6** 没有设置 `FA_ALLOW_INSECURE_INTERNAL=1`（生产禁止）

```bash
docker inspect flash-agent-runtime-1 --format '{{range .Config.Env}}{{println .}}{{end}}' | grep ALLOW_INSECURE
docker inspect flash-agent-node-a    --format '{{range .Config.Env}}{{println .}}{{end}}' | grep ALLOW_INSECURE
# 期望：无输出
```

---

## C. 容器与宿主机隔离

- [ ] **C1** Runtime / Node 都没有挂载 `docker.sock`

```bash
docker inspect flash-agent-runtime-1 flash-agent-node-a \
  --format '{{.Name}} mounts: {{range .Mounts}}{{.Source}}->{{.Destination}} {{end}}'
# 期望：不出现 docker.sock
```

- [ ] **C2** 没有 `--privileged`

```bash
docker inspect flash-agent-runtime-1 --format '{{.HostConfig.Privileged}}'   # 期望 false
```

- [ ] **C3** 非 root 运行

```bash
docker exec flash-agent-runtime-1 id        # 期望 uid=10001(flashagent)
docker exec flash-agent-node-a    id
docker exec flash-agent-console-1 id
```

- [ ] **C4** `cap_drop: ALL` + `no-new-privileges`

```bash
docker inspect flash-agent-console-1 --format '{{.HostConfig.CapDrop}} {{.HostConfig.SecurityOpt}}'
# 期望 [ALL] [no-new-privileges:true]
```

- [ ] **C5** Runtime 只挂 `/data` 与 `/workspace`，Node 只挂 `/data`
- [ ] **C6** Docker API 使用 TLS（不是明文 `http://`、不是 unix socket）

```bash
docker inspect flash-agent-node-a --format '{{range .Config.Env}}{{println .}}{{end}}' | grep FA_NODE_DOCKER_API
# 期望 tcp://host:2376 或 https://host:2376
```

- [ ] **C6a** mTLS 三件套已注入且材料可用（`/ready` 不再是静默 healthy）

```bash
# 1) 容器内有三个变量（值应是容器内路径）
docker exec flash-agent-node-a sh -c 'env | grep FA_NODE_DOCKER_TLS_ || echo "MISSING: 未配客户端证书"'
# 2) 私钥对 uid 10001 可读
docker exec flash-agent-node-a sh -c 'test -r "$FA_NODE_DOCKER_TLS_KEY" && echo KEY_READ_OK'
# 3) /ready 必须是 status=ok + docker_tls.state=ok
docker exec flash-agent-node-a python -c "import json,urllib.request;d=json.load(urllib.request.urlopen('http://127.0.0.1:8092/ready'));print(d['status'], d['docker_tls'])"
# 期望：ok {'state': 'ok', ...}；degraded/error 说明材料缺失或不可用，动作会 503
docker inspect flash-agent-node-a --format '{{.State.Health.Status}}'   # compose 起的话应为 healthy
```

- [ ] **C6b** CA 私钥权限收敛（持它可签任意客户端证书 = Docker root）

```bash
sudo stat -c '%a %U %n' /etc/docker/tls/ca-key.pem    # 期望 600 root
```

- [ ] **C6c** 2376 已按源地址收口（**不是"配了就行"，要拿非授权源验证**）

```bash
sudo firewall-cmd --zone=public --list-rich-rules      # 期望只有 Node 主机 /32（无 /24、无 172.16/12）
sudo firewall-cmd --zone=docker --list-all             # Node 在容器里时：target 不应是 ACCEPT
timeout 5 curl -sS https://<监听 IP>:2376/_ping; echo " exit=$?"   # 非授权源：期望失败
```

> 规程与测试服务器实测现状见 `docs/deployment/04_node_supervisor.md` §4.2.4a。

- [ ] **C7** `FA_NODE_VERIFY_LABELS=1`（归属校验开启）

---

## D. 密钥与凭据

- [ ] **D1** `FA_MASTER_KEY` 已注入且 ≥32 字符，**不在** compose/git 文件里

```bash
git -C backend/flash-agent-backend grep -n "FA_MASTER_KEY=" -- ':!*.example' ':!*.md' || echo "OK 仓库无主密钥"
```

- [ ] **D2** `.env` / `deploy/.env` 未被提交

```bash
git -C backend/flash-agent-backend check-ignore -v deploy/.env && echo "OK 已忽略"
```

- [ ] **D3** 密钥列表接口不返回明文

```bash
curl -s -b /tmp/fa.cookies http://127.0.0.1:18000/api/v1/secrets \
  | grep -q '"value":null' && echo "OK 脱敏"
```

- [ ] **D4** `reveal` 有审计记录

```bash
curl -s -b /tmp/fa.cookies "http://127.0.0.1:18000/api/v1/audit-events?action=secret.reveal"
```

- [ ] **D5** Runtime 的模型 API Key 通过环境变量注入（`FA_PROVIDER_API_KEY`），**不在配置体里**

```bash
curl -s -b /tmp/fa.cookies http://127.0.0.1:18000/api/v1/config-versions | grep -q '"api_key"' \
  && echo "FAIL 配置体里有明文密钥" || echo "OK"
```

- [ ] **D6** 数据库文件与凭证文件权限正确（属主 10001，凭证 0600）

```bash
docker exec flash-agent-runtime-1 ls -l /data/credential.json     # -rw------- 
```

- [ ] **D7** 备份文件包含的是**密文**（`fa_secrets.encrypted_value`），主密钥不在备份里

---

## E. 网络与 TLS

- [ ] **E1** 对外只有 443（或 80 跳转 443），Console 端口不对公网开放（或只经 nginx）
- [ ] **E2** TLS 证书有效，`FA_COOKIE_SECURE=true`
- [ ] **E3** `FA_ALLOWED_ORIGINS` 只包含真实前端 Origin（不含 `*`）

```bash
docker inspect flash-agent-console-1 --format '{{range .Config.Env}}{{println .}}{{end}}' | grep ALLOWED_ORIGINS
```

- [ ] **E4** 前端与 API 同源（Cookie/CSRF 依赖同源）
- [ ] **E5** 时钟同步（NTP）已开启：`timedatectl status | grep -i synchron`

---

## F. 数据与审计

- [ ] **F1** SQLite 在**本地持久盘**，不是网络共享盘

```bash
df -T /var/lib/docker/volumes/flash-agent_console-data/_data | tail -1
# 期望：ext4/xfs/overlay，不是 nfs/cifs
```

- [ ] **F2** 备份可用且做过校验（`integrity=ok`、`foreign_key_violations=0`）
- [ ] **F3** 备份有异地副本（同卷不算）
- [ ] **F4** 磁盘阈值已按数据量调整（默认 50/64 MiB 偏小）

```bash
docker inspect flash-agent-console-1 --format '{{range .Config.Env}}{{println .}}{{end}}' | grep MIN_FREE
```

- [ ] **F5** 审计事件表可查询、导出可用（脱敏 + 哈希链）
- [ ] **F6** 关键动作有审计：登录、配置发布/下发、密钥创建/reveal、Operation、备份

---

## G. 运行时就绪

- [ ] **G1** `/ready` = 200 且 `table_count=28`
- [ ] **G2** Node 数 = 2、Runtime 数 = 3，全部 `online` 且 `last_seen_at` 在 45s 内
- [ ] **G3** 每个 Runtime 的 `applied == desired`、`reconcile_status=in_sync`
- [ ] **G4** L1~L4 全部 `succeeded`
- [ ] **G5** 重启演练通过（Runtime 不带令牌重建仍恢复、Console 重启 ≤60s 回在线）
- [ ] **G6** 升级/回滚演练通过（或明确记录本轮因未配 Docker API 而不适用）

---

## H. 交付前最后确认

- [ ] **H1** 本套文档中标注"V1 不交付"的能力没有被当成已实现对外承诺：

| 能力 | 状态 |
|---|---|
| MCP `stdio` / `sse` | ❌ 不交付 |
| 浏览器 `/api/v1/ws/events` | ❌ 不交付（轮询兜底） |
| 配置体 `api_key_ref` 自动解析 | ✅ 已接线（DEF-PV001-01 统一口径）：Runtime 凭设备身份向 Console 取值，生产与测试中心同口径；vision 密钥独立隔离不回落主密钥（M2/M2b） |
| Console 重启后在途 Operation 自动对账 | ❌ 需人工 reconcile |
| 单 Node 管多 Runtime 的镜像升级 | ❌ 不交付 |

- [ ] **H2** 初始管理员口令已从环境变量中移除（`FA_BOOTSTRAP_ADMIN_PASSWORD` 置空并重建容器）
- [ ] **H3** 工程日志已更新，遗留问题已登记（见 `08_operations.md` §7）

---

## 一页速查

```bash
# 一次性跑完 A/B/C 的自动检查
docker inspect flash-agent-console-1 --format '{{.HostConfig.CapDrop}} {{.HostConfig.SecurityOpt}}'
docker inspect flash-agent-runtime-1 --format '{{.HostConfig.Privileged}} {{json .HostConfig.PortBindings}}'
docker port flash-agent-runtime-1; docker port flash-agent-node-a
docker exec flash-agent-runtime-1 id
curl -s -o /dev/null -w 'unauth=%{http_code}\n' http://127.0.0.1:18000/api/v1/runtimes   # 401
curl -s http://127.0.0.1:18000/ready | grep -o '"table_count":[0-9]*'                    # 28
```

全部符合预期后再对外提供服务。

---

## 代码依据

- 鉴权/CSRF/Origin：`console/api/middleware.py`
- 生产安全强校验：`console/config.py`（`assert_production_safety`）
- 内部口令 fail-closed：`shared/protocols/internal_auth.py`
- 密钥加密与脱敏：`console/security/secretbox.py`、`console/services/secret_service.py`
- 归属 Label：`node/ownership.py`
- Docker API TLS 约束：`node/backends.py`
- 镜像安全基线：`deploy/Dockerfile.*`、`deploy/docker-compose.yml`
- 审计：`console/services/audit_service.py`
