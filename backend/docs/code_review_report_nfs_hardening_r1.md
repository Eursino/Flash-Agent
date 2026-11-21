# 代码审查报告 · FlashAgent 后端 · NFS 加固复审（R1）

- **任务**：`t_3d5dd41c`（复审 `t_b41cb380` 的 4 个 commit：`6908053` / `17d4089` / `50395e3` / `4129c96`）
- **审查对象**：`/opt/data/projects/flash-agent/backend/flash-agent-backend` @ `4129c96`（工作树 clean）
- **审查人**：backend_reviewer（唯一 worker）
- **审查时间**：2026-11-21
- **结论**：**approved = false** —— 0 BLOCKER / **2 MAJOR** / 5 MINOR / 4 INFO。
  核心加固（fail-closed 存储守卫、写闸默认值不变、本地盘无回归）**逐项核销通过且复跑无回归**；
  但"升级前存储自查"这一**安全规程本身是空操作**（MAJOR-01），且 fsguard 存在一种 **URL 形式绕过**（MAJOR-02）。
  两处都是小改动，修完即可复审通过。

> 本轮只审查，未修改任何产品代码；报告与本轮复跑日志进入仓库 `docs/`（本地 commit，未 push）。

---

## 0. 审查方法（不采信声明，逐项自证）

| 手段 | 说明 |
|---|---|
| 静态审查 | 逐行读 `console/db/fsguard.py`(253 行)、`console/db/base.py` 写闸段、`console/main.py` lifespan、`console/config.py`、`deploy/entrypoint-console.sh`、`deploy/Dockerfile.console`、`deploy/docker-compose.yml` |
| 魔法数字核对 | 与 **/usr/include/linux/magic.h**（本机内核头文件）逐条比对，不凭记忆 |
| 真实进程取证 | 真实 nfs4 挂载上跑 CLI 与 uvicorn；tmpfs 上跑 CLI 放行 |
| 真实容器取证 | 从 HEAD **重新构建镜像**（`fa-review-check:r1`，build exit=0），本地卷启动、`/health`、`/ready`、HEALTHCHECK |
| 全量回归 | 亲自复跑 `pytest`（425 用例）与 `tests.e2e.run_story`，输出重定向到文件后读摘要 |
| 文档一致性 | `diff -r` 项目级 vs 仓库副本；逐条把 §4.1/§2.5 的机理描述与代码事实对照 |
| 环境 | 容器内 Python **3.13.5**（`venv`），`os.statfs` **不存在**、`os.statvfs` 存在、`libc.statfs`/`statfs64` 存在（实测）；容器镜像 `python:3.13-slim` |

挂载事实（本轮实测，与修复日志一致）：`/opt/data` 本身是 ext4（`/dev/sdb1`），
但 `/opt/data/projects` 与 `/opt/data/profiles` 是 **nfs4**（`192.168.112.25`）——
即**工作区本身就在 NFS 上**，天然可复现"误部署"。

---

## 1. 逐项核销

### 1.1 fsguard 正确性

