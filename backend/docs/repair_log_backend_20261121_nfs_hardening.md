# 工程日志 · 2026-11-21 · NFS 误部署防护 + 写闸预算可配 + 升级规程

**任务**：`t_b41cb380`（后端）
**范围**：三项加固，产出进入**下一版本**；不改动已交付行为（本地盘部署行为不变）
**纪律**：未 push；探针容器已清理（`docker ps -a | grep fa-fsg` 为空）；证据可原样复跑

---

## 0. 事故输入（人类测试服务器，6edca1ce）

- Console `/data` 在 NFS；真实并发写（心跳 + 配置下发 + L1~L4 派发）下 NFS 写延迟 **~2.8s**（本地盘 ~0.3s）；
- 写事务在进程内写闸排队，累计等待击穿 **6s 写闸预算** → `write gate timeout`
  （holder 栈：`db/base.py:331 <- db/base.py:431 <- control/plane.py:408` 与 `.../hub.py:285`）；
- control plane tick 失败 → Console unhealthy、L1~L4 全超时；
- 旧版 0.1.0 在同一 NFS 跑 17h 零错误（无写闸、写路径轻）——**旧版能跑 ≠ 新版能跑**；
- 人类决定：Console 热 DB 挪本地盘，其余留 NFS。

---

## 1. 启动存储检测（fail-closed）

**改法**

- 新增 `console/db/fsguard.py`：
  - `statfs(2)` 的 `f_type` 判定（Python 3.13/3.14 **没有** `os.statfs`，实测确认；用 `ctypes` 调 libc `statfs`，
    256 字节缓冲区只读首字段 `f_type`，不绑定具体架构布局；若将来标准库提供 `os.statfs` 优先用它）；
  - 拒绝清单：NFS `0x6969`、SMB/CIFS `0xFF534D42`/`0xFE534D42`/`0x517B`、FUSE `0x65735546`、
    Ceph `0x00C36400`、Lustre `0x0BD00BD0`、AFS `0x5346414F`、9P `0x01021997`、CODA、GPFS；
  - 未知魔数按本地放行（本地文件系统无法穷举）；`statfs` 调用失败 → 无法验证 → **也拒绝**（fail-closed）；
  - 错误信息直接给出：检测到的文件系统、`f_type`、硬约束、事故机理、文档位置、处理办法、逃生阀。
- 接入两处：
  - `deploy/entrypoint-console.sh`：在 **alembic 迁移之前** 跑 `python -m console.db.fsguard`（连迁移都不写网络盘）；
  - `console/main.py` 的 lifespan 启动事件再校验一次（放启动事件而不是导入期：导入 `console.main` 不触发 IO）。
- 开关：`FA_DB_FS_GUARD_ENABLED`（默认 `true`，进 `console/config.py`）；置 0 打印 WARNING 后跳过（排障逃生阀）。
- 用例：`tests/test_fs_guard.py`（54 条）——mock statfs 覆盖 NFS/CIFS/SMB2/FUSE/Ceph/Lustre/9P、本地 ext4/xfs/btrfs/tmpfs/overlayfs/zfs/未知、
  statfs 失败 fail-closed、库文件不存在时用最近祖先、内存库跳过、CLI 退出码、真实 statfs 探针、真实 lifespan 拒绝/放行。

**真实进程验证（本工作区 `/opt/data/{projects,profiles}` 实测就是 nfs4，天然复现误部署）**

```
$ python -m console.db.fsguard --database-url sqlite:////opt/data/projects/.../console.db
[fsguard] ERROR Console 热库位于网络文件系统 NFS（path=... f_type=0x00006969），拒绝启动。…   exit=1

$ uvicorn console.main:app（NFS 热库）
…StorageFilesystemError: Console 热库位于网络文件系统 NFS…   ERROR: Application startup failed. Exiting.  exit=3

$ uvicorn console.main:app（本地 tmpfs 热库）
INFO: Application startup complete.   /health => 200

$ 真实容器（新 entrypoint + 新代码，/data 为容器本地 overlay）
[entrypoint] 检查热库存储类型（本地盘硬约束）...
[fsguard] OK 热库路径=/data 文件系统=overlayfs (f_type=0x794c7630)
…alembic 0001→0005 迁移完成…
INFO:     Application startup complete.   GET /health 200（Docker HEALTHCHECK: healthy）
```

> 容器内 NFS `/data` 的 bind mount 在本沙箱不可行：docker daemon 看不到 NFS 子目录（挂载结果为空目录），
> 因此容器级只用「本地盘正常启动」取证；NFS 拒绝启动的取证是真实 uvicorn 进程 + 真实挂载。

**测试夹具的一项必要调整**：`tests/conftest.py` 的 Settings 显式 `db_fs_guard_enabled=False`。
原因：本工作区 `/opt/data/projects`、`/opt/data/profiles` 都是 nfs4，单测临时库也落在 NFS，
开启守卫会让每个用例的 Console 启动失败。守卫行为本身由 `tests/test_fs_guard.py` 的 mock statfs 与真实探针覆盖。
（副产品：这台开发机本身就不适合跑 Console 热库。）

---

## 2. 写闸预算可配

**改法**（`console/db/base.py`）

