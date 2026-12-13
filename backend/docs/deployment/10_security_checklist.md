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

- [ ] **B3** 防火墙/安全组没有对外放行 8080 / 8092 / 2376，且 5432（PG）不对外（2376 只允许 Node 主机）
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

- [ ] **D6** 数据卷与凭证文件权限正确（PG 卷目录不得 777；凭证 0600）

```bash
docker exec flash-agent-runtime-1 ls -l /data/credential.json     # -rw-------
docker volume inspect "${PROJECT:-flash-agent}_postgres-data" --format '{{.Mountpoint}}' \
  | xargs sudo stat -c '%U:%G %a %n'
# 期望：属主为 postgres 用户（镜像内 uid 999）或 root，目录 700/750；出现 777 或 world-writable 即 FAIL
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

## F. 数据与审计（PostgreSQL）

> v1.1 起 PostgreSQL 16 是**唯一**数据库形态（SQLite 运行时已退役）。本节检查对象是
> **`postgres-data` 数据卷 + 备份产物**，不再是「SQLite 热库文件」；存量 SQLite 库的导入
> 见 `11_sqlite_to_pg_migration.md`（工具 `scripts/migrate_sqlite_to_pg.py`）。
> 以下命令里的 `flash-agent` 是 compose 项目名（`-p` 起项目时换成实际前缀）。

- [ ] **F1** PG 数据卷 `postgres-data` 在**本地持久盘**，不是网络共享盘（NFS/SMB/FUSE 一律禁止）

```bash
docker volume inspect "${PROJECT:-flash-agent}_postgres-data" --format '{{.Mountpoint}}'
df -T "$(docker volume inspect "${PROJECT:-flash-agent}_postgres-data" --format '{{.Mountpoint}}')" | tail -1
# 期望：ext4 / xfs；出现 nfs/nfs4/cifs/fuse.* 即 FAIL（PG 依赖本地 fsync 与文件锁语义）
docker exec flash-agent-postgres-1 psql -U "$FA_PG_USER" -d "$FA_PG_DB" -tAc 'SHOW data_directory'
# 期望：/var/lib/postgresql/data（容器内必须是卷挂载点，而不是容器可写层）
```

- [ ] **F2** PG 连接走 TLS：非 localhost 的 DSN 必须带 `sslmode=require`（或 `verify-ca`/`verify-full`），且能从启动日志核对

```bash
docker logs flash-agent-console-1 2>&1 | grep -m1 'postgres startup check ok'
# 期望：... ssl=on tls_policy=required；localhost 例外应为 tls_policy=local
#       tls_policy=insecure_allowed 说明开了逃生阀 —— 仅允许测试环境
docker exec flash-agent-postgres-1 psql -U "$FA_PG_USER" -d "$FA_PG_DB" -tAc \
  "SELECT ssl, version FROM pg_stat_ssl WHERE pid = pg_backend_pid()"
# 期望：t | TLSv1.3（false/空 即明文连接）
docker inspect flash-agent-console-1 --format '{{range .Config.Env}}{{println .}}{{end}}' | grep -E '^FA_ALLOW_INSECURE_PG='
# 期望：无输出（生产禁止逃生阀；缺失 sslmode 时启动预检直接 fail-closed）
```

- [ ] **F3** 账号最小权限：Console / 备份账号**不是 superuser**，业务 schema 归 Console 账号所有

```bash
docker exec flash-agent-postgres-1 psql -U "$FA_PG_USER" -d "$FA_PG_DB" -c \
  "SELECT rolname, rolsuper, rolcreaterole, rolcreatedb, rolbypassrls, rolreplication
     FROM pg_roles
    WHERE rolname NOT LIKE 'pg\_%' AND rolname <> 'postgres'
    ORDER BY rolsuper DESC, rolname"
# 期望：Console 账号（默认 flashagent）与备份账号全部 rolsuper=f、rolcreaterole=f、rolbypassrls=f

docker exec flash-agent-postgres-1 psql -U "$FA_PG_USER" -d "$FA_PG_DB" -c \
  "SELECT n.nspname AS schema, pg_get_userbyid(n.nspowner) AS owner
     FROM pg_namespace n
    WHERE n.nspname NOT LIKE 'pg\_%' AND n.nspname <> 'information_schema'"
# 期望：业务 schema 的 owner = Console 账号（schema owner），不是 postgres 超级用户

docker exec flash-agent-postgres-1 psql -U "$FA_PG_USER" -d "$FA_PG_DB" -c \
  "SELECT r.rolname AS granted_role, m.admin_option
     FROM pg_auth_members m
     JOIN pg_roles r ON r.oid = m.roleid
     JOIN pg_roles u ON u.oid = m.member
    WHERE u.rolname = current_user"