| # | 检查项 | 结论 | 证据 |
|---|---|---|---|
| 1.1.1 | ctypes `statfs` 缓冲区安全 | ✅ | `create_string_buffer(256)`，`struct statfs` 本机 x86_64 为 120 字节，`statfs64` 同量级；只读首字段 `f_type`，不绑定后续布局；`c_long` 本机 8 字节与 `__fsword_t` 一致 |
| 1.1.2 | `use_errno` / 错误处理 | ✅ | `CDLL(None, use_errno=True)`；返回值非 0 时 `get_errno()` + `os.strerror` 抛 `OSError`；`statfs`/`statfs64` 双符号回退 |
| 1.1.3 | `os.statfs` 分支 | ✅ | Python 3.13.5 实测 `hasattr(os,"statfs")=False`，代码注释与事实一致；分支为将来标准库实现预留 |
| 1.1.4 | 魔数清单核对 | ⚠️ 16/19 可本地核对 | `linux/magic.h` 确认：NFS `0x6969`、CIFS `0xFF534D42`、SMB2 `0xFE534D42`、SMB `0x517B`、FUSE `0x65735546`、**Ceph `0x00c36400`**、AFS `0x5346414F`、9P `0x01021997`、CODA `0x73757245`；本地 ext `0xEF53`、XFS `0x58465342`、Btrfs `0x9123683E`、tmpfs `0x01021994`、overlayfs `0x794C7630`、ramfs `0x858458F6`、OCFS2 `0x7461636F`。**Lustre `0x0BD00BD0` / GPFS `0x47504653` / ZFS `0x2FC12FC1` 该头文件未导出，本机无法核对**（见 I-02） |
| 1.1.5 | 未知类型放行 | ✅ 合理且已文档化 | 本地文件系统无法穷举；已知网络盘全部显式列出；02 章 §4.1 明确"未知类型按本地放行" |
| 1.1.6 | statfs 失败 → 拒绝 | ✅ | `except OSError` → `StorageFilesystemError`（无法验证即拒绝），比"未知放行"更严，方向正确 |
| 1.1.7 | 库文件不存在 → 最近祖先 | ✅ | `probe_path()` 逐级上溯；实测 `--database-url …/console.db`（文件不存在）→ 探测到目录 `…/backend/flash-agent-backend` → NFS 命中 |
| 1.1.8 | 接入点：entrypoint 迁移前 | ✅ | `deploy/entrypoint-console.sh`：`set -eu` 后**第一件事**就是 `python -m console.db.fsguard`，早于 `migrate_and_bootstrap.py`；失败即退出，连迁移都不写网络盘 |
| 1.1.9 | 接入点：lifespan | ✅ | `console/main.py` 启动事件内、`plane.start()` 之前；导入 `console.main` 不触发判定 |
| 1.1.10 | 无绕过路径 | ❌ **有绕过** | URI 形式的 SQLite URL 会把探测路径落到 CWD（见 **MAJOR-02**）；另有两处接入薄弱点（见 MINOR-05） |
| 1.1.11 | `FA_DB_FS_GUARD_ENABLED` documented | ⚠️ | 已登记于 02 章 §2.2、`.env.example:11`、`deploy/.env.example:18`；但空值/非法值的行为未文档化（MINOR-04） |
| 1.1.12 | 32 位平台 | ❌ | `c_long.from_buffer` 有符号读，32 位平台上 CIFS/SMB2 魔数变负数 → 漏拦（MINOR-02） |
| 1.1.13 | 非 Linux 平台 | ❌ | macOS/BSD 的 `statfs` 首字段不是 `f_type`，读到垃圾 → 归 unknown → **静默放行**（MINOR-03） |

真实进程取证（本轮亲自执行，非引用）：

```
$ .venv/bin/python -m console.db.fsguard --database-url "sqlite:////opt/data/projects/flash-agent/backend/flash-agent-backend/console.db"
[fsguard] ERROR Console 热库位于网络文件系统 NFS（path=/opt/data/projects/flash-agent/backend/flash-agent-backend，f_type=0x00006969），拒绝启动。
…（硬约束/事故机理/处理办法/文档位置/逃生阀共 7 行）
EXIT=1

$ .venv/bin/python -m console.db.fsguard --database-url "sqlite:////dev/shm/console.db"
[fsguard] OK 热库路径=/dev/shm 文件系统=tmpfs (f_type=0x01021994)
EXIT=0

$ uvicorn console.main:app（FA_DATABASE_URL 指向上述 NFS 路径）
console.db.fsguard.StorageFilesystemError: Console 热库位于网络文件系统 NFS（path=…/var/nfsprobe2/console.db，f_type=0x00006969），拒绝启动。
ERROR:    Application startup failed. Exiting.
UVICORN_EXIT=3
```

