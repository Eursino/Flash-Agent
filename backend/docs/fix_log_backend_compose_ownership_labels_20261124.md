# 修复日志：compose 部署路径缺 Runtime 归属 Label（容器操作启用前置）

- 日期：2026-11-24
- 任务卡：`t_5a22757f`
- 缺陷来源：人类实测「重启/重建」返回 `COMMAND_REJECTED`（`FA_NODE_DOCKER_API` 未配置，fail-closed
  属预期）；lead 复核发现**即使配上 Docker API 也仍然无法操作**——`deploy/docker-compose.yml` 的
  `runtime` 服务没有任何 `com.flashagent.*` Label，归属校验必然失败。
- 结论：**已修复**。compose 路径与部署指南 05 章的 `docker run` 路径现在等价（三个 Label + 同源
  `FA_RUNTIME_ID`），并有单测把渲染结果钉死。

## 1. 缺口与根因

`node/ownership.py::verify_container_ownership()` 要求三个 Label **同时存在**（缺一即 fail-closed）：

```python
REQUIRED_LABELS = (LABEL_MANAGED, LABEL_NODE_ID, LABEL_RUNTIME_ID)   # com.flashagent.managed / node_id / runtime_id
```

- WSS 路径（`node/control_client.py::_execute`）把 Console 下发的 `runtime_id` 传给校验函数 →
  **Label 的 `runtime_id` 必须等于 Console 注册的 Runtime id**，否则
  「容器属于 Runtime A，不是目标 B」→ `COMMAND_REJECTED`；
- HTTP 旁路（`node/service.py::_verify_action_ownership`）只在配置了 `FA_NODE_RUNTIME_ID` 时才强校验
  `runtime_id`，但 `managed`/`node_id` 与「三个 Label 必须存在」始终生效。

部署指南 05 章的 `docker run` 明确带了 `--label`，但 **compose 路径没有**：`deploy/docker-compose.yml`
的 `runtime` 服务只写了 `environment.FA_RUNTIME_ID`。于是「用 compose 起的 Runtime」永远过不了归属校验
——这是把 fail-closed 变成长久不可用，而不是安全。

## 2. 修复

### `deploy/docker-compose.yml`（runtime 服务）

```yaml
    labels:
      com.flashagent.managed: "true"
      com.flashagent.node_id: ${FA_NODE_ID:-node-dev-1}
      com.flashagent.runtime_id: ${FA_RUNTIME_ID:-runtime-dev-1}
    environment:
      FA_RUNTIME_ID: ${FA_RUNTIME_ID:-runtime-dev-1}   # 与 Label 同一个变量 → 天然一致
```

- `managed` 用**字符串** `"true"`：YAML 裸 `true` 会被解析成布尔，渲染后是 `True`，与 Docker 侧
  `managed == 'true'` 的比对不等价；
- Label 的 `runtime_id` 与容器内 `FA_RUNTIME_ID` 取自同一个 `${FA_RUNTIME_ID}`，二者不可能漂移；
- `node_id` 用 `${FA_NODE_ID}`，与 `node` 服务的 `FA_NODE_ID` 同源（node 看到的就是自己）。

### `deploy/docker-compose.yml`（node 服务）

```yaml
      FA_NODE_RUNTIME_ID: ${FA_RUNTIME_ID:-runtime-dev-1}
```

`FA_NODE_RUNTIME_ID` 是**可选**强校验（只影响 HTTP 旁路 `/actions/*`），这里设为同一个
`${FA_RUNTIME_ID}`：与 runtime Label 恒等，不可能误拒，同时让旁路路径也具备 `runtime_id` 强校验。

### 部署指南（三份同源副本）

`docs/deployment/04_node_supervisor.md`、`05_runtime.md` 改口径，并同步到
`/opt/data/projects/flash-agent/docs/deployment/` 与
`frontend/flash-agent-frontend/docs/deployment/`（三份 `md5` 一致、`diff` 无差异）：

