# 工程日志 · NFS 加固复审 R1 问题修复（后端，2026-11-21）

- **任务**：`t_f19b99ee`（复审 `t_3d5dd41c` 结论 `approved=false`：0 BLOCKER / 2 MAJOR / 5 MINOR / 4 INFO）
- **范围**：`/opt/data/projects/flash-agent/backend/flash-agent-backend` @ `e0d0392`（复审报告 commit）之上
- **基线**：`pytest` 425 passed / E2E 44 PASS（复审复跑值）
- **本轮结果**：`pytest` **474 passed, 1 skipped, 0 failed**（475 collected，新增 50 例）；E2E **44 PASS / 0 FAIL / RESULT: PASS**
- **容器纪律**：本轮只用临时容器与临时卷，且用后即删 ——
  `fa-r2-check`（镜像 `fa-review-check:r1` + 本轮 `console/db/fsguard.py`，做 `docker exec` 取证）、
  `fa-r2-stage`/`fa-r2-e2e`（同一镜像副本 + 本轮 4 个 python 文件，跑完整 entrypoint 启动链路）
  与卷 `fa-r2-e2e-data`；结束自检 `docker ps -a | grep fa-r2`、`docker volume ls | grep fa-r2` 均为 0。
  未新建镜像、未改宿主机环境。项目级 `docs/deployment` 已同步（`diff -r` 空）。
- **范围纪律**：只改报告所列 2 MAJOR + 5 MINOR + 4 INFO 触及的文件；未改业务 API/数据结构；未 push。

---

## 1. MAJOR-02 · `file:` URI 形式绕过守卫（代码）

### 复现（旧实现 `4129c96`，本轮亲自跑，见 `evidence/nfs_hardening_r2/major02_old_bypass_repro.log`）

```
$ cd /opt/data            # ext4（本地盘）
$ python <old>/fsguard.py --database-url \
    "sqlite:///file:/opt/data/projects/flash-agent/backend/flash-agent-backend/var/nfs_target.db?uri=true"
[fsguard] OK 热库路径=. 文件系统=ext2/ext3/ext4 (f_type=0x0000ef53)
EXIT=0
```

真实库指向 **nfs4** 的 `…/var/nfs_target.db`，旧实现却探测 CWD（`.`，ext4）→ 放行。
附带证据：同一台机器上普通绝对路径写法会被正确拒绝（`major02_plain_abs_nfs.log`，`NFS 0x6969`，exit 1），
说明缺陷只在 URL 解析，不在 `statfs`。

### 根因

`fsguard.database_path()` 只做字符串前缀判断：

```python
prefix = "sqlite:///"
if not database_url.startswith(prefix):
    return None                      # ← 非 sqlite:/// 一律当"内存/非 sqlite"，SKIP 放行
raw = database_url[len(prefix):]
...
return Path(raw)                     # ← file:/x.db?uri=true 被当成相对文件名
```

`sqlite:///file:/path?uri=true` 恰好以 `sqlite:///` 开头，取出的 `file:/path?uri=true`
是个不存在的相对路径 → `probe_path()` 逐级上溯到 CWD → 探测本地 overlay → 放行。
pysqlite + `uri=true` 实际打开的是 `file:` URI 指向的真实文件（复审已实测建表成功）。

### 改法（`console/db/fsguard.py`）

1. 用 `sqlalchemy.engine.make_url()` 解析（与引擎同一套规则），不再按前缀猜：
   - `url.drivername` 必须以 `sqlite` 开头（含 `sqlite+pysqlite`）；
   - `url.database` 为真实路径片段；`file:` 前缀交给 `_path_from_file_uri()`；
   - 相对路径按 `Path.cwd()` 解析（pysqlite 的真实语义）。
2. `_path_from_file_uri()`：`urlsplit` 拆 scheme/authority/path/query，`unquote` 还原百分号编码；
   authority 只允许空或 `localhost`；`mode=memory` / `:memory:` → 内存库返回 `None`。
3. 内存库是**显式豁免**（`MEMORY_SKIP_REASON = "in-memory-sqlite"`）：
   `sqlite://`、`sqlite:///:memory:`、`file::memory:?cache=shared&uri=true`、`mode=memory`。