- 原 `wait = LOCK_RETRY_TOTAL_SECONDS + 1.0` = 硬编码 6s。改为 `FA_WRITE_GATE_TIMEOUT_MS`（**默认 6000**，等价原值 → 本地盘行为不变）。
- 每次调用读环境变量（不缓存，便于现场调整后重启生效）；非法值回落 6000 并告警一次；范围 100~600000ms，越界裁剪并告警一次。
- `timeout=` 显式传入的尽力而为路径（`try_begin_immediate`，会话活跃时间写）**不受**该变量影响。
- 闸超时错误信息带上实际预算：`write gate timeout after 6.00s; FA_WRITE_GATE_TIMEOUT_MS; holder: ...`。
- 登记：`.env.example`、`deploy/.env.example`、文档 02 章 §2.7；均注明「仅用于慢速本地盘调优，**不构成对 NFS 的支持**」。
- 用例：`tests/test_write_gate_config.py`（12 条）——默认值=历史值、覆盖、逐次读取、空值、非法值、上下限裁剪、告警只打一次、
  闸被占满时等待贴合 250ms 预算（实测）、未配置时仍按 6s 预算（实测 ~6s）、尽力路径不排队到 60s。

---

## 3. 部署文档加固

**`docs/deployment/02_console.md`**

- §1.2 entrypoint 步骤从「三件事」改为四件事（存储检测在最前），补 `[fsguard] OK …` 实测日志行；
- §2.2 增 `FA_DB_FS_GUARD_ENABLED`；§2.7 增 `FA_WRITE_GATE_TIMEOUT_MS`；
- 新增 **§4.1 硬约束的由来**：事故链路（2.8s vs 0.3s、6s 预算、holder 栈、control plane tick、L1~L4 全超时）、
  「旧版能跑 ≠ 新版能跑」、fail-closed 的四个环节与判定清单、错误信息样例、自查命令、
  「备份产物可以放 NFS，热库（含 -wal/-shm）不行」。

**`docs/deployment/08_operations.md` §2.5 重写为 Console 升级标准规程**（四小节）

- 2.5.1 升级前检查：在线备份 → `fsguard` 自查（非本地盘先挪）→ 记录镜像 tag/digest 与 `/ready` 基线 → 确认无在跑 Operation；
- 2.5.2 标准步骤：**先 `docker stop -t 90`（确认 Exited 而非 Restarting）→ 再启动新容器**；
  禁止表：运行中 `compose up -d`（recreate=SIGKILL）/ `docker restart` 换镜像 / `--force-recreate` /
  升级同时改 `FA_DATABASE_URL` / 不备份就赌 schema；
- 2.5.3 DB 迁移/拷贝：停服后整目录拷 `.db`+`-wal`+`-shm`，或先 `PRAGMA wal_checkpoint(TRUNCATE)` 再只拷 `.db`；
  **禁止热拷 NFS 上的活 WAL**；热库永远本地盘，备份可以 NFS；迁移后 `integrity_check`/`user_version`/`table_count` 校验；
- 2.5.4 回滚：同一套「先停再起」；代码回滚不回滚 schema，核对基线或备份恢复。

项目级 `/opt/data/projects/flash-agent/docs/deployment/` 与仓库 `docs/deployment/` 逐字节一致（`cp` 同步）。

---

## 4. 回归

| 项 | 结果 | 证据 |
|---|---|---|
| 全量 pytest | **425 passed**（基线 359 + 本任务 66），1 warning，252s | `docs/evidence/nfs_hardening_20261121/pytest_full.log` |
| E2E `run_story` | **RESULT: PASS**，44 PASS / 0 FAIL（与基线一致） | `docs/evidence/nfs_hardening_20261121/e2e_story.log` |
| 真实 NFS 拒绝启动（CLI） | exit=1 + 明确错误 | `…/cli_nfs.log` |
| 真实本地 tmpfs 放行（CLI） | exit=0 `[fsguard] OK … tmpfs` | `…/cli_tmpfs.log` |
| 真实容器本地盘启动 | fsguard OK → 0001→0005 → startup complete → `/health` 200、HEALTHCHECK healthy | `…/container_local4.log` |

**发现并规避的测试环境坑**：`console/migrations/env.py` 的 alembic `fileConfig` 默认 `disable_existing_loggers=True`，
同进程内会把先创建的 logger 全部置 `disabled`。组合运行用例时这会让「告警日志」断言拿不到记录
（单独跑该文件则通过）。本任务用例在 fixture 里显式恢复目标 logger；未改迁移脚本（不属本任务范围）。

---

## 5. 提交（本地，未 push）

| commit | 内容 |
|---|---|
| `6908053` | feat(storage-guard): 热库落在 NFS/SMB/FUSE 时拒绝启动（fail-closed） |
| `17d4089` | feat(write-gate): 写闸预算改为 `FA_WRITE_GATE_TIMEOUT_MS` 可配（默认 6000ms） |
| `50395e3` | docs(deployment): NFS 事故机理 + Console 升级标准规程（先停后起，禁热拷活 WAL） |
| 本次提交 | docs(repair-log): 工程日志 + 证据（含 E2E 证据产物刷新） |

**行为兼容声明**：本地盘部署路径行为不变（默认写闸预算仍是 6s；守卫仅在「热库在网络文件系统」时新增拒绝）。
人类当前复测仍用 6edca1ce 镜像，本任务产出进入下一版本。