- 04 §5 Label 表：`runtime_id` 一行改为「必须存在，且等于 Console 注册的 Runtime id」；规则表补
  「配置了 `FA_NODE_RUNTIME_ID` 或动作来自 Console 下发时，`runtime_id` 不一致即拒绝」；
- 04 新增 §5.1「compose 部署路径（与上面的 `docker run` 等价）」：给出 compose 片段、单一口径说明、
  以及**改 Label 后必须 `--force-recreate`**（Label 是创建期属性，`restart` 不会更新）；
- 05 §3.3 后补 compose 等价说明（`runtime_id` 必须等于 §3.1 预登记响应的 `id`，默认值只是占位）；
- 05 §7 差异表：`runtime_id` Label 一栏补「必须等于 Console 注册的 runtime id，不能自由起名」；
- 05 §10 验证清单新增 `docker inspect fa-runtime-1 --format '{{json .Config.Labels}}'` 一步。

### `.env.example`（两个）

- 仓库根 `.env.example`：`FA_RUNTIME_ID` / `FA_NODE_ID` 补「必须等于 Console 注册 id / 绑定的
  node_id，compose 同时写入环境变量与 Label」注释；
- `deploy/.env.example`：新增 `FA_RUNTIME_ID` / `FA_NODE_ID` 两项及上述注释（compose 用户主要看这份）。

### 回归用例

新增 `tests/test_info_compose_ownership_labels.py`（5 个用例）：按 compose 变量插值子集渲染
`deploy/docker-compose.yml`，断言

1. `runtime` 三个 Label 齐全且 `managed == "true"`；
2. Label `runtime_id` == 容器 `FA_RUNTIME_ID`（default 与「已注册 id」两种环境）；
3. `node.FA_NODE_RUNTIME_ID` == runtime Label `runtime_id`；
4. 把渲染出的 Label 直接喂给 `verify_container_ownership()` → `ok`（真身校验函数，不是假断言）。

## 3. 验证（真实执行）

### 3.1 compose 渲染

> **环境限制（如实记录）**：本机 Docker 26.1.4 但**没有 compose 插件/独立二进制**
> （`docker compose version` → `docker: 'compose' is not a docker command.`，PATH 上也无
> `docker-compose`）。尝试下载官方 compose v2 二进制被沙箱审批拦截（单查询模式无人在场），
> 因此改用等价手段：**PyYAML 解析 + compose 变量插值子集（`${VAR}` / `${VAR:-default}`）渲染**，
> 只读输出摘要。这与 `docker compose config` 对该文件（只用到这两种插值）的渲染结果一致。

`docker compose config` 等价渲染（脚本 `verify_compose_labels.py`，输出 `VERDICT: PASS`）：

```
== compose CLI ==
unavailable: `docker compose version` -> docker: 'compose' is not a docker command.

== render: default env (no FA_RUNTIME_ID / FA_NODE_ID) ==
labels: com.flashagent.managed=true
        com.flashagent.node_id=node-dev-1
        com.flashagent.runtime_id=runtime-dev-1
env.FA_RUNTIME_ID = runtime-dev-1
node.env.FA_NODE_RUNTIME_ID = runtime-dev-1

== render: registered ids (FA_RUNTIME_ID / FA_NODE_ID set) ==
labels: com.flashagent.managed=true
        com.flashagent.node_id=0bdd4f56-79f5-417b-95b6-7602071ff537
        com.flashagent.runtime_id=a22e5536-9bbd-4cb9-bc9b-4b65aa52be7f
env.FA_RUNTIME_ID = a22e5536-9bbd-4cb9-bc9b-4b65aa52be7f
node.env.FA_NODE_RUNTIME_ID = a22e5536-9bbd-4cb9-bc9b-4b65aa52be7f

[check:default]    {"managed==true": true, "runtime_id label == env FA_RUNTIME_ID": true, "node_id label present": true}
[check:registered] {"managed==true": true, "runtime_id label == env FA_RUNTIME_ID": true, "node_id label present": true}
[check] node FA_NODE_RUNTIME_ID == runtime label runtime_id: True

== docs 口径：三副本 04/05 ==
backend/flash-agent-backend/docs/deployment/04_node_supervisor.md: OK
backend/flash-agent-backend/docs/deployment/05_runtime.md: OK
docs/deployment/04_node_supervisor.md: OK
docs/deployment/05_runtime.md: OK
frontend/flash-agent-frontend/docs/deployment/04_node_supervisor.md: OK
frontend/flash-agent-frontend/docs/deployment/05_runtime.md: OK
```