4. **其余一律 fail-closed**：空 URL、语法非法（`ArgumentError`）、非 SQLite 方言、
   file: URI authority 非法 / 取不出路径 → `StorageFilesystemError`。
   错误信息给出了 MAJOR-01 的现场提示（"宿主机展开了容器内变量"）。
5. 连带修 `console/db/base.py::_ensure_wal`：同一处 `split("sqlite:///")` 猜测会让
   `file:` URI 在 CWD 里凭空建一个空库（WAL 设在假库上），改为复用 `fsguard.database_path()`。

### 前后对照

| URL | 旧：探测 | 旧结果 | 新：探测 | 新结果 |
|---|---|---|---|---|
| `sqlite:///file:/…/nfs/x.db?uri=true` | CWD（ext4） | ❌ OK exit 0 | `/…/nfs`（NFS） | ✅ ERROR exit 1 |
| `sqlite:////…/nfs/x.db` | `/…/nfs` | ERROR exit 1 | 同左 | ERROR exit 1 |
| `sqlite:///file://remote/x.db?uri=true` | CWD | OK exit 0 | 拒绝（authority 非法） | ERROR exit 1 |
| `postgresql://localhost/x` | — | SKIP exit 0 | 拒绝（非 SQLite） | ERROR exit 1 |
| `""` | — | SKIP exit 0 | 拒绝（空 URL） | ERROR exit 1 |
| `sqlite:///./var/x.db` | 相对 `.` | 探测 `.` | `$CWD/var` | 按真实目录判定 |
| `sqlite:///:memory:` | — | SKIP | SKIP（显式豁免，打印原因） | exit 0 |

用例（`tests/test_fs_guard.py`，54 → 95 条）：绝对/相对/`file:` URI/空 authority/localhost/
百分号编码/显式驱动/内存库豁免/fail-closed 参数化各一组，另有**绕过复现用例**
`test_file_uri_bypass_probes_real_db_dir_not_cwd`（CWD 返回 overlay、真实目录返回 NFS，
断言只探测真实目录且拒绝）与 `test_all_url_forms_probe_target_dir`（三种写法都探测真实目录）。

---

## 2. MAJOR-01 · 文档自查命令空操作（文档）

### 复现（旧实现，本轮亲自跑，见 `major01_old_empty_skip_repro.log`）

```
$ docker exec <c> python -m console.db.fsguard --database-url "$FA_DATABASE_URL"
# 宿主机展开为空串 →
[fsguard] SKIP  (in-memory-or-non-sqlite)
EXIT=0
```

### 改法（`docs/deployment/02_console.md`、`08_operations.md`）

1. 两处命令改为**容器内展开**：`docker exec <c> sh -c '… --database-url "$FA_DATABASE_URL"'`，
   并给出"路径写死"等价写法与 ❌ 反例（宿主机展开）。
2. 新增判读表：`OK` 通过 / `SKIP` **未通过**（内存库，生产不允许）/ `ERROR` **未通过**（exit 1）。
3. 新增"如何确认自查真的执行了"三条硬指标：`校验 URL=` 且不是 `<空>`、出现 OK/SKIP/ERROR、
   `热库路径=` 与 compose 的 `/data` 一致且 `文件系统=` 是本地盘。
4. 02 章新增 §4.2（自查写法与判读）、§4.3（各 URL 写法 → 探测目录、内存库豁免、fail-closed 清单）；
   §5.2 手工迁移同样改容器内展开并写明"脚本自带守卫、拒绝时 exit 2"。
5. 08 章 §2.5.1 新增第 5 步：`docker inspect .Mounts` + 容器内 `df -hT /data`（复审 I-04：
   daemon 可能把 NFS bind 换成自己磁盘上的空目录，守卫只会如实报 xfs）。

### 代码侧兜底（同一 MAJOR 的闭环）

即使有人照抄旧命令，现在也会**当场失败**而不是静默通过：空 `--database-url` → `ERROR` + `exit 1`
（I-01）。真实容器取证（`major01_docker_*.log`，容器 `fa-r2-check` = `fa-review-check:r1` + 本轮 fsguard）：

