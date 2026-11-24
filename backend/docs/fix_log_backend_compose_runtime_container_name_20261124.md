# 修复日志：compose 起的 Runtime 容器名 ≠ Node 的目标容器名（容器操作第三重根因）

- 日期：2026-11-24
- 任务卡：`t_a1acf44c`（来源：`t_0e039f2c` compose 归属 Label 快审 R1 的 **MAJOR-1**，
  报告 `docs/code_review_report_compose_labels_r1.md`，commit `2e29311`）
- 结论：**已修复**。`deploy/docker-compose.yml` 的 `runtime` 服务显式固定
  `container_name: flash-agent-runtime`，与 `node.environment.FA_NODE_RUNTIME_CONTAINER`
  以及 `node/` 代码默认值三者逐字一致；新增回归用例把「渲染后的实际容器名 == Node 目标容器名」
  钉死，并有变异验证（去掉 `container_name` 即复现原缺陷 → 红灯）。

## 1. 缺陷与根因链

补齐三个归属 Label（`t_5a22757f`）之后，compose 路径的 restart/start/stop **仍然不可用**，
因为 Node 根本 inspect 不到容器：

| # | 事实 | 证据位置 |
|---|---|---|
| 1 | compose 工程名 `flash-agent`，`runtime` 服务**没有** `container_name` | `deploy/docker-compose.yml`（修复前 raw YAML `container_name: None`） |
| 2 | compose v2 默认命名 `<project>-<service>-<index>` → 实际创建名 **`flash-agent-runtime-1`**（v1 是 `flash-agent_runtime_1`） | Compose 默认命名规则 |
| 3 | Node 的目标名是 **`flash-agent-runtime`** | `deploy/docker-compose.yml` `node.environment.FA_NODE_RUNTIME_CONTAINER`（修复前 130 行） |
| 4 | Node 走 Docker Engine API 按**精确名** inspect，Docker 名称查找**无前缀回退** | `node/backends.py::DockerApiBackend.inspect` → `GET {base}/containers/{container}/json` |
| 5 | 结果：inspect 404 → 拿不到 Label → 归属校验无从谈起，动作全部失败 | 同上 |

即：`t_5a22757f` 修的是「第二重根因（Label 缺失）」，本卡修「第三重根因（容器名）」。
修复前的前置条件清单（`fix_log_backend_compose_ownership_labels_20261124.md` §4「两条」）
因此不完整，已同步更正为三条。

## 2. 修复

### `deploy/docker-compose.yml`（runtime 服务，方案 A）

```yaml
  runtime:
    profiles: ["full"]
    <<: *common-security
    # 容器名必须与 node 服务的 FA_NODE_RUNTIME_CONTAINER 逐字相同：Node 走 Docker Engine
    # API 按精确名 inspect（GET /containers/{name}/json，Docker 名称查找无前缀回退），
    # 名字对不上就是 404 → 容器动作全部失败。compose v2 默认名是 <project>-<service>-1
    # （即 flash-agent-runtime-1），因此这里显式固定；该值同时等于 node/ 代码默认值
    # （SupervisorConfig.from_env 的 "flash-agent-runtime"）。
    container_name: flash-agent-runtime
```

为什么选 A（而不是把 node 侧默认值改成 `flash-agent-runtime-1`）：

- 改动只有一行，且**不需要**每个部署方再记一个新的默认值；
- 与 Node 代码默认值 `node/supervisor.py::SupervisorConfig.from_env`
  `os.environ.get("FA_NODE_RUNTIME_CONTAINER", "flash-agent-runtime")` 天然一致——`docker run`
  不带该变量时也落在同一个名字上，少一个坑；
- 不依赖 compose 的版本相关命名规则（v2 用 `-`、v1 用 `_`），`container_name` 两种客户端
  都照字面使用。