### 1.2 写闸可配（`17d4089`）

| # | 检查项 | 结论 | 证据 |
|---|---|---|---|
| 1.2.1 | 默认 6000 = 原版行为 | ✅ | `git show 17d4089` 原式 `wait = LOCK_RETRY_TOTAL_SECONDS + 1.0`（=5.0+1.0=6.0s）被替换为 `budget if timeout is None`，`budget=6.000s`，**逐位等价** |
| 1.2.2 | 边界 100~600000 裁剪 + 告警一次 | ✅ | 代码 `<MIN`/`>MAX` 裁剪；`_warn_once` 用模块级 set 去重；用例 `test_below_minimum_clamped`/`test_above_maximum_clamped`/`test_warning_printed_once` 覆盖 |
| 1.2.3 | 非法值回落 | ⚠️ 有缺口 | `abc`/`0x10`/`nan`/空值 → 6000 并告警 ✅；但 **`inf` / `-inf` / `1e999` → `OverflowError` 逃逸**（MINOR-01，实测） |
| 1.2.4 | `try_begin_immediate` 不受影响 | ✅（声明成立） | `try_begin_immediate` 显式传 `timeout=0.25`；`_acquire_write_gate` 的 `wait` 取 `timeout`，与预算解耦；用例 `test_touch_gate_override_path_unchanged` 实测 0.05s 即返回（<0.5s），不受 60000ms 配置影响 |
| 1.2.5 | 超时错误信息带实际预算 | ✅ | `database is locked (write gate timeout after 6.00s; FA_WRITE_GATE_TIMEOUT_MS; holder: …)` |
| 1.2.6 | 登记 | ✅ | `.env.example`、`deploy/.env.example`、02 章 §2.7，均写明"仅用于慢速本地盘调优，不构成对 NFS 的支持" |
| 1.2.7 | 用例 | ✅ 12 条 | `tests/test_write_gate_config.py`；实测收集 12 条 |
| 1.2.8 | 每次读环境变量 | ✅ | 无缓存；副作用：每写都 `os.environ.get`（成本可忽略） |

### 1.3 本地盘部署无回归

| # | 检查项 | 结论 | 证据 |
|---|---|---|---|
| 1.3.1 | 全量 pytest | ✅ | **425 tests collected / 全部 `.`（无 s/F/E）/ EXIT=0**，1 warning（Starlette 弃用） |
| 1.3.2 | 新增用例数量 | ✅ | 两个新文件合计 **66 collected**（fs_guard 54 + write_gate 12），与修复日志一致；425 = 基线 359 + 66 |
| 1.3.3 | E2E `run_story` | ✅ | **44 × `[PASS]` / 0 FAIL / `RESULT: PASS` / EXIT=0** |
| 1.3.4 | 真实容器：本地盘通过 → 迁移 → healthy | ✅ **本轮重建镜像独立取证** | 从 HEAD `docker build`（exit 0）→ 命名卷 `/data`：`[fsguard] OK … XFS (f_type=0x58465342)` → `0001_initial…0005_artifact_status` 全迁移 → `Application startup complete` → `GET /health 200` → `State.Health = healthy` |
| 1.3.5 | 容器内 `/ready` | ✅ | `{'status':'ok','database':{'journal_mode':'wal','synchronous':2,'user_version':5,'table_count':28},'storage':{'guard_enabled':True,'writable':True,…}}` |
| 1.3.6 | 证据文件真实性 | ✅ | `docs/evidence/nfs_hardening_20261121/container_local4.log` 的时序/日志格式与我的真实运行一致（该次 `/data` 未挂卷 → overlayfs；我这次挂命名卷 → XFS，两者都是本地盘，均可放行） |
| 1.3.7 | 容器级 NFS 拒绝 | ⚠️ 本沙箱不可行（与 4129c96 说明一致） | 实测：`-v $PWD/var/nfsprobe3:/data` 后容器内 `grep " /data " /proc/mounts` → `/dev/mapper/centos-root /data xfs`，容器用户对 `/data` 无写权限。docker daemon **看不到本工作区的 NFS 子挂载**，bind 实际落在 daemon 宿主磁盘（XFS）→ 守卫如实报 XFS 放行，随后迁移因权限失败退出。这**不是**守卫缺陷，但暴露一个运维坑（见 I-04）。NFS 拒绝的取证以真实进程（CLI exit=1 / uvicorn exit=3）为准 |