```
$ docker exec fa-r2-check printenv FA_DATABASE_URL
sqlite:////data/flash_agent_console.db
$ docker exec fa-r2-check df -hT /data | tail -1
overlay overlay 36G 24G 12G 67% /

# A) 旧写法（宿主机展开）
[fsguard] 校验 URL=<空>
[fsguard] ERROR FA_DATABASE_URL 为空，无法判定 Console 热库位置，拒绝启动（fail-closed）…
EXIT=1
# B) 修正写法（容器内展开）
[fsguard] 校验 URL=sqlite:////data/flash_agent_console.db
[fsguard] OK 热库路径=/data 文件系统=overlayfs (f_type=0x794c7630)
EXIT=0
```

---

## 3. MINOR / INFO 逐条

| 编号 | 问题 | 处置 | 证据/用例 |
|---|---|---|---|
| MINOR-01 | `FA_WRITE_GATE_TIMEOUT_MS=inf/1e999` → `OverflowError`，每个写请求 500 | **修**：先 `float()` 再 `math.isfinite` 显式拒绝非有限值（WARNING 一次 → 6000）；`budget` 移入 `timeout is None` 分支，尽力路径不再读该变量 | `test_non_finite_value_falls_back_to_default`（7 个参数）、`test_non_finite_does_not_break_best_effort_path`、`test_non_finite_does_not_break_gated_write_path` |
| MINOR-02 | 32 位平台 CIFS/SMB2 魔数按有符号读 → 负数 → 漏拦 | **修**：`ctypes.c_ulong.from_buffer`（32/64 位均无符号、与 `__fsword_t` 同宽） | `test_f_type_read_is_unsigned`（64 位环境 skip 并说明原因） |
| MINOR-03 | 非 Linux 平台 `struct statfs` 首字段不是 `f_type` → 静默放行 | **修**：`platform_supported()` 非 Linux 直接 `OSError` → 上层包成 `StorageFilesystemError`（fail-closed） | `test_non_linux_platform_is_fail_closed` |
| MINOR-04 | `FA_DB_FS_GUARD_ENABLED=` / 非法值 → pydantic 在 import 期抛 ValidationError | **修**：`Settings` 加 `field_validator(mode="before")`，复用 `fsguard.parse_guard_switch`：非法/空 → WARNING + 按开启；`0/false/no/off` 仍关闭 | `test_settings_accepts_empty_or_invalid_guard_switch`（4 参数）、`test_parse_guard_switch`（6 参数） |
| MINOR-05 | 迁移前守卫依赖 compose `command`；`migrate_and_bootstrap.py` 自身无守卫 | **修**：`main()` 里解析参数后先 `assert_database_storage_local`，拒绝时 `[fsguard] ERROR` + **exit 2**，迁移不会先写盘；`FA_DB_FS_GUARD_ENABLED=0` 仍是逃生阀 | `test_migrate_script_refuses_network_db_before_alembic` |
| I-01 | CLI 对空 URL/非 sqlite 返回 SKIP + exit 0 | **修**：空/非法/非 SQLite → ERROR + exit 1；内存库仍 SKIP exit 0 但打印"内存库豁免"原因（显式策略） | `test_cli_empty_url_is_error_not_skip`、`test_cli_skip_for_memory_db`、`test_unparseable_urls_fail_closed` |
| I-02 | Lustre/GPFS/ZFS 魔数无法本地核对；缺 NCP | **修**：在 `NETWORK_FILESYSTEM_TYPES` 上方注明权威来源（`linux/magic.h` + `fs/<type>`），标注三个未导出魔数的来源；补 NCP `0x564C` | `test_every_known_network_type_is_flagged` |
| I-03 | OCFS2 是集群文件系统却被归入本地放行 | **修**：移入拒绝清单 `CLUSTER_FILESYSTEM_TYPES` 并合并进 `NETWORK_FILESYSTEM_TYPES`，注释说明多写入者语义 | 同上 |
| I-04 | overlayfs lowerdir 在 NFS 时按本地放行（正确）；但 bind NFS 子目录会静默落 daemon 宿主盘 | **修（文档）**：08 §2.5.1 新增第 5 步容器内 `df -hT /data` + `docker inspect .Mounts`；overlayfs 注释写明"只按写落 upper 成立" | `docs/deployment/08_operations.md` §2.5.1 |

> 本轮实测印证 I-04：把 NFS 工作区 `-v $PWD:/app` bind 进容器后 `/app` 里看不到代码
> （daemon 看不到该 NFS 子挂载），最终改用 `docker cp` 复制改动文件取证——所以运维也不能
> 只看 compose 的 volumes 写法。

