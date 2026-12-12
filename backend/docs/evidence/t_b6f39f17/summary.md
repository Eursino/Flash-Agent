# t_b6f39f17 · mTLS 部署闭环 + 防火墙落地 + TLS1.3 事实纠正

日期：2026-11-24 ｜ 基线：`5d5d2a5`（main tip，未 push）｜ 提交：backend 本卡 HEAD
（`git log -1 --format='%h %s'`，未 push）、frontend `a43f850`（指南副本，未 push）｜ 修复对象：审查报告
`docs/code_review_report_docker_tls_r1.md`（approved=false，2 MAJOR / 7 MINOR）

## 0. 结论

| 审查项 | 处理 | 自查方式 |
|---|---|---|
| MAJOR-1 compose 产品部署路径无法启用 mTLS 且失败静默 | ✅ 修复 | compose 渲染断言（PyYAML）+ `/ready` 降级用例 |
| MAJOR-2 "2376 只对 Node 放行" 与实测不符 | ✅ 如实改写 + 可执行规程 + 验收命令 | 真机只读实测（§3） |
| MINOR-1 "TLS1.3 必失败" 被证伪 | ✅ **去掉 TLS1.2 封顶**，代码/指南/证据/用例口径统一 | 真机复测宿主 + 容器两种协商（§2） |
| MINOR-2 `/ready` 暴露 TLS 配置错误 | ✅ `docker_tls` 四态 + `status=degraded` | API 面用例 + 真机证书材料 |
| MINOR-3 证书加载同步阻塞 / 加密私钥交互提示 | ✅ 启动异步预检 + SSLContext 缓存 + password 回调显式拒绝 | 用例（含加密私钥） |
| MINOR-4 其它 env 入口未同步三变量 | ✅ `.env.example`（两份）、`deployment.md`、07/06/09/10 章、README | 文本断言 + 人工核对 |
| MINOR-5 证据数字与测量树不符 | ✅ 在 `docs/evidence/t_322688a3/summary.md` 标注更正 | 文档 |

## 1. 代码变更

`node/backends.py`

- 删除 `context.maximum_version = TLSv1_2`（真机证伪，见 §2）；
- `_reject_key_password()`：加密私钥显式 `BackendUnavailable`（不再进 `Enter PEM pass phrase:`）；
- `DockerApiBackend.build_context_once()`：成功的 SSLContext 缓存复用（失败不缓存 → 就地修好可自愈）；
- `DockerApiBackend.tls_report()` + `docker_tls_report(backend)`：`ok | missing | error | not_configured`
  四态 + `degraded` 布尔 + `detail`。

`node/service.py`

- lifespan 启动时 `await asyncio.to_thread(docker_tls_report, backend)` 预检，降级时 `logger.warning`；
- `GET /ready` 新增 `degraded_reasons` / `docker_tls`，降级时 `status=degraded`（HTTP 仍 200，
  健康检查须判 `status` 字段）；
- `/health` 仍是 liveness（200），语义与 `/ready` 分工不变。

`deploy/docker-compose.yml`（node 服务）

- 透传 `FA_NODE_DOCKER_TLS_CA/CERT/KEY` + `SSL_CERT_FILE`；
- `volumes: ${FA_NODE_DOCKER_TLS_DIR:-./docker-tls}:/etc/docker/tls:ro`；
- healthcheck 由 `/health` 改为 `/ready` 且判 `status=='ok'`（TLS 配错 → `unhealthy`，不再静默 healthy）。

`deploy/.env.example`、`.env.example`、`.gitignore`、`deploy/docker-tls/.gitkeep`

- 三变量 + `FA_NODE_DOCKER_TLS_DIR` + `SSL_CERT_FILE` 示例（全空值）；
- 证书目录内容禁止入库（`deploy/docker-tls/*` 忽略，保留 `.gitkeep`）。

## 2. MINOR-1 真机复测（决定性证据）

服务器 192.168.112.55 `2376`，Docker **26.1.4**，客户端证书 `/etc/docker/tls/`。
同一套证书三种版本策略：

宿主（Python 3.13.5 / OpenSSL 3.0.x）：

```text
{'label': 'no-cap(default 1.2-1.3)+client-cert', 'negotiated': 'TLSv1.3', 'cipher': 'TLS_AES_128_GCM_SHA256', 'status': 'HTTP/1.1 200 OK', 'body': 'OK'}
{'label': 'cap-max-TLS1.2+client-cert',          'negotiated': 'TLSv1.2', 'cipher': 'ECDHE-RSA-AES128-GCM-SHA256', 'status': 'HTTP/1.1 200 OK', 'body': 'OK'}
{'label': 'force-min-TLS1.3+client-cert',        'negotiated': 'TLSv1.3', 'cipher': 'TLS_AES_128_GCM_SHA256', 'status': 'HTTP/1.1 200 OK', 'body': 'OK'}
{'label': 'CA-only(no client cert)', 'error': 'SSLError: [SSL: TLSV13_ALERT_CERTIFICATE_REQUIRED] tlsv13 alert certificate required'}
```

`fa-node-a` 容器内（Python 3.13.18 / OpenSSL 3.5.7，生产同构环境）：

```text
python 3.13.18 openssl OpenSSL 3.5.7 9 Jun 2026
{'label': 'no-cap(1.2-1.3)', 'negotiated': 'TLSv1.3', 'cipher': 'TLS_AES_128_GCM_SHA256', 'status': 'HTTP/1.1 200 OK', 'body': 'OK'}
{'label': 'cap-max-1.2',     'negotiated': 'TLSv1.2', 'cipher': 'ECDHE-RSA-AES128-GCM-SHA256', 'status': 'HTTP/1.1 200 OK', 'body': 'OK'}
{'label': 'force-min-1.3',   'negotiated': 'TLSv1.3', 'cipher': 'TLS_AES_128_GCM_SHA256', 'status': 'HTTP/1.1 200 OK', 'body': 'OK'}
```