注意：容器名是**创建期属性**。已存在的 `flash-agent-runtime-1` 不会被改名，需要
`docker compose --profile full up -d --force-recreate runtime` 重建，并清掉残留旧容器
（`docker rm -f flash-agent-runtime-1`）。04 §5.1 / 05 §3.3 都写了这一点。

### 回归用例（`tests/test_info_compose_ownership_labels.py`）

1. **新增** `test_node_target_container_is_the_one_compose_creates[defaults|registered-ids]`：
   渲染后的实际容器名（`container_name`，缺省时按 compose v2 规则
   `<project>-<service>-1` 计算）必须等于 `node.environment.FA_NODE_RUNTIME_CONTAINER`，
   且目标名里不能残留未渲染的 `${...}`；
2. **新增** `test_node_code_default_container_matches_compose`：`SupervisorConfig.from_env()`
   在 `FA_NODE_RUNTIME_CONTAINER` 未设置时的默认值，也必须等于 compose 实际容器名
   （把「代码默认值」这一侧也钉住）；
3. **MINOR-1 修正** `test_compose_labels_pass_ownership_verification`：期望的
   `node_id` / `runtime_id` 改为由 **env 派生**
   （`env.get("FA_NODE_ID", "node-dev-1")` / `env.get("FA_RUNTIME_ID", "runtime-dev-1")`），
   不再把渲染出的 Label 自己的值当期望值喂回 `verify_container_ownership()`——原写法是自指，
   Label 漂移时两边一起变，用例永远 PASS；
4. 顺带（INFO-2）`labels`/`environment` 兼容 compose 的 mapping 与 `K=V` 列表两种写法，
   列表形不再 `AttributeError`。

### 部署指南（三份同源副本，md5 逐字节一致）

`backend/flash-agent-backend/docs/deployment/`、`/opt/data/projects/flash-agent/docs/deployment/`、
`frontend/flash-agent-frontend/docs/deployment/`：

- **04 §2 变量表**：`FA_NODE_RUNTIME_CONTAINER` 一行写明「必须与实际容器名逐字相同」+
  两条路径各自的取值（compose = `flash-agent-runtime`，`docker run` = `--name` 的值）；
- **04 §3.3**：node 启动示例由 `FA_NODE_RUNTIME_CONTAINER=flash-agent-runtime` 改为
  **`fa-runtime-1`**，与 05 §3.3 的 `docker run --name fa-runtime-1` 统一（此前照两份示例部署
  必然 404）；代码块下方补「名字必须等于 05 §3.3 的 `--name`」说明；
- **04 §5 规则表**：新增第 7 条——**目标容器名必须等于实际容器名**，并说明 compose v2 默认名；
- **04 §5.1**：compose 片段加入 `container_name`，补「删/改 `container_name` 就必须同步改
  `node.environment.FA_NODE_RUNTIME_CONTAINER`」，并把「容器名也是创建期属性、需清理旧容器」
  写进重建提示；
- **05 §3.3**：`docker run` 注释补 `--name` 必须等于 Node 的 `FA_NODE_RUNTIME_CONTAINER`；
  compose 说明块补 `container_name`、容器名硬约束，并**同步 `--force-recreate` 提示**
  （此前只在 04 有）；
- **05 §7** 差异表「容器名」一栏：补「Node 的 `FA_NODE_RUNTIME_CONTAINER` 必须填该实例实际名，
  compose 路径固定 `flash-agent-runtime`」。

## 3. 验证（真实执行）

### 3.1 compose 渲染

> **环境限制（如实记录）**：本机 Docker 但**没有 compose 插件/独立二进制**
> （`docker compose version` → `docker: 'compose' is not a docker command.`，PATH 上也无
> `docker-compose`）。因此**没有跑过 `docker compose config`**；改用等价手段：PyYAML 解析 +
> compose 变量插值子集（`${VAR}` / `${VAR:-default}`）渲染。探针脚本
> `verify_container_name.py`，输出 `VERDICT: PASS (10/10 checks)`：

