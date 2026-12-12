# 代码审查报告：compose 归属 Label（C-02）快审 R1

- 审查卡：`t_0e039f2c`（修复卡 `t_5a22757f`）
- 审查范围：后端仓库 `e9092b7..5afcaa5`（3 个 commit）
  - `c0e906e` fix(deploy): compose runtime 服务补齐 C-02 归属 Label
  - `8d965aa` test(deploy): 钉死 compose runtime 归属 Label 渲染结果
  - `5afcaa5` docs(deploy): 04/05 章补 compose 与 docker run 等价口径 + 修复日志
- 审查人：backend_reviewer（只审查不修改；未改动任何实现文件）
- 审查时间：2026-11-24
- **结论：approved=true**，0 BLOCKER / **1 MAJOR** / 2 MINOR / 3 INFO，security_issues=0

> 所有结论均由本人独立亲跑得出，**不采信修复方自报**（修复方探针脚本与本报告探针互不复用）。

---

## 1. 审查方法（独立亲跑，含可复现命令）

| # | 手段 | 落点 | 结果 |
|---|---|---|---|
| M1 | 自建 PyYAML 探针（**不复用**仓库测试 helper，自行实现 `${VAR}` / `${VAR:-d}` / `${VAR:?e}` 插值） | 三 Label 值、与 env 同源、node `FA_NODE_RUNTIME_ID` 同源、raw YAML 类型、变异 6 例 | **23/23 PASS** |
| M2 | 仓库新增用例重跑（干净 worktree @`5afcaa5`） | `tests/test_info_compose_ownership_labels.py` | 5 passed |
| M3 | 变异（删 Label / 改 Label 值） | 该文件的检出能力 | 删整段 labels → **5 failed**（复现自报）；把 `runtime_id` Label 改成 `"drifted-rt"` → 4 failed / **1 passed —— 漏检点，见 MINOR-1** |
| M4 | 全量 pytest（仓库干净树，一次） | `pytest`（`-p no:cacheprovider`） | **664 passed / 1 skipped**，exit 0（与自报一致） |
| M5 | 全量 pytest（隔离 worktree @`5afcaa5`，用于排除并发污染） | 同上 | 663 passed / **2 skipped**（第 2 个 skip 是 worktree 路径导致的外部契约副本不存在，非仓库缺陷；665 用例总数一致） |
| M6 | 文档三副本一致性 | `md5sum` 04/05 六份文件 | 四份 04 = `de70f59309cc8f57a18006205d3a131b`，两份 05 = `1362e421278af98af7348acbcbd9010e`，**逐字节相同** |
| M7 | `.env.example` 两副本语义逐条核对 | 注释与 compose/`ownership.py` 语义 | 与实现一致（详见 §2 第 5 行） |
| M8 | Docker 容器名查找语义实证 | `docker inspect hermes0`（对 `hermes01` 的前缀） | `Error: No such object` → **Docker 名称查找为精确匹配，无前缀回退** |
| M9 | compose CLI 可用性如实核对 | `docker compose version`、`docker pull docker/compose:2.40.3` | 均不可用（`'compose' is not a docker command`；镜像仓库 `context deadline exceeded`）→ 修复方「无 compose CLI，改用 PyYAML 等价渲染」的如实记录**成立** |

复现命令（全部只读，不改仓库）：

```bash
# M1：自建探针（23 项断言）
.venv/bin/python /opt/data/profiles/backend_reviewer/cache/scratch/probe_compose_labels.py
# M2：新增用例
.venv/bin/python -m pytest tests/test_info_compose_ownership_labels.py -p no:cacheprovider
# M4：全量
.venv/bin/python -m pytest -p no:cacheprovider
```

---

## 2. 核销表（自报 → 独立复核 → 判定）