### 1.4 文档一致性

| # | 检查项 | 结论 | 证据 |
|---|---|---|---|
| 1.4.1 | 02 §4.1 机理与代码事实一致 | ✅ | 2.8s vs 0.3s、6s 预算、holder 栈（`plane.py:408`/`hub.py:285` 均为真实 `begin_immediate` 调用点，grep 确认）、四环节 fail-closed 表、错误信息样例、逃生阀 —— 与 `fsguard.py` 及 `entrypoint-console.sh` 逐条对应 |
| 1.4.2 | 02 §1.2 entrypoint 四步 | ✅ | "0. 存储检测 → 1. 迁移 → 2. 引导 → 3. uvicorn" 与脚本顺序一致 |
| 1.4.3 | 02 §2.2 / §2.7 变量登记 | ✅ | 名称、默认值、范围、告警语义与代码一致 |
| 1.4.4 | 08 §2.5 升级规程可操作 | ⚠️ 有一处不可执行 | 四小节结构完整、禁止表具体、DB 三件套/`wal_checkpoint(TRUNCATE)` 正确；但 **§2.5.1 第 2 步的 `docker exec … --database-url "$FA_DATABASE_URL"` 在宿主机展开为空 → 只打印 SKIP 且 exit 0**（MAJOR-01）。02 §4.1 的自查命令同样问题 |
| 1.4.5 | 项目级 vs 仓库副本 | ✅ | `diff -r docs/deployment` 项目级 vs 仓库：**无差异**（12 个文件）；`cmp` 02/08 逐字节一致 |

---

## 2. 新发现问题（分级）

### MAJOR-01 · 升级前"存储自查"命令是空操作（文档，2 处）

`08_operations.md:246` 与 `02_console.md:273`：

```bash
docker exec flash-agent-console-1 python -m console.db.fsguard \
  --database-url "$FA_DATABASE_URL"
```

`$FA_DATABASE_URL` 由**宿主机 shell** 展开（容器环境变量在宿主机不存在）→ 传入空串 → `database_path("")` 返回 `None` → CLI 打印 SKIP 并 **exit 0**。实测：

```
$ docker exec fa-rv-local python -m console.db.fsguard --database-url "$FA_DATABASE_URL"
[fsguard] SKIP  (in-memory-or-non-sqlite)
EXIT_host_expanded=0

$ docker exec fa-rv-local sh -c 'python -m console.db.fsguard --database-url "$FA_DATABASE_URL"'
[fsguard] OK 热库路径=/data/flash_agent_console.db 文件系统=XFS (f_type=0x58465342)
EXIT_in_container=0
```

**影响**：这是"升级前检查"里唯一拦住 NFS 误部署的手工步骤。按文档照做 = 什么都没检查，退出码还是 0（只有肉眼发现 `SKIP` ≠ `OK` 才能察觉）。事故的防复发链条在这里断了一环。
**修复**（二选一）：

```bash
# A. 容器内展开
docker exec flash-agent-console-1 sh -c 'python -m console.db.fsguard --database-url "$FA_DATABASE_URL"'
# B. 写死与 02 章 §2/§4 一致的路径
docker exec flash-agent-console-1 python -m console.db.fsguard --database-url sqlite:////data/flash_agent_console.db
```

同步修 `02_console.md` §4.1 的自查块，并把"期望 `[fsguard] OK`；出现 `SKIP`/`ERROR` 都算未通过"写进检查项（当前只写"输出 OK 才继续"）。