---

## 4. 回归

| 项 | 命令 | 结果 | 留存 |
|---|---|---|---|
| 定向用例 | `pytest -o addopts="" -q tests/test_fs_guard.py tests/test_write_gate_config.py` | **115 passed, 1 skipped** | `evidence/nfs_hardening_r2/pytest_guard_targeted_r2.log` |
| 全量 pytest | `pytest -o addopts="" -q` | **474 passed, 1 skipped, 0 failed**（475 collected，EXIT=0） | `evidence/nfs_hardening_r2/pytest_full_r2.log` |
| E2E | `python -m tests.e2e.run_story` | **44 `[PASS]` / 0 FAIL / `RESULT: PASS`**（EXIT=0） | `evidence/nfs_hardening_r2/e2e_story_r2.log`；`tests/e2e/artifacts/e2e_story_evidence.{json,md}` 已刷新 |
| 真实进程（NFS 拒绝） | `python -m console.db.fsguard --database-url sqlite:////…/flash-agent-backend/console.db` | `NFS 0x6969` → **exit 1** | `major02_plain_abs_nfs.log` |
| 真实进程（file: URI 拒绝） | 同上，`sqlite:///file:/…/var/nfs_target.db?uri=true` | `NFS 0x6969`（path=…/var）→ **exit 1** | `major02_file_uri_nfs.log` |
| 真实进程（本地盘放行） | `/dev/shm/con_r2.db` | `tmpfs 0x01021994` → exit 0 | `local_tmpfs_ok.log` |
| 旧实现复现 | `4129c96` 的 fsguard 分别跑 file: URI / 空 URL | OK(. ext4)/exit 0、SKIP/exit 0 | `major02_old_bypass_repro.log`、`major01_old_empty_skip_repro.log` |
| 真实容器（MAJOR-01） | 容器内展开 vs 宿主机展开 | ERROR exit 1 vs OK exit 0 | `major01_docker_*.log` |
| 真实容器启动链路 | 本轮代码替换进镜像副本（fsguard/base/config/migrate），`sh deploy/entrypoint-console.sh` + 命名卷 `/data` | `[fsguard] OK … XFS` → `迁移完成：roles_created=6` → `Application startup complete` → `/health` 200、`/ready` 200（`journal_mode=wal`、`user_version=5`、`table_count=28`）；容器与卷用后即删 | `container_startup_new_code.log` |

新增用例 50 条（`test_fs_guard.py` 54→95、`test_write_gate_config.py` 12→21），
其中 `test_f_type_read_is_unsigned` 在 64 位机器上 skip（无符号/有符号读数一致，无法复现）。

---

## 5. commit（本地，未 push）

| commit | 内容 |
|---|---|
| `4ed732c` | fix(storage-guard)：URL 按 SQLAlchemy 语义解析（MAJOR-02）+ MINOR-02/03/04/05 + I-01/02/03 + CLI 判读输出 |
| `7c38a5b` | fix(write-gate)：非有限值回落（MINOR-01）+ `_ensure_wal` 复用 URL 解析 |
| `19b3cc3` | docs(deployment)：自查容器内展开 + 判读口径（MAJOR-01）+ URL 写法（MAJOR-02）+ 挂载核验（I-04）；项目级 `docs/deployment` 已同步（`diff -r` 空） |
| `<本文件 commit>` | docs(evidence+repair-log)：工程日志 + 13 个证据文件 + E2E artifacts 刷新 |

## 6. 遗留 / 说明

- 容器级 NFS 拒绝仍无法在本沙箱取证（与复审 §1.3.7 一致：daemon 看不到工作区的 nfs4 子挂载），
  NFS 拒绝以真实进程（CLI exit 1 / 文件系统魔数 0x6969）为准；容器侧只取"容器内展开生效"。
- 内存库豁免是策略而非缺陷：`sqlite://`/`:memory:` 在生产是错配，但仓库内大量测试与本地开发
  依赖它；因此保留 SKIP，但强制打印原因并要求"生产环境必须是文件库"（文档 §4.3）。
- 本轮未改任何 API/表结构/部署拓扑；复审范围内的 2 MAJOR + 5 MINOR + 4 INFO 全部有结论。