# 期望：为空，或只有备份/只读类角色；不得出现 pg_write_all_data、pg_execute_server_program 等
# 角色划分依据见设计文档 01_postgresql_migration.md §8（schema owner + 备份角色）
```

- [ ] **F4** 备份可用且做过校验（在线 `pg_dump --format=custom`，归档可解析）

```bash
curl -s -b /tmp/fa.cookies -X POST http://127.0.0.1:18000/api/v1/backups \
  -H 'Content-Type: application/json' -H 'Origin: http://localhost:5173' -H "X-CSRF-Token: $CSRF"
curl -s -b /tmp/fa.cookies http://127.0.0.1:18000/api/v1/backups/<backup_id>/verify
# 期望：integrity=ok、dialect=postgresql、backup_format=custom、server_version 与实例一致
docker exec flash-agent-console-1 sh -c 'pg_restore --list "$(ls -1t /data/backups/*.dump | head -1)" | head -5'
# 期望：输出 TOC 条目（TABLE DATA / TABLE / SEQUENCE …）；
#       报 "input file appears to be a text format dump" 说明拿错了文件
```

- [ ] **F5** 备份有异地副本（同卷/同机不算），且做过「恢复到全新空库」演练

```bash
rsync -av --delete /var/lib/docker/volumes/"${PROJECT:-flash-agent}"_console-data/_data/backups/ \
  backup-host:/fa-backups/console/
# 恢复演练：目标必须是全新空库，用部署方管理账号执行（Console 账号不需要 CREATEDB，见 F3）
#   createdb fa_restore_check && pg_restore -d fa_restore_check --exit-on-error <backup>.dump
# 完整演练流程（PG 版断言清单）见 08_operations.md §1.5
```

- [ ] **F6** 容量阈值符合实际数据量；理解 **PG 模式不做写前空间阻断**（`FA_MIN_FREE_DISK_BYTES` 只是告警/就绪阈值）

```bash
curl -s http://127.0.0.1:18000/ready | python3 -c \
  "import json,sys; s=json.load(sys.stdin)['storage']; print(s['guard'], s['writable'], s['free_bytes'], s['min_free_bytes'], s['low_space'])"
# 期望：warning-only True <free_bytes> <min_free_bytes> False（low_space=True 也只是告警，不拦写）
docker inspect flash-agent-console-1 --format '{{range .Config.Env}}{{println .}}{{end}}' | grep MIN_FREE
# 空间真正耗尽时由 PG 报错映射：53100/53200 → 507 STORAGE_FULL
```

- [ ] **F7** 口令零明文：容器日志 / 审计导出 / 对外材料里 0 处 DSN 口令

```bash
# 1) 启动日志只应出现脱敏 DSN（redact_url 抹掉 userinfo 与查询串）
docker logs flash-agent-console-1 2>&1 | grep -cE 'postgresql\+psycopg://[^[:space:]"]*:[^@[:space:]"]*@'   # 期望 0
# 2) 审计导出同样不得出现带凭据的 DSN
curl -s -b /tmp/fa.cookies 'http://127.0.0.1:18000/api/v1/audit-events?page_size=100' -o /tmp/fa_audit.json
grep -cE 'postgresql\+psycopg://[^[:space:]"]*:[^@[:space:]"]*@' /tmp/fa_audit.json                          # 期望 0
# 3) 更严格：口令字面量（经环境变量读入，不进 argv / shell 历史）
grep -cF -f <(printf '%s\n' "$FA_PG_PASSWORD") /tmp/fa_audit.json                                           # 期望 0
# 4) 对外贴图/工单前先脱敏：docker inspect 的 env 里有完整 DSN，禁止原样外发
docker inspect flash-agent-console-1 --format '{{range .Config.Env}}{{println .}}{{end}}' \
  | sed -E 's#(://[^:/@]+:)[^@]*@#\1***@#'