| # | 修复方自报 | 本人独立复核（不含自报探针） | 判定 |
|---|---|---|---|
| 1 | runtime 服务三 Label 齐全，且与 env 同源 | 自行渲染两套环境（默认 / 已注册 id）：`labels` 键集合 == `ownership.expected_labels()` 键集合（无多余/缺失）；`labels[managed]=="true"`；`labels[runtime_id] == environment[FA_RUNTIME_ID]`；`labels[node_id] == node.environment[FA_NODE_ID]` | **成立** |
| 2 | `managed` 用字符串 `"true"`（YAML 布尔的 `True` 不等值） | 直接对 raw YAML 断言类型：`type=='str'`、值 `'true'`；并用 `managed='True'` 变异喂 `verify_container_ownership()` → 报 `com.flashagent.managed 不是 true`（拒绝） | **成立** |
| 3 | node `FA_NODE_RUNTIME_ID` 与 Label 同源、语义与 `ownership.py` 一致 | 渲染断言 `node.env.FA_NODE_RUNTIME_ID == labels[runtime_id]`；读 `node/service.py::_expected_runtime_id()`（仅 HTTP 旁路 `/actions/*` 用）与 `node/control_client.py:373`（WSS 路径恒传 Console 下发的 `runtime_id`）；`ownership.py` 中 `runtime_id` 为 falsy 时不强校验、三 Label 缺失恒拒绝 | **成立**；文档「WSS 恒强校验 / 旁路可选强校验」表述与代码一致 |
| 4 | 渲染出的 Label 能通过真身校验 | 用**env 派生**的期望值（非 Label 自身值）喂 `verify_container_ownership()` → `ok=True`（默认/已注册两套）；另用 node env 派生值喂（旁路语义）→ `ok=True` | **成立** |
| 5 | 指南三副本（04/05 × 3 处）口径同步 | 六份文件 md5 两两相同；抽查三点：`runtime_id` 必须等于 Console 注册 id（04 §5 表 + §5.1、05 §3.3 + §7 + §10）、compose 与 `docker run` 等价（04 §5.1、05 §3.3）、改 Label 需 `--force-recreate`（04 §5.1） | **成立**（05 未重复 `--force-recreate`，见 MINOR-2） |
| 6 | `.env.example` 两副本注释正确 | 根 `.env.example`：`FA_RUNTIME_ID` = Console 注册 id 且 compose 同时写 env+Label、不一致即 COMMAND_REJECTED；`FA_NODE_ID` = 该 Runtime 绑定的 node_id 且生成 `com.flashagent.node_id`。`deploy/.env.example`：同口径 + 「默认 `runtime-dev-1`/`node-dev-1` 只是占位」 + `deploy/.env` 位置正确（compose 项目目录 = compose 文件所在目录） | **成立** |
| 7 | 5 新用例 + 变异删 Label 5 failed | 干净 worktree 重跑 5 passed；删 `runtime.labels` 整段 → 5 failed；恢复 → 5 passed | **成立** |
| 8 | 相关单测 29 passed | `tests/test_node_supervisor.py + tests/test_node_security.py + tests/test_info_compose_ownership_labels.py` = **29 passed** | **成立** |
| 9 | 全量 664 passed / 1 skipped | 仓库干净树一次全量：**664 passed / 1 skipped**，exit 0（基线 659 + 新增 5 = 664，自洽） | **成立** |
| 10 | 无 compose CLI，如实记录 | `docker compose version` → 无 compose 子命令；PATH 无 `docker-compose`；拉 `docker/compose` 镜像超时 | **成立**（如实记录，未伪造） |
| 11 | 「compose 路径与 docker run 路径现在等价」 | **仅 Label 语义等价成立**；容器操作等价**不成立**——compose 起的容器名与 node 目标容器名不一致（见 MAJOR-1） | **部分不成立** |

---

## 3. 问题清单

### MAJOR-1（新增发现，非本 diff 引入，但直接决定本修复的目标能否达成）：compose 容器名 ≠ node 的目标容器名