**改后产品代码原样跑真机**（`node/backends.py`，无封顶）：

```text
context.maximum_version = -1
raw handshake: {'negotiated': 'TLSv1.3', 'cipher': 'TLS_AES_128_GCM_SHA256', 'status': 'HTTP/1.1 200 OK', 'body': 'OK'}
backend.base_url = https://192.168.112.55:2376
tls_report = {'state': 'ok', 'enabled': True, 'error': None, 'degraded': False, 'detail': '客户端 TLS 材料已加载（CA + 客户端证书/私钥）'}
inspect: {'Name': '/fa-runtime-1', 'Id': 'a5ac9dcd45f1', 'Status': 'running'}
```

→ cap 非必需，已删除；`TLSV13_ALERT_CERTIFICATE_REQUIRED` 的根因是**没带客户端证书**。

## 3. MAJOR-2 防火墙：实测现状（只读，未改服务器）

```text
$ firewall-cmd --state
running
$ firewall-cmd --zone=public --list-rich-rules
rule family="ipv4" source address="192.168.112.0/24" port port="2376" protocol="tcp" accept
rule family="ipv4" source address="172.16.0.0/12"   port port="2376" protocol="tcp" accept
$ firewall-cmd --zone=public --list-all
public (active)
  target: default
  interfaces: ens192
  ports: 18000/tcp 80/tcp 18090/tcp 18091/tcp
  rich rules: <上面两条>
$ firewall-cmd --zone=docker --list-all
docker (active)
  target: ACCEPT
  interfaces: br-0794a6b681d6 docker0
$ ss -ltnp | grep 2376
LISTEN 192.168.112.55:2376  users:(("dockerd",pid=10628,fd=4))
```

结论（写进指南 §4.2.4a，未做虚假声明）：

1. LAN 侧（`ens192`/public）2376 实际放开到 **/24 与 172.16/12**，不是"只对 Node 主机"；
2. Node 在容器里时流量走 `docker` zone（`target: ACCEPT`），**public 的 rich rule 不参与**，
   本机任意容器都能连 2376 —— 这是比 /12 更实际的暴露面；
3. 指南给出可执行收敛规程：2A（独立主机 → 逐 /32 放行 + 删宽规则）、2B（同宿主容器 →
   `--zone=docker --set-target=DROP` + 逐条放行，含回滚命令），以及三条**验收**命令
   （含"从非授权主机必须失败"）。

## 4. 测试

```text
$ .venv/bin/python -m pytest tests/test_node_docker_tls.py tests/test_node_docker_tls_deploy.py \
    tests/test_node_supervisor.py tests/test_info_compose_ownership_labels.py \
    tests/test_node_security.py tests/test_c04_upgrade.py tests/test_control_protocol.py \
    -o addopts="" -q
80 passed, 1 warning in 19.48s          # exit=0（原始日志：pytest_tls_subset.log）
```

新增/改写的效果级用例（24 条）：

- `tests/test_node_docker_tls.py`：不封顶断言 + **真实握手断言服务端观测到的 `TLSv1.3`** +
  无客户端证书反证 + **错 CA（另一套 CA 签发服务端证书）必须 `ConnectError`** +
  加密私钥显式拒绝 + SSLContext 只构造一次 + `tls_report` 四态；
- `tests/test_node_docker_tls_deploy.py`：compose 渲染（三变量透传、`/etc/docker/tls:ro` 挂载、
  healthcheck 判 `status`）、`.env.example` 同步、`/ready` 的 `degraded/missing/error/ok` +
  `POST /actions/*` 仍 `503 BACKEND_UNAVAILABLE`、**启动期 WARNING 日志**（`TLS 降级`）。

更宽的 `-k "node or docker or backend or ownership"` 子集（原始日志 `pytest_k_subset.log`）：

```text
1 failed, 68 passed, 895 deselected
FAILED tests/test_openapi_contract_sync.py::test_contract_matches_live_app_spec[.../docs/contracts/openapi.json]
```

归因：差异项是 `/api/v1/runtime-filter-options`、`/api/v1/runtime-tags`、
`/api/v1/runtimes/{id}/tags*`、`/api/v1/runtimes/self/provider-secrets:resolve` —— 分别定义在
`console/api/routes/fleet.py` 与 `console/api/routes/runtime_self.py`，由**其它并行卡**引入且
`docs/contracts/openapi.json` 尚未同步（审查报告 INFO-3 已对同一失败做过归因）。本卡 diff
不触碰 `console/` 与 `docs/contracts/`，故与本卡无关。

## 5. 复现命令

```bash
# 1) TLS/部署/Node 子集
.venv/bin/python -m pytest tests/test_node_docker_tls.py tests/test_node_docker_tls_deploy.py \
  tests/test_node_supervisor.py tests/test_info_compose_ownership_labels.py \
  tests/test_node_security.py tests/test_c04_upgrade.py tests/test_control_protocol.py \
  -o addopts="" -q

# 2) 真机协商复测（宿主，需 /etc/docker/tls 三件套）
python probe_negotiation.py            # 见 docs/evidence/t_b6f39f17/probe_*.py
# 3) compose 渲染核验（无 compose CLI）：tests/test_node_docker_tls_deploy.py 即 PyYAML 渲染断言
```