### MAJOR-02 · `file:` URI 形式的 SQLite URL 可绕过守卫

`fsguard.database_path()` 只认 `sqlite:///` 前缀，其余一律判为"内存/非 sqlite"→ **SKIP 放行**。而 SQLAlchemy 的 pysqlite 方言**接受** URI 形式（实测 `create_db_engine` 通过并成功建表）：

```
$ cd /tmp  # 任意本地目录
$ python -m console.db.fsguard --database-url "sqlite:///file:/opt/data/…/var/nfs_target.db?uri=true"
[fsguard] OK 热库路径=. 文件系统=overlayfs (f_type=0x794c7630)      ← 探的是 CWD
EXIT=0

$ python -m console.db.fsguard --database-url "sqlite:////opt/data/…/var/nfs_target.db"
[fsguard] ERROR … NFS（path=…/var，f_type=0x00006969），拒绝启动。
EXIT=1
```

**影响**：把 `FA_DATABASE_URL` 写成 `sqlite:///file:/data/x.db?uri=true`，entrypoint 与 lifespan 两处守卫都会去 statfs **当前工作目录**（容器内 `/app`，本地 overlay），于是放行、迁移与写入全部落到 NFS —— 正是本次事故的场景。当前随包配置都用 `sqlite:////…`，所以是**潜在**问题而非现网问题；但守卫的职责就是拦住"配错"。
**修复建议**：用 `sqlalchemy.engine.make_url(url)` 解析（`url.drivername.startswith("sqlite")`、`url.database`、剥离 query），无法解析的 sqlite URL **按 fail-closed 拒绝**；顺手把 `sqlite+pysqlite://`（当前判 SKIP，但 `create_db_engine` 会拒绝，故无实际风险）并入同一逻辑。

### MINOR-01 · `FA_WRITE_GATE_TIMEOUT_MS=inf` 使写路径抛 `OverflowError`

```
raw='inf'    -> RAISED OverflowError: cannot convert float infinity to integer
raw='1e999'  -> RAISED OverflowError: cannot convert float infinity to integer
raw='nan'    -> 6000（正常回落）
try-path with inf: RAISED OverflowError    ← 尽力路径同样受影响（budget 在 timeout 分支之前计算）
```

`int(float(raw))` 的 `inf` 分支抛 `OverflowError`，`except ValueError` 抓不到 → 每个写请求 500，与 02 章 §2.7"非法值回落 6000"不符。
**修复**：`except (ValueError, OverflowError)`，并显式拒绝非有限值（`math.isfinite`）；
`budget = write_gate_timeout_seconds()` 移到 `timeout is None` 分支内，让尽力路径完全不受该配置影响（与声明一致）。

### MINOR-02 · 32 位平台 CIFS/SMB2 魔数被读成负数 → 漏拦

`ctypes.c_long.from_buffer(buffer).value` 有符号。64 位下 `0xFF534D42` 零扩展为正；**32 位下**为负：

```
CIFS magic as signed 32-bit: -11317950        in NETWORK_FILESYSTEM_TYPES? False
CIFS magic as unsigned      : 4283649346      in NETWORK_FILESYSTEM_TYPES? True
```

`python:3.13-slim` 有 `linux/arm/v7` 变体，NFS `0x6969` 不受影响但 CIFS `0xFF534D42`、SMB2 `0xFE534D42` 会漏。
**修复**：`ctypes.c_ulong.from_buffer(buffer).value`（32 位 4 字节、64 位 8 字节，均为无符号），一行。

### MINOR-03 · 非 Linux 平台静默放行

macOS/FreeBSD 的 `struct statfs` 首字段是 `f_bsize`/`f_version`，`libc.statfs` 符号存在 → 读到垃圾值 → 归 `unknown` → **放行且无任何提示**。Console 只以 Linux 容器交付，属开发机场景。
**修复**：入口加 `if not sys.platform.startswith("linux"): raise StorageFilesystemError("仅支持 Linux，无法校验")`（fail-closed），或明确记日志声明"平台不支持判定"。