```
== compose CLI ==
available=False :: See 'docker --help'

== render: default env ==
project = flash-agent
runtime.container_name (raw)      = flash-agent-runtime
runtime.container_name (rendered) = flash-agent-runtime
compose v2 default (if unset)     = flash-agent-runtime-1
node.FA_NODE_RUNTIME_CONTAINER    = flash-agent-runtime
runtime labels                    = {'com.flashagent.managed': 'true', 'com.flashagent.node_id': 'node-dev-1', 'com.flashagent.runtime_id': 'runtime-dev-1'}
node.FA_NODE_RUNTIME_ID           = runtime-dev-1
[check] actual == target          : True   ('flash-agent-runtime' vs 'flash-agent-runtime')
[check] labels managed == 'true'  : True
[check] label runtime_id == env   : True
[check] node FA_NODE_RUNTIME_ID   : True

== render: registered ids ==
runtime.container_name (rendered) = flash-agent-runtime
node.FA_NODE_RUNTIME_CONTAINER    = flash-agent-runtime
runtime labels                    = {'com.flashagent.managed': 'true', 'com.flashagent.node_id': '0bdd4f56-79f5-417b-95b6-7602071ff537', 'com.flashagent.runtime_id': 'a22e5536-9bbd-4cb9-bc9b-4b65aa52be7f'}
node.FA_NODE_RUNTIME_ID           = a22e5536-9bbd-4cb9-bc9b-4b65aa52be7f
[check] actual == target          : True
[check] labels managed == 'true'  : True
[check] label runtime_id == env   : True
[check] node FA_NODE_RUNTIME_ID   : True

== docs 三副本 md5 ==
04_node_supervisor.md: IDENTICAL ['9680c232cca2cc99706badc7a2c60646']
05_runtime.md: IDENTICAL ['c854e9c7c106c72212000bb7b7f76d87']

VERDICT: PASS (10/10 checks)
```

### 3.2 相关单测

```
.venv/bin/python -m pytest -o addopts="" -q \
  tests/test_info_compose_ownership_labels.py tests/test_node_security.py tests/test_node_supervisor.py
→ 32 passed, 1 warning in 3.87s
```

单文件：`8 passed`（原 5 个，新增 3 个：容器名 2 个参数化 + 代码默认值 1 个）。

### 3.3 变异验证（证明用例真的在测容器名 / Label）

每次变异后运行 `tests/test_info_compose_ownership_labels.py`，恢复后 md5 与备份一致：

| 变异 | 结果 | 说明 |
|---|---|---|
| ① `node.FA_NODE_RUNTIME_CONTAINER` 改成 `flash-agent-runtime-1` | **2 failed, 6 passed** | 容器名一致性用例红灯（node 侧漂移） |
| ② `runtime.container_name` 改成 `flash-agent-runtime-abc` | **3 failed, 5 passed** | 一致性用例 ×2 + 代码默认值用例红灯（runtime 侧漂移） |
| ③ 删掉 `container_name`（回到 compose v2 默认 `flash-agent-runtime-1`） | **3 failed, 5 passed** | **原缺陷复现**：默认名 ≠ 目标名 |
| ④ Label `com.flashagent.runtime_id` 改成字面量 `drifted-rt` | **5 failed, 3 passed** | 其中 `test_compose_labels_pass_ownership_verification` 由「原写法 PASS」变为 **FAIL** → MINOR-1 自指断言已修好 |

恢复后单文件 `8 passed`，`deploy/docker-compose.yml` md5 与变异前备份相同
（`b95560929cc7e8ca7cc1faa6a7ad51c2`）。

### 3.4 全量 pytest

在**隔离 worktree**（`git worktree add <scratch>/wt-container-name <commit>`，即只含目标提交的干净树；
共享工作目录里同期有其他 worker 的在途改动，不参与本卡验收）执行，`-o addopts=""` + `--junitxml`：