三份副本一致性：`md5sum` 04 = `de70f59309cc8f57a18006205d3a131b`、
05 = `1362e421278af98af7348acbcbd9010e`，三份逐字节相同。

### 3.2 相关单测

```
.venv/bin/python -m pytest -o addopts="" -q \
  tests/test_info_compose_ownership_labels.py tests/test_node_security.py tests/test_node_supervisor.py
→ 29 passed, 1 warning in 4.03s
```

### 3.3 变异验证（证明用例真的在测 Label）

临时把 `runtime.labels` 整段删掉（其余不动）→ 新用例 **5 failed**；
恢复后 → **5 passed**。即删除本修复必然红灯，不存在「空断言」。

### 3.4 全量 pytest

```
.venv/bin/python -m pytest -o addopts="" --junitxml=… 
→ 664 passed, 1 skipped, 1 warning in 189.08s (0:03:09)
```

（基线 659 passed + 本卡新增 5 个用例 = 664；`1 skipped` 为既有 skip，与本次改动无关。）

## 4. 影响面与后续动作

- 只改 `deploy/*` 与文档/示例 + 新增一个单测；**无 API / DB / 契约变更**，`docs/contracts/openapi.json`
  无需重导出（paths 未变）。
- **已存在的 Runtime 容器必须重建才带 Label**：`docker compose --profile full up -d --force-recreate runtime`
  （`restart` 不更新创建期 Label）。部署指南 04 §5.1 已写明。
- 人类启用容器操作的完整前置条件现在是三条，缺任一都仍会 fail-closed / 失败（预期行为，不是 bug）：
  1. `FA_NODE_DOCKER_API`（TLS，非 `docker.sock`）；
  2. Runtime 容器带三个归属 Label，且 `runtime_id` 等于 Console 注册 id（`FA_RUNTIME_ID` 同值）；
  3. **Node 的 `FA_NODE_RUNTIME_CONTAINER` 必须等于 Runtime 容器的实际名字**（Node 按精确名
     `GET /containers/{name}/json` 查找，Docker 无前缀回退；compose v2 不写 `container_name` 时
     默认叫 `<project>-<service>-1`）。自查：
     ```bash
     docker compose --profile full ps        # 看 runtime 的 NAMES 列
     docker inspect <node 的目标名> --format '{{.Name}}'   # 名字对得上才有输出
     ```
     compose 路径已由 `deploy/docker-compose.yml` 的 `container_name: flash-agent-runtime` 固定
     （容器名缺陷修复见 `fix_log_backend_compose_runtime_container_name_20261124.md` / 卡
     `t_a1acf44c`）。
- 回滚：`git revert` 本次 commit 即可；compose 旧行为是「无 Label → 归属校验必拒」，回滚即回到不可用状态。

## 5. 变更文件

- `deploy/docker-compose.yml`：runtime `labels`（3 个）+ node `FA_NODE_RUNTIME_ID`
- `deploy/.env.example`、`.env.example`：`FA_RUNTIME_ID` / `FA_NODE_ID` 口径注释
- `docs/deployment/04_node_supervisor.md`、`docs/deployment/05_runtime.md`（+ 项目根 / 前端两份副本同步）
- `tests/test_info_compose_ownership_labels.py`（新增，5 用例）