### MINOR-04 · `FA_DB_FS_GUARD_ENABLED` 空值/非法值 → import 期崩溃且与 CLI 语义不一致

```
raw='0'/'false'/'no'/'off' -> settings False / fsguard False
raw='1'/'true'/'TRUE'      -> settings True  / fsguard True
raw='garbage'              -> settings RAISED ValidationError / fsguard True
raw=''  (空)               -> settings RAISED ValidationError / fsguard True
```

pydantic 在 `Settings()`（模块导入期）就抛 `ValidationError`，进程起不来（fail-closed，可接受），但报错是 pydantic 内部文案；而 `fsguard.guard_enabled()` 对同值的主张是"按开启处理"。compose 里写 `FA_DB_FS_GUARD_ENABLED=`（占位未填）就会炸在 import。
**修复**：加 `@field_validator("db_fs_guard_enabled", mode="before")` 复用 `fsguard` 的大小写/别名解析，非法值 WARNING + 按 True。

### MINOR-05 · 迁移前守卫依赖 compose `command`

镜像默认 `CMD ["uvicorn", "console.main:app", …]`，`deploy/docker-compose.yml` 用 `command: ["sh","deploy/entrypoint-console.sh"]` 才接上"迁移前检测"；`scripts/migrate_and_bootstrap.py` 自身**没有任何守卫**。
所以：`docker run <image>`（不覆盖 command）、k8s manifest、或人工 `python scripts/migrate_and_bootstrap.py --database-url <nfs>` 这三种路径都没有"迁移前"保护（lifespan 仍会拦启动，但**迁移可能已经写过网络盘**）。
**修复**：在 `migrate_and_bootstrap.py` 的 `main()` 开头调用 `assert_database_storage_local(args.database_url)`（它本身也可用 `FA_DB_FS_GUARD_ENABLED` 逃生），或把镜像 `ENTRYPOINT` 设为 entrypoint 脚本。

### INFO

- **I-01** CLI 对空 URL / 非 sqlite URL 返回 `SKIP` + exit 0（与 fail-closed 语义不一致）。空 `--database-url` 应视为错误（这正是 MAJOR-01 能"静默通过"的原因之一）。
- **I-02** Lustre `0x0BD00BD0`、GPFS `0x47504653`、ZFS `0x2FC12FC1` 三个魔数无法用本机头文件核对；另网络盘清单未列 NCP `0x564C`（`magic.h` 有定义，Legacy NetWare，风险极低）。建议在 `NETWORK_FILESYSTEM_TYPES` 上方注明权威来源（内核 `fs/*/…` 或 `linux/magic.h`）。
- **I-03** OCFS2 `0x7461636F` 被归入"本地"并放行；它是**集群文件系统**（多节点共享块设备），多写入者语义风险与网络盘类似。建议移入网络/拒绝清单或在注释里说明理由。
- **I-04** overlayfs 的 lowerdir 在 NFS、upperdir 在本地时按本地放行 —— 正确（写落 upper）。另：本沙箱实测"bind 一个 NFS 子目录"会静默变成 daemon 宿主磁盘上的空目录（容器内 `/proc/mounts` 显示 `/dev/mapper/centos-root xfs`，且无写权限）。建议 08 §2.5.3 加一步"用 `docker inspect` 的 Mounts + 容器内 `df -h /data` 确认挂载真的生效"，否则守卫会如实报 XFS 而运维以为在 NFS。

---

## 3. 复跑证据（本轮亲自执行）

