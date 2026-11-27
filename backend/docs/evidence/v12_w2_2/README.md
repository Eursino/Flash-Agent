# v1.2 F1 W2-2 证据包：Node Docker 能力（D14 镜像预构建模型）

- **卡**：`t_88b8dc13`（[v1.2][W2-2] F1 Node Docker 能力）
- **分支**：`v1.2/w2-2-node-docker`，基 `39c9ef8`（`v1.2/w2-1-migration`，0016 迁移就位）
- **提交**：`7be6cf9`（代码 + 98 例证伪用例）→ `feaa21d`（自查加固：init 容器名前缀、
  ContainerSpec 直连复核 Label）→ 本证据包
- **未 push、未改 main、前端零改动**
- **设计输入**：`docs/design/v1.2/01_node_provisioning.md` §4.2/§4.4/§5.4/§6.1；
  `docs/requirements_v1.2.md` D14（镜像预构建模型）；`docs/evidence/v12_f1_env/README.md` §2.3/§4（B1 候选 B）

---

## 1. 交付内容

| 文件 | 变更 |
|---|---|
| `node/container_spec.py`（新） | 白名单策略与 Docker create body 组装（纯函数，无 HTTP）：镜像引用 + 仓库前缀、网络、卷、env、Label、restart/limits、HostConfig；`ProvisionPolicy.from_env` |
| `node/backends.py` | `DockerApiBackend` 新增 `image_present` / `pull_image` / `create_container`（独立 create，非 recreate 复制旧容器）/ `remove_container` / `ensure_volume` / `remove_volume` / `init_owner`；`NoopBackend` 同源扩展；`UnavailableBackend` 全部 503 语义；`resolve_backend` 注入 `ProvisionPolicy.from_env()` |
| `node/ownership.py` | 新增 `validate_provision_labels`（创建前 Label 与 `expected_labels()` **完全一致**校验） |
| `shared/protocols/images.py` | 引用文法扩展为 `[registry[:port]/]repo[:tag][@sha256:...]`（D14 本机/内网仓库场景）；仍拒绝 `latest` / 无 tag / 非数字端口 |
| `tests/test_v12_node_docker_capability.py`（新） | 98 例：pull 策略、镜像/网络/卷/env/Label/特权白名单、create body、remove/卷幂等、init_owner、NoopBackend/UnavailableBackend、创建前 Label 校验 |

## 2. 关键口径（实现与设计的对应）

### 2.1 D14：默认不 pull

| `image_pull_policy` | 行为 | 备注 |
|---|---|---|
| `Never`（**默认**） | 只 `GET /images/{ref}/json` 校验本地存在性；缺失 → `PROVISION_IMAGE_NOT_PRESENT`，**绝不** `POST /images/create` | 预构建模型：部署阶段在 node 主机 build 镜像 |
| `IfNotPresent` | 本地缺失才 pull；pull 后**再查一次**本地存在性 | 跨主机/仓库可选 |
| `Always` | 强制 pull + 复查 | 同上 |

- 配置键：`FA_NODE_IMAGE_PULL_POLICY`（空 = `Never`；大小写不敏感；非法值 → `config_error`，
  provisioning 全部 fail-closed 但**不阻塞 Node 启动**与既有生命周期动作）。
- `PROVISION_IMAGE_NOT_PRESENT` 是 D14 新增错误码：把「本地没镜像」在 create 之前暴露，
  避免误报成 `PROVISION_CREATE_FAILED`（Docker 的 404 镜像错误）。设计 §5.4 其余错误码沿用。

### 2.2 白名单（fail-closed，Node 侧最终防线）

