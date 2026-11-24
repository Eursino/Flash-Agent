# t_322688a3 · Docker API TLS 客户端证书（mTLS）修复与测试服务器验证

日期：2026-11-24 ｜ 提交：`67f7172`（main，未 push）

## 1. 问题

测试服务器 dockerd **26.1.4（Go 1.21）** 用 `--tls`（未开 `--tlsverify`）监听
`tcp://192.168.112.55:2376`，但该版本**即使 `tlsverify: false` 也要求客户端证书**。
`node/backends.py` 的 `DockerApiBackend` 原来只 `httpx.AsyncClient(timeout=...)`，
不带客户端证书 → Node 的所有 Docker API 调用（inspect/restart/recreate）全部失败。

## 2. 代码变更（`node/backends.py`）

- 新增 `DockerTlsConfig`：读 `FA_NODE_DOCKER_TLS_CA / CERT / KEY`，构造
  `ssl.create_default_context(cafile=CA)` + `load_cert_chain(cert, key)`，以
  `httpx.AsyncClient(verify=<SSLContext>)` 传入；三个变量全空时**完全保持旧行为**。
- ~~配了客户端证书时 `context.maximum_version = TLSv1_2`~~：**该结论当时写错了，已撤销**
  （见本卡 §6 更正）。真实原因是不带客户端证书时服务端回
  `TLSV13_ALERT_CERTIFICATE_REQUIRED`，与 TLS1.3 协议本身无关；后续提交已去掉封顶。
- 半套配置（只给 CERT 或只给 KEY）/ 证书不可读 → `BackendUnavailable`（渲染成
  `503 BACKEND_UNAVAILABLE`），错误信息提示容器 uid 10001 的属主问题；不静默降级。
- `resolve_backend()` / `build_backend_from_env()` 均带上 env 配置。

### 6. 事后更正（2026-11-24，t_b6f39f17 真机复测）

- 「TLS1.3 + 客户端证书必失败、必须封顶 1.2」**被真机证伪**：同一台 Docker 26.1.4，
  不封顶 → 协商 `TLSv1.3`、`/_ping` 200、`inspect` 成功；容器内 Python 3.13.18 /
  OpenSSL 3.5.7 同样 `TLSv1.3` 200。cap 已从 `node/backends.py` 移除，指南 04 章 §4.3.1
  改为实测口径（详见 `docs/evidence/t_b6f39f17/`）。
- 下文 §3 的 `57 passed` 是 **main tip** 上的数字；在被审提交树 `78096e9` 上同一命令是
  **48 passed / 9 errors**（`tests/test_control_protocol.py` 因其它卡未提交的
  `RuntimeFilterOptionsOut` 断链，属 WIP，与本卡 diff 无关）。

## 3. 测试证据

```
# 本卡新增用例（含真实 mTLS 握手：本地 TLS server 强制客户端证书；无证书反证）
$ .venv/bin/python -m pytest -o addopts="" -q tests/test_node_docker_tls.py
9 passed

# Node 相关回归
$ .venv/bin/python -m pytest -o addopts="" -q tests/test_node_docker_tls.py \
    tests/test_c04_upgrade.py tests/test_node_supervisor.py tests/test_node_security.py \
    tests/test_control_protocol.py
57 passed
```

全量对比（隔离 worktree，`main` 基线与本卡提交各跑一次）：

| 工作树 | 结果 |
|---|---|
| `71be5ad`（基线，本卡提交前） | **19 failed, 477 passed, 2 skipped, 377 errors** |
| `67f7172`（本卡提交） | **19 failed, 486 passed, 2 skipped, 377 errors** |

失败/错误节点集合逐条 diff **完全一致**（仅 worktree 路径字符串不同），唯一差异是
`+9 passed` = 本卡新增用例。即：main 上现存 19F/377E 与本卡无关（`console/api/routes/fleet.py`
导入了未提交的 `RuntimeFilterOptionsOut`，属其他卡 WIP；该 ImportError 在 `71be5ad` 上同样复现，
导致 3 个测试文件在收集阶段就失败，已用 `--ignore` 排除后统计）。

## 4. 测试服务器部署验证（192.168.112.55）

同一份源码 patch 应用到 `/servers/flash-agent/backend/node/backends.py` 后重建
`flash-agent-node:e9092b75`（`sha256:4b7e9c25…`）并重建 `fa-node-a`（保留原有 21 个 env、
挂载 `ca.pem`/`client-cert.pem`/`client-key.pem` ro、`--restart unless-stopped`、
启动命令 `uvicorn node.service:app --host 0.0.0.0 --port 8092`）。

1. 服务器源码与仓库一致：
   `md5(/servers/flash-agent/backend/node/backends.py) = 404ee5fda36250d837aeae05553c511b`
   = 仓库 `node/backends.py` md5。
2. Node 容器内真实 mTLS：
   `DockerApiBackend tls: DockerTlsConfig(ca='/etc/docker/tls/ca.pem', cert=…, key=…)`
   → `inspect OK: /fa-runtime-1 running`。
3. 经 Console API 发起 restart Job：
   `POST /api/v1/runtimes/{rt-1}/operations {"operation_type":"restart"}`
   → `201`，operation `9070a704-4105-40f2-9ad3-24c711a395e5`
   `queued → accepted(dispatched) → succeeded(online)`；
   `fa-runtime-1` 的 `StartedAt` 由 `07:42:07Z` 变为 `08:31:00Z`（容器真实重启）。
4. 企微通道恢复：`qa-test-wecom status=connected, connected=true`，
   `connected_since=08:31:04Z`（重启后重新连上）。

完整原始证据：`docs/evidence/t_322688a3/server_tls_client_cert_evidence.log`
（服务器上同一份：`/servers/flash-agent/logs/tls-client-cert-evidence.log`）。

## 5. 部署指南

`docs/deployment/04_node_supervisor.md` §2 环境变量表 + §4 重写（三副本同步：后端仓库、
`frontend/flash-agent-frontend`（commit `2a24c0d`）、工作区顶层 `docs/`）：

- Docker 26 `--tls` 也要求客户端证书（实测 26.1.4）；
- OpenSSL 1.0.2 无 `-addext`，CA/服务端/客户端证书用 `*.cnf` + `-extfile` 生成；
- CA 的 `basicConstraints=critical,CA:TRUE` 与 `keyUsage=critical,keyCertSign,cRLSign`；
- 服务端证书必须带 `authorityKeyIdentifier`（Python 3.13 严格校验）+ SAN 含访问 IP；
- 客户端私钥需 `chown 10001`（容器非 root），否则读不了；
- `FA_NODE_DOCKER_TLS_CA/CERT/KEY` 与 `SSL_CERT_FILE` 的用途与挂载写法；
- ~~TLS 1.2 封顶的理由~~ → 更正为「TLS 版本不封顶，1.2/1.3 均可」+ 真机复测矩阵；镜像默认 CMD 是一次性 health，服务化必须显式给启动命令。