# 说明：pg_dump/pg_restore 的口令只经 PGPASSWORD 环境变量传给子进程（不进 argv）
```

- [ ] **F8** `pg_hba.conf` 由部署方负责：无 `trust`，受控网段 + `scram-sha-256`；5432 不发布到宿主机

```bash
docker port flash-agent-postgres-1                                                   # 期望：无输出
docker inspect flash-agent-postgres-1 --format '{{json .HostConfig.PortBindings}}'    # 期望 {}
docker exec flash-agent-postgres-1 sh -c 'grep -vE "^\s*#|^\s*$" "$PGDATA/pg_hba.conf"'
# 期望：无 trust 行；对外可达的 PG 必须 hostssl + scram-sha-256 + 仅放行受控网段
```

- [ ] **F9** `vector` 扩展来源可信，且 `synchronous_commit=on`（两条都由 Console 启动预检兜底）

```bash
docker image inspect "${FA_PG_IMAGE:-dockerproxy.net/pgvector/pgvector:pg16}" --format '{{index .RepoDigests 0}}'
# 期望：有 digest（固定版本，禁止 latest），与部署基线记录一致
docker exec flash-agent-postgres-1 psql -U "$FA_PG_USER" -d "$FA_PG_DB" -c \
  "SELECT extname, extversion FROM pg_extension WHERE extname = 'vector'"
# 期望：vector 已安装；缺扩展时 Console 启动预检 fail-closed（FA_PG_REQUIRED_EXTENSIONS 默认 vector）
sha256sum deploy/postgres/initdb/01_extensions.sql
# 期望：与本仓库基线一致（内容只有 CREATE EXTENSION IF NOT EXISTS vector）
docker exec flash-agent-postgres-1 psql -U "$FA_PG_USER" -d "$FA_PG_DB" -tAc 'SHOW synchronous_commit'   # 期望 on
```

- [ ] **F10** 审计事件可查询、导出脱敏（哈希链），关键动作齐全

```bash
curl -s -b /tmp/fa.cookies 'http://127.0.0.1:18000/api/v1/audit-events?page_size=5' | head -c 400
# 期望：JSON 页信封；payload 中的 URL 已脱敏（查询串显示为 ?…），无口令
```

关键动作必须都有审计：登录、配置发布/下发、密钥创建/reveal、Operation、备份。

---

## G. 运行时就绪

- [ ] **G1** `/ready` = 200，且 `storage_profile=postgresql`、`table_count ≥ 29`、`alembic_head` 与代码 head 一致、`in_recovery=false`、`synchronous_commit=on`

```bash
curl -s http://127.0.0.1:18000/ready | python3 -c \
  "import json,sys; d=json.load(sys.stdin); db=d['database']; print(d['status'], db['storage_profile'], db['table_count'], db['alembic_head'], db['in_recovery'], db['synchronous_commit'])"
# 期望：ok postgresql <≥29> 0014_backup_metadata False on
# 注意：table_count 是**下限**判断（EXPECTED_TABLES=29），不是 v1.0 的「=28」等值判据；
#       user_version 在 PG 下恒为 null，迁移到头看 alembic_head
```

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
# 一次性跑完 A/B/C/F 的自动检查
docker inspect flash-agent-console-1 --format '{{.HostConfig.CapDrop}} {{.HostConfig.SecurityOpt}}'
docker inspect flash-agent-runtime-1 --format '{{.HostConfig.Privileged}} {{json .HostConfig.PortBindings}}'
docker port flash-agent-runtime-1; docker port flash-agent-node-a; docker port flash-agent-postgres-1
docker exec flash-agent-runtime-1 id
curl -s -o /dev/null -w 'unauth=%{http_code}\n' http://127.0.0.1:18000/api/v1/runtimes   # 401
curl -s http://127.0.0.1:18000/ready | python3 -c \
  "import json,sys; d=json.load(sys.stdin)['database']; print(d['storage_profile'], d['table_count'], d['alembic_head'])"
# 期望：postgresql <≥29> 0014_backup_metadata

# PG 三条硬线：数据卷本地盘 / 连接 TLS / 口令不进日志
df -T "$(docker volume inspect "${PROJECT:-flash-agent}_postgres-data" --format '{{.Mountpoint}}')" | tail -1   # ext4/xfs
docker logs flash-agent-console-1 2>&1 | grep -m1 'postgres startup check ok'      # ssl=on tls_policy=required
docker logs flash-agent-console-1 2>&1 \
  | grep -cE 'postgresql\+psycopg://[^[:space:]"]*:[^@[:space:]"]*@'               # 0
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
- PG 启动预检（版本/扩展/TLS/从库/`synchronous_commit`/错误码映射）：`console/db/dialect/postgres.py`
- PG 备份与恢复（`pg_dump --format=custom` / `pg_restore --list`）：`console/db/backup.py`
- DSN 脱敏（日志/审计统一口径）：`shared/protocols/urls.py`（`redact_url` / `redact_urls`）
- 初始化扩展：`deploy/postgres/initdb/01_extensions.sql`
- 审计：`console/services/audit_service.py`