| 面 | 规则 | 错误码 |
|---|---|---|
| 镜像 | `validate_image`（禁 latest）+ 仓库前缀 `FA_NODE_ALLOWED_IMAGE_PREFIXES`；**空前缀 = 拒绝所有 provisioning**；前缀按组件边界匹配（`flash-agent-runtime` 不放行 `flash-agent-runtime-evil`） | `PROVISION_IMAGE_REJECTED` |
| 网络 | 必须命中 `FA_NODE_ALLOWED_NETWORKS`（默认 `flash-agent_default`）；`host/none/bridge/default` 无论配置一律拒绝 | `PROVISION_NETWORK_NOT_ALLOWED` |
| 卷 | 具名卷且以 `FA_NODE_VOLUME_PREFIX`（默认 `fa-rt-`）开头；拒绝 bind 源（绝对路径）、`docker.sock`、`..` 穿越、重复挂载点、未知键 | `PROVISION_PARAMS_INVALID` |
| 特权 | 未知键一律拒绝：`privileged`/`cap_add`/`devices`/`pid_mode`/`ipc_mode`/`userns_mode`/`network_mode`/`ports`/`binds`/`cmd`/`entrypoint`/`user`/`host_config`/`security_opt`；body 强制 `SecurityOpt=["no-new-privileges"]`、`PortBindings={}`、`Privileged=False` | `PROVISION_PARAMS_INVALID` |
| env | 键白名单（设计 §4.2 的 8 键 + Node 现场生成的 `FA_RUNTIME_INTERNAL_TOKEN`）；值禁控制字符、≤4096 字节 | `PROVISION_PARAMS_INVALID` |
| Label | 与 `expected_labels(node_id, runtime_id)` **完全一致**；`com.flashagent.provisioned_by` 由 Node 附加，Console 下发即拒；直接构造 `ContainerSpec` 调用 create 时同样复核 | `PROVISION_PARAMS_INVALID` |
| 容器名 | 必须 `fa-` 前缀 + Docker 名称文法 —— 防止把 `remove_container` 当成"删 console/pg 容器"的原语 | `PROVISION_PARAMS_INVALID` |

### 2.3 init_owner（一次性 root chown）

- 命令**由 Node 生成**：`Cmd=["chown","-R","<uid:gid>", <target>...]`，`owner` 只允许 `uid:gid` 正则，
  不接受 Console 传命令（拒绝 `0:0; rm -rf /`、`$(id)`、`root`）；
- `User="0:0"`（设计 §6.1 唯一允许 root 的场景）、`NetworkMode="none"`、`no-new-privileges`、无端口发布；
- 创建 → start → `wait?condition=not-running` → **无论成败强制 `DELETE ?force=true`**（不留 init 残留）；
- init 容器名必须 `fa-init-` 前缀（调用方不能借 init 覆盖 Runtime 容器名）；
- 退出码非 0 → `PROVISION_VOLUME_INIT_FAILED`。

### 2.4 兼容性

- `recreate` / `rollback` / `stop` / `start` 路径未改（`create_container` 是**新增**的独立 create，
  body 只来自白名单 spec，不复用旧容器 `Config/HostConfig`）；
- `NoopBackend` 的既有 `calls` 序列语义保持不变，新能力与真实后端**同源校验**（测试替身不能绕过白名单）；
- `shared/protocols/images.py` 的扩展只新增 registry:port 形态，原有「禁 latest / 必须固定 tag」不变。

## 3. 证据：基线红 → 修复绿（先红后绿）

### 3.1 基线红

在 `39c9ef8`（本卡改动前）的隔离 worktree 上跑新用例集：

```
$ cd <worktree @ 39c9ef8> && PYTHONPATH=$PWD .venv/bin/python -m pytest \
    -o addopts="" tests/test_v12_node_docker_capability.py -q
ERROR tests/test_v12_node_docker_capability.py
E   ImportError: cannot import name 'ProvisionFailed' from 'node.backends'
1 warning, 1 error in 0.33s          # exit=2
```

### 3.2 修复绿

```
$ cd <worktree @ 7be6cf9> && PYTHONPATH=$PWD .venv/bin/python -m pytest \
    -o addopts="" tests/test_v12_node_docker_capability.py -q
98 passed, 1 warning in 0.37s        # exit=0
```

### 3.3 定向回归（既有 Node / 升级 / 镜像 tag / 控制协议套件）

```
98 + test_node_security + test_node_supervisor + test_c04_upgrade + test_node_docker_tls
   + test_fix_j_be_p3_4_image_tag + test_control_protocol + test_info06_noop_rollback
166 passed, 1 skipped, 1 warning in 24.89s   # exit=0
```
（1 skipped = `test_c04_upgrade` 既有 `requires_pg_client_tools` 跳过，非本卡引入。）

## 4. 证据：变异探针（去掉检查 → 定向用例必须变红）

在 7be6cf9 的隔离 worktree 逐条替换源码锚点后重跑本卡用例集，跑完立即还原（脚本一次跑完 9 组）：

| 变异 | 结果 |
|---|---|
| M1 镜像前缀白名单关闭 | **KILLED**（6 failed） |
| M2 危险网络放行（host/none/bridge/default） | **KILLED**（5 failed） |
| M3 卷名文法关闭（允许 bind/任意具名卷） | **KILLED**（1 failed） |
| M3b 卷前缀关闭 | **KILLED**（2 failed） |
| M4 `Never` 策略下仍 pull | **KILLED**（2 failed） |
| M5 去掉 `no-new-privileges` / 允许 `Privileged` | **KILLED**（1 failed） |
| M6 Label 精确一致校验关闭 | **KILLED**（3 failed） |
| M7 init 容器不再强制清理 | **KILLED**（2 failed） |
| M8 容器名 `fa-` 前缀关闭 | **KILLED**（4 failed） |