- **位置**：`deploy/docker-compose.yml:130`（`node.environment.FA_NODE_RUNTIME_CONTAINER: flash-agent-runtime`）与 `runtime` 服务（无 `container_name`）。
- **事实链**：
  1. compose 顶部 `name: flash-agent`，`runtime` 服务**未设** `container_name`（已核对 raw YAML：`container_name: None`）；
  2. compose v2 对服务的默认容器名为 `<project>-<service>-<index>` → 实际创建名是 **`flash-agent-runtime-1`**（compose v1 则是 `flash-agent_runtime_1`），二者都不等于 `flash-agent-runtime`；
  3. Node 通过 Docker Engine API 精确按名 inspect：`node/backends.py:90` → `GET /containers/{container}/json`；本人实证 Docker 名称查找**不支持前缀匹配**（`docker inspect hermes0` 对已存在的 `hermes01` 返回 `No such object`）；
  4. 结果：即使补齐三 Label 并配置 `FA_NODE_DOCKER_API`，compose 路径的 `restart/start/stop` 仍会在 `inspect` 处失败（`HTTPStatusError 404`，且 `node/service.py::_verify_action_ownership` 未捕获 → HTTP 500，而不是干净的 `COMMAND_REJECTED`）。
- **影响**：本卡修复的是「compose 起的 Runtime 永远无法被 restart/start/stop」的第二重根因；Label 补齐后**第三重根因（容器名）仍在**，compose 路径的容器动作依旧不可用。`docs/fix_log_backend_compose_ownership_labels_20261124.md:160-162`「完整前置条件现在是两条」因此不完整。
- **建议修复**（任选其一，并补测试）：
  ```yaml
  runtime:
    container_name: flash-agent-runtime   # 选项 A：显式固定名，与 node 侧同源
  ```
  ```yaml
  node:
    environment:
      # 选项 B：允许覆盖，默认对齐 compose v2 命名
      FA_NODE_RUNTIME_CONTAINER: ${FA_NODE_RUNTIME_CONTAINER:-flash-agent-runtime-1}
  ```
  并在 `tests/test_info_compose_ownership_labels.py` 增一条断言：渲染后的 `runtime.container_name`（或 node 侧默认值）与 `node.FA_NODE_RUNTIME_CONTAINER` 一致。
- **证据边界（如实声明）**：本机无 compose CLI 且无法拉取 compose 镜像（M9），命名规则依据 compose v2 规范 `<project>-<service>-<index>`；Docker「名称精确匹配」已实证（M8）。任一 compose 主机上 `docker compose ps` 即可二次确认容器名。

### MINOR-1：新用例中的归属校验是**自指**的，无法发现 Label 漂移

- **位置**：`tests/test_info_compose_ownership_labels.py:94-107`。
- **问题**：`verify_container_ownership(..., node_id=labels[node_id], runtime_id=labels[runtime_id])` 把 Label 自身值当作期望值，因此该用例只能捕捉「Label 缺失 / `managed` 非 `true`」，**捕捉不到「Label 值 ≠ Console 注册 id」**这一本卡最核心的失败模式。
- **实证**：把 `com.flashagent.runtime_id` 改成字面量 `"drifted-rt"` 后重跑该文件 → **4 failed / 1 passed**，唯一 PASS 的正是这条用例。
- **建议**：期望值改由 env 派生（`env.get("FA_RUNTIME_ID", "runtime-dev-1")` / `env.get("FA_NODE_ID", "node-dev-1")`）后喂入；本报告探针 M1 已按此写法验证可通过。

### MINOR-2：文档口径不对称，且 04/05 的容器名示例互相矛盾

- **位置**：`docs/deployment/04_node_supervisor.md:131-134`（node 示例 `FA_NODE_RUNTIME_CONTAINER=flash-agent-runtime`）vs `docs/deployment/05_runtime.md:104`（runtime 示例 `--name fa-runtime-1`）；`05 §3.3` 的 compose 说明未提「改 Label 需重建」与「容器名指向」。
- **影响**：按 04 的示例部署 Node、按 05 的示例部署 Runtime 的操作者，容器名不一致 → 与 MAJOR-1 同样的 404；05 单独阅读的读者缺少重建提示。
- **建议**：04/05/06 统一容器名示例；在 04 §5 规则表补一行「`FA_NODE_RUNTIME_CONTAINER` 必须等于**实际容器名**（compose 路径见 MAJOR-1）」，并把 `--force-recreate` 提示同步到 05 §3.3（三副本同步）。