| 项 | 命令 | 结果 | 留存 |
|---|---|---|---|
| 全量 pytest | `.venv/bin/python -m pytest -q` | **425 collected，进度全 `.`（无 s/F/E），EXIT=0**，1 warning（Starlette 弃用） | `docs/evidence/nfs_hardening_20261121/pytest_full_rv.log` |
| 新用例收集 | `pytest -o addopts="" --collect-only -q tests/test_fs_guard.py tests/test_write_gate_config.py` | **66 tests collected** | 报告正文 |
| E2E | `.venv/bin/python -m tests.e2e.run_story` | **44 `[PASS]` / 0 FAIL / `RESULT: PASS` / EXIT=0**（25s） | `docs/evidence/nfs_hardening_20261121/e2e_story_rv.log`；`tests/e2e/artifacts/e2e_story_evidence.{json,md}` 已按本轮复跑刷新 |
| 镜像重建 | `docker build -f deploy/Dockerfile.console -t fa-review-check:r1 .` | EXIT=0 | 镜像与 HEAD 一致（`sha256sum` 对比容器内 `console/db/fsguard.py`、`deploy/entrypoint-console.sh` 与仓库文件**完全相同**） |
| 本地盘容器 | 命名卷 `/data` + `sh deploy/entrypoint-console.sh` | fsguard OK(XFS) → 0001→0005 → startup complete → `/health` 200 → **healthy**；`/ready` `user_version=5 table_count=28` | 见 §1.3 |
| NFS 拒绝（CLI） | `python -m console.db.fsguard --database-url …/console.db`（真实 nfs4） | ERROR + **exit 1** | 见 §1.1 |
| NFS 拒绝（lifespan） | `uvicorn console.main:app`（真实 nfs4） | `StorageFilesystemError` → `Application startup failed` → **exit 3** | 见 §1.1 |
| tmpfs 放行 | `--database-url sqlite:////dev/shm/console.db` | `OK … tmpfs (0x01021994)` exit 0 | 见 §1.1 |
| 文档副本 | `diff -r /opt/data/projects/flash-agent/docs/deployment docs/deployment` | 空（12 文件全一致） | — |

**容器纪律**：本轮新建的 `fa-rv-local` / `fa-rv-nfs` / `fa-rv-probe`、卷 `fa-rv-local-data`、镜像外的临时目录均已清理
（`docker ps -a | grep fa-rv` 为空，`git status` 只剩本轮证据文件）。另：上一轮崩溃 attempt 遗留的 `fa-fsg-r1` / `fa-fsg-nfs` / 卷 `fa-fsg-r1-data` 已一并清除。

---

## 4. 结论

```
approved = false
blocking_issues = 0
major_issues    = 2      （MAJOR-01 自查命令空操作 / MAJOR-02 URI 形式绕过）
minor_issues    = 5
info_issues     = 4
security_issues = 0（无凭据、注入、越权类问题；本轮为部署安全加固审查）
```

**判定说明**：三项加固的**技术实现与回归结论都成立**——fail-closed 生效、写闸默认值与历史逐位等价、425 用例 + 44 E2E 亲自复跑全绿、真实容器本地盘健康启动、文档项目级与仓库副本逐字节一致。之所以仍给 `false`：

1. MAJOR-01 让**本次交付的安全规程本身失效**（升级前自查是空操作且退出码 0），属于"加固链条断在文档环节"，而这正是本任务要交付的内容之一；
2. MAJOR-02 是守卫的可绕过路径（`file:` URI 形式），虽未被随包配置触发，但守卫的价值就在于"配错也拦得住"。

两者修复量都很小（MAJOR-01 改两行命令 + 一句验收口径；MAJOR-02 换 `make_url` 解析 + 无法解析即拒绝），建议 5 个 MINOR 中 MINOR-01（`inf`）、MINOR-02（`c_ulong`，一行）、MINOR-05（迁移脚本加守卫）在同一轮一起做；修完直接复审（预计 1 小时内）。

**可以进入下一版本的前提**：MAJOR-01 / MAJOR-02 修复；其余 MINOR/INFO 可排期。