（基线 98 passed；`MUTATION_FAILURES=0`，9/9 全红。）

> 过程记录：首轮 M3 曾 **SURVIVED** —— 卷用例先被 Label 校验拦下（`normalize_container_spec`
> 的 Label 检查在卷之前），说明用例没有真正打到卷文法。已补 `fa-rt-../escape` 卷名穿越
> 用例、并让卷/env/limits 用例显式传 `required_labels`；复跑后 M3 转红（1 failed）。
> 第二轮自查又补了两处生产加固（init 容器名 `fa-init-` 前缀、直接构造 `ContainerSpec`
> 也复核 Label），对应 M6/M8 的失败数上升。

## 5. PG 全量矩阵

- 分支 `v1.2/w2-2-node-docker @ feaa21d`，隔离 worktree（`PYTHONPATH=<worktree>`，
  解释器为主仓 `.venv`），测试服务器 `192.168.112.55` 的 `flashagent` 库，每用例独立 schema：
  **2046 passed / 8 skipped / 1 failed in 1053.48s**。
- 唯一 failed 是 `test_openapi_contract_sync` 的**项目级副本**断言（§6，基线即红，与本卡无关）；
  仓库内副本通过。→ **本卡 0 failed**（8 skipped 均为既有条件跳过：无 `pg_dump/pg_restore`
  的备份链路、64 位平台 fs_guard 等）。

## 6. 预存在环境红（不属于本卡）

`tests/test_openapi_contract_sync.py` 的**项目级副本**断言
（`/opt/data/projects/flash-agent/docs/contracts/openapi.json`）在本卡基线上就失败，
原因是该共享文件被**其它分支**的 `scripts/export_openapi.py` 重新写过（mtime 13:31，
晚于仓库副本 11:39；差异在 `ArtifactCreate` 等 schema），与本卡路由/契约零关系：

```
$ cd <worktree @ 39c9ef8, 深度 2（/opt/data/projects/flash-agent/.worktrees/...）> \
    pytest -o addopts="" tests/test_openapi_contract_sync.py -q
FAILED tests/test_openapi_contract_sync.py::...[/opt/data/projects/flash-agent/docs/contracts/openapi.json]
1 failed, 1 passed          # 基线即红
```

仓库内副本 `backend/flash-agent-backend/docs/contracts/openapi.json` 两侧都通过
（本卡未改任何路由/schema，不需要重导契约）。

## 7. 复跑命令

```bash
# 定向用例（无需 PG）
cd <worktree> && PYTHONPATH=$PWD <backend-venv>/bin/python -m pytest -o addopts="" \
  tests/test_v12_node_docker_capability.py -q

# 全量 PG 矩阵
set -a; . /opt/data/projects/flash-agent/secret/pg.env; set +a
export FA_TEST_DB_DIALECT=postgres
export FA_TEST_PG_URL="postgresql+psycopg://${PG_OWNER_USER}:${PG_OWNER_PASSWORD}@${PG_HOST}:${PG_PORT}/${PG_DATABASE}?sslmode=disable"
cd <worktree> && PYTHONPATH=$PWD <backend-venv>/bin/python -m pytest -o addopts="" -q \
  --junitxml=var/test-evidence/w22-full.xml
```

## 8. 凭据扫描

改动面（5 文件）扫描 `password|passwd|secret|token=|api[_-]?key|PRIVATE KEY`：
仅命中既有 TLS 私钥口令回调（`_reject_key_password` / `load_cert_chain(password=...)`），
**无任何明文凭据、令牌、密钥**。测试用例未使用真实 token（`FA_ENROLLMENT_TOKEN` 仅作为
白名单键名出现，无值）。

## 9. 本目录原始日志

| 文件 | 内容 |
|---|---|
| `targeted.log` | 本卡 98 例定向（feaa21d） |
| `related_regression.log` | 既有 Node/升级/镜像 tag/控制协议回归（166 passed / 1 skipped） |
| `baseline_red.log` | 39c9ef8 基线红（ImportError，collection error） |
| `mutation.log` | 9 组变异逐条 KILLED 输出 |
| `pg_matrix.log` / `pg_matrix.xml` | PG 全量矩阵（2046 passed / 8 skipped / 1 pre-existing failed） |
| `preexisting_openapi_red.log` | 项目级契约副本漂移在 39c9ef8 基线同红（预存在环境红） |