| 提交 | 内容 | 结果 |
|---|---|---|
| `2746977`（本卡两个 commit，**含**同期已提交的 profile-injection） | 本卡提交后的集成口径 | **729 passed, 2 skipped, 0 failed**（exit 0，228s） |
| `202360c`（本卡代码/用例/指南 commit，不含上述同期提交） | 只验本卡改动 | **695 passed, 2 skipped, 0 failed**（exit 0，239s） |

- `2 skipped` 均为环境/平台既有 skip：`test_fs_guard::test_f_type_read_is_unsigned`（64 位平台）、
  `test_openapi_contract_sync[<外部 docs 副本>]`（worktree 内不存在
  `/opt/data/profiles/backend_dev/cache/docs/contracts/openapi.json`，**worktree 环境导致**，
  与改动无关——与上一卡快审记录一致）；
- 新用例 8 个全部 passed（原 5 个 + 本卡 3 个）。
- **与卡面基线 664 的口径差异**：664 是 `t_0e039f2c` 当时的树；此后 UI-12 runner-policy
  （`4b7b9f6` 记录 693）与 profile-injection（`7009779`）陆续合入，测试数已增长。可比的口径是：
  本卡只**新增 3 个用例**，全量 **0 failed / exit 0**；用 `git checkout 4412f2a --
  tests/test_info_compose_ownership_labels.py` + `--collect-only` 实测该文件当时为 5 个用例、
  本卡为 8 个，增量即 3。
- 共享工作目录在**他人未提交改动**期间的一次全量跑出现
  `tests/test_bug_r3_001_provider_failure.py::test_end_to_end_provider_500_approval_failed_then_retry`
  失败；该改动随后提交（`7009779`）后，上表 HEAD 口径已复跑为 0 failed，确认与本卡无关。

## 4. 影响面与后续动作

- 只改 `deploy/docker-compose.yml` + 单测 + 部署指南；**无 API / DB / 契约变更**。
- 人类启用容器操作的**完整前置条件现在是三条**（04 §2/§5、05 §3.3 已写明）：
  1. `FA_NODE_DOCKER_API`（TLS，非 `docker.sock`）；
  2. Runtime 容器带三个归属 Label，且 `runtime_id` 等于 Console 注册 id；
  3. Node 的 `FA_NODE_RUNTIME_CONTAINER` 等于 Runtime **实际容器名**（compose 路径已是
     `flash-agent-runtime`）。自查：
     ```bash
     docker compose --profile full ps                      # runtime 的 NAMES 列
     docker inspect flash-agent-runtime --format '{{.Name}}'
     ```
- **遗留（不在本卡范围，已单独建卡 `t_5ba42913`）**：`node/service.py::_verify_action_ownership` 未捕获
  `httpx.HTTPStatusError`，容器名/label 不对时 inspect 404 会冒泡成 HTTP 500，而不是干净的
  `COMMAND_REJECTED`（本卡修好后正常路径不再触发，但错配时仍是 500）。
- 回滚：`git revert` 本卡 commit；回到「compose 实际名 `flash-agent-runtime-1` ≠ Node 目标名」的
  不可用状态。

## 5. 变更文件

- `deploy/docker-compose.yml`：runtime 服务新增 `container_name: flash-agent-runtime`
- `tests/test_info_compose_ownership_labels.py`：容器名一致性 + 代码默认值用例；
  MINOR-1 期望值改为 env 派生；labels/env 兼容列表形写法
- `docs/deployment/04_node_supervisor.md`、`docs/deployment/05_runtime.md`
  （+ `/opt/data/projects/flash-agent/docs/deployment/`、`frontend/flash-agent-frontend/docs/deployment/`
  两份同步，三份 md5 一致）
- `docs/fix_log_backend_compose_ownership_labels_20261124.md`：前置条件由「两条」更正为「三条」