### INFO-1：测试插值器不支持 `${VAR:?msg}`

`tests/test_info_compose_ownership_labels.py:25` 的正则只覆盖 `${VAR}` / `${VAR:-d}`，`${FA_RUNTIME_INTERNAL_TOKEN:?必须设置…}` / `${FA_NODE_ACTION_TOKEN:?…}` 会原样保留。当前不影响任何断言，但若将来 Label 改用 `:?` 形态会被静默放过——建议对 `:?` 显式抛错或在注释中声明支持范围。

### INFO-2：新用例假定 `labels` 是 mapping 形式

compose 同时支持 `- "k=v"` 列表形式；若有人改写，`.items()` 会抛 `AttributeError` 而非给出清晰失败信息。建议加 `assert isinstance(labels, dict)`（不是行为缺陷，仅为可诊断性）。

### INFO-3：共享 `dir` workspace 在审查期间被另一 worker 并发修改（评审流程风险）

- 本人首次 `git status` 为干净；审查中仓库出现另一 worker 的未提交改动（`console/api/routes/runner_policy.py` 等 UI12 runner-policy 新功能，`git status` 可见 8 个 M + 4 个 ??）。
- 后果：同目录下第二次全量 pytest 因该在途改动出现 2 failed（`test_openapi_contract_sync` 报告 `/api/v1/runner-policy*` 未进契约），与本次修复**无关**。
- 处理：本人改用 `git worktree` 在 `5afcaa5` 干净检出复核（M5），并**未**触碰对方工作树（未 `stash`、未 `checkout`、未 `reset`）。
- 建议：评审类卡片使用独立 worktree（`workspace_kind=worktree`），避免评审证据被在途改动污染。
- 附：修复日志写「Docker 26.1.4」，实测 `Docker version 26.1.5+dfsg1`——噪音级差异，不影响结论。

---

## 4. 安全审查清单（本次变更面）

| 检查项 | 结论 |
|---|---|
| 硬编码敏感信息 | 无新增（Label 仅含 `true` / node_id / runtime_id，均为标识符；未引入密钥） |
| 归属校验是否被本变更削弱 | 未削弱：三 Label 缺失仍 fail-closed；`FA_NODE_VERIFY_LABELS` 默认 `1` 未变 |
| 越权操作面 | 无新增端口/接口；`node` 仍 `expose` 不发布、`cap_drop: ALL`、无 `docker.sock` |
| 冒用 Label 伪造归属 | 属既有威胁模型（能改容器 Label 者已握 Docker API）；本次未扩大 |
| SQL 注入 / XSS / CSRF / 文件上传 / 密码哈希 | 本次变更面不涉及（无 API、无 DB、无模板、无上传） |
| 事务 / N+1 | 不涉及 |

`security_issues = 0`。

---

## 5. 结论

- **approved = true**：3 个 commit 的交付物（三 Label + `FA_NODE_RUNTIME_ID` + 文档/示例口径 + 回归用例）**内容正确、同源关系成立、用例真能红灯**，`e9092b7..5afcaa5` 范围内无 BLOCKER、无安全问题。
- **但**：MAJOR-1 说明「compose 路径可被 Node 操作」这一**最终目标**仍未达成（容器名第三重根因）。该缺陷不在本 diff 引入，故不阻断本次 label 修复的验收，但必须单独跟踪（已建子卡 → `backend_dev`）。
- 建议后续：修 MAJOR-1 + MINOR-1 + MINOR-2 后，用一台有 compose CLI 的主机补一次 `docker compose config` / `docker compose ps` 实证。

### 分级汇总

| 级别 | 数量 | 编号 |
|---|---|---|
| BLOCKER | 0 | — |
| MAJOR | 1 | MAJOR-1（compose 容器名 ≠ node 目标容器名） |
| MINOR | 2 | MINOR-1（自指断言）、MINOR-2（文档示例/口径不对称） |
| INFO | 3 | INFO-1、INFO-2、INFO-3 |
| 安全 | 0 | security_issues=0 |
