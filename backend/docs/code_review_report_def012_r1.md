# 代码审查报告 · DEF-012 启动脚本模块路径修复（R1 快审）

- 审查卡：`t_13946b25`（backend_reviewer，新会话接力；前序卡同会话崩溃，未产出结论）
- 审查对象：后端仓库 `flash-agent-backend` commit
  - `bc0c21c` fix(scripts): 启动脚本自带 sys.path 引导
  - `576eec2` docs(DEF-012): 运维 checklist + PYTHONPATH 废弃 + 排障 + 契约同步回归
  - `cb822d3` docs(DEF-012): 收尾复验证据（HEAD 重建镜像直跑等）
- 审查 HEAD：`cb822d3b760086276e85522c1c7b119ba4083544`（工作树干净，仅 `var/` 未跟踪）
- 审查方式：**全部独立复跑**，不采信修复方自报日志；只审查不修改产品代码
- 结论：**approved = true**（0 BLOCKER / 0 MAJOR / 5 MINOR / 3 INFO / security_issues = 0）

---

## 1. 结论摘要

DEF-012 的修复真实有效且可被独立证伪：在 **父提交 80ec0fb**（无 sys.path 引导）上以
entrypoint 同款方式（子进程、`PYTHONPATH` 清空、cwd=仓库根）执行，
`tests/test_script_entrypoints.py` **2 failed / 3 passed**，失败原因正是
`ModuleNotFoundError: No module named 'console'`；在 HEAD `cb822d3` 上同样命令
**5 passed**。从当前 HEAD 本地重建镜像（镜像 ID `c8ee66059a4e`）后，
用人类反馈中的**原始 docker 命令**（容器内 `PYTHONPATH` 为空）执行迁移
**container exit 0**，`0001→0006` 全迁移完成，`/tmp/t.db` 内 30 张表（28 张 `fa_*`）、
`alembic_version=0006_channel_runtime_scope`、`fa_roles=6`、`fa_users=1`，
且镜像内 `/data` 保持为空 —— 顺带修复的 `--database-url` 覆盖 `FA_DATABASE_URL`
也得到独立验证（`-x db_url` 真正生效）。

全量回归独立复跑：**562 passed / 1 skipped / 0 failed**（与自报一致）。
scripts/ 全目录独立 AST 审计：**15 个脚本、79 处项目导入、missing_guard=0**。
契约核对：仓库副本 / 项目级副本 / HEAD `create_app()` 三者 **79 paths 完全一致、方法级
零漂移**；历史 commit 独立抽样只出现 **73 / 74 / 79**，**从未出现 77**，与文档结论一致。

未发现 BLOCKER / MAJOR。5 个 MINOR 全部属于「测试有效性 / 文档陈旧 / 实现风格脆弱性」，
不阻断交付；其中 MINOR-01 建议在本轮或下轮顺手收掉，因为它给的是**虚假的安全感**。

---

## 2. 核销表（逐项独立验证）

| # | 审查点 | 独立做法 | 结果 |
|---|---|---|---|
| 1 | sys.path 引导位置在 console import 之前 | 读 `scripts/migrate_and_bootstrap.py:18-26`（插桩）与 `:57`（首次 `console.*` 导入）；AST 判定 25/26 < 57 | **PASS** |
| 2 | scripts/ 同模式抽查 | 自写 AST 审计（`ast.walk`，按作用域+行号判定 guard 是否先于导入），非文本 grep | **PASS**：15 文件 / 79 导入 / missing=0 |
| 3 | 子进程级 before 复现 | 新建 `80ec0fb` worktree，拷入新测试，`env -u PYTHONPATH` + cwd=worktree 跑 5 用例 | **PASS（可证伪）**：`FF...` = 2 failed / 3 passed，`ModuleNotFoundError` |
| 4 | 子进程级 after | HEAD 上 `env -u PYTHONPATH .venv/bin/python -m pytest tests/test_script_entrypoints.py -v` | **PASS**：5 passed（6.27s） |
| 5 | 人类 docker 复现命令 | 从 HEAD 本地 `docker build -f deploy/Dockerfile.console`；原命令 `--database-url sqlite:////tmp/t.db` | **PASS**：`PYTHONPATH=[<unset>]`、`MIGRATE_EXIT=0`、表 30/28、rev=0006、roles=6、admins=1、`/data` 空 |
| 6 | 任意启动方式生效 | 容器内 `cd / && python /app/scripts/migrate_and_bootstrap.py ...` | **PASS**：迁移完成，30 张表 |
| 7 | 全量 pytest | `env -u PYTHONPATH .venv/bin/python -m pytest -q`（输出重定向后逐字符数进度标记） | **PASS**：563 marks = 562 `.` + 1 `s`，0 `F`/`E`，exit 0 |
| 8 | 08_operations mock-mcp checklist | 对照 `deploy/docker-compose.yml`：mock-llm/mock-mcp 各自 build 同 Dockerfile、console 仅 `depends_on mock-llm` | **PASS**：§2.5.5 表述与 compose 事实一致 |
| 9 | PYTHONPATH 废弃标注 | 读 `docs/deployment/08_operations.md:387-412`、`docs/deployment.md:140-146`、`09_troubleshooting.md:124-141` | **PASS**：三处均明确「必须删除 PYTHONPATH + 用原命令自证」 |
| 10 | 77/79 结论 | 自写脚本：读两份契约、构建 HEAD `create_app()`、双向差集 + 方法级比对；7 个历史 commit 用临时 worktree 独立计数 | **PASS**：79/79/79、差集 0、方法漂移 0、历史 73/74/79、无 77 |
| 11 | 契约测试是否真的固化 | 单跑 `tests/test_openapi_contract_sync.py`（参数化两份契约） | **PASS**：2 passed（全量比对 `exported == spec`） |
| 12 | 新发现问题分级 | 见 §3 | 5 MINOR / 3 INFO |

复跑命令与原始输出保存在审查机 scratch（`full_pytest_r1.log`、`before_fix_pytest_r1.log`、
`docker_build_r1.log`、`ast_path_audit` 输出），关键片段已摘录于本文。

---

## 3. 新发现问题（分级）

### MINOR-01（测试有效性）`--help` 用例对 DEF-012 不具区分力，属虚假保障

- 位置：`tests/test_script_entrypoints.py:158-168`（`test_direct_exec_scripts_can_import_console`）
- 实证：在**未修复**的 `80ec0fb` worktree 上，三个脚本 `--help` 全部 **exit 0**：
  ```
  migrate_and_bootstrap --help exit=0
  backup_restore_drill  --help exit=0
  export_openapi        --help exit=0
  ```
  因为三者对 `console.*` 的导入都在 `main()` / `build_app()` 内部、且位于 `parse_args()`
  之后；`--help` 在 argparse 处退出，**从未执行到导入语句**。
- 影响：该用例名为「can_import_console」，但在修复前同样通过 —— 若将来有人删掉
  `export_openapi` / `backup_restore_drill` 的 guard，这 3 个参数化用例仍会全绿，
  只有真实执行路径（migrate 的两个用例）能兜住。
- 建议（任一即可）：
  1. 让用例真正跑到导入：`export_openapi.py --output <tmp>/o.json --repo-output <tmp>/r.json`；
     `backup_restore_drill.py` 增加最小实跑/`--dry-run`（或直接以子进程 import 断言：
     `python -c "import runpy"` 不适用时可用 `python - <<'PY'` 加载脚本模块并调用其内部函数）。
  2. 或把「所有 scripts 的 guard 先于导入」改为 AST 断言（与本次审查用的判定一致），
     把动态测试只留给 migrate 的真跑路径。

### MINOR-02（安全卫生）仓库新增了明文口令字面量

- 位置：`tests/test_script_entrypoints.py:99,136`（`"Passw0rd!2026"`，两处）
- 说明：该值与人类反馈文档中的演示口令相同；虽只用于临时库、无生产影响，但把曾被用于
  live 部署验收的口令固化进 git 历史不是好习惯。相关既有同类问题：
  `scripts/backup_restore_drill.py:43` `ADMIN_PASSWORD = "DrillPassw0rd!2026"`（DEF-012 之前既有）。
- 建议：测试内改用 `secrets.token_urlsafe(12)` 或 pytest fixture 生成，drill 脚本从环境变量读取
  （带默认值兜底）。
- 定级说明：不属于可利用漏洞（临时 SQLite 库、容器内一次性运行），故 `security_issues` 计 0，
  仅作卫生项。

### MINOR-03（测试覆盖）唯一有效回归在非本地盘环境会静默 skip

- 位置：`tests/test_script_entrypoints.py:59-77,84-86,118-120`
- 实证：`_local_temp_dir()` 只探测 `/tmp`，若 `/tmp` 落在 NFS/SMB/FUSE（fsguard 会拒绝），
  两个关键用例直接 `pytest.skip`，全量回归看起来仍「绿」。
- 影响：CI/专用 runner 上若根盘是网络盘，DEF-012 的唯一有效回归会永久失效且无告警。
- 建议：CI 中把 skip 视为失败（`-W error` 不适用，可用 `pytest -q --maxfail` 或检查
  junit 的 skipped 列表断言不含本文件）；或让用例在 skip 前 `print` 并在 CI 脚本里 grep；
  或允许通过环境变量指定一个已知本地盘目录（如 `FA_DEF012_TMPDIR`）。

### MINOR-04（文档陈旧）deployment.md 迁移链/表数与实际不符（既有问题，非本次引入）

- 位置：`docs/deployment.md:136-138`（"当前迁移链：0001→…→0004…迁移到 head 后共 27 张业务表"）、
  `docs/deployment.md:315`（`table_count=27`）、`console/api/routes/health.py:18`（`EXPECTED_TABLES = 27`）
- 实测：HEAD 上迁移到 head 为 `0006_channel_runtime_scope`；docker 实跑得 30 张表，
  其中 `fa_*` **28 张**（/ready 的 `table_count` 排除 `sqlite_%` 与 `alembic_version`，即 **28**）。
  因此按 §9 第 1 项核对会看到 28 ≠ 27。
- 溯源：`git show 576eec2 -- docs/deployment.md` 仅新增 DEF-012 提示块，未触碰上述两行 →
  **既有文档漂移**，非本次修复引入；`EXPECTED_TABLES=27` 为下界判断（`len < 27` 才 503），
  当前不会误报，但文档与常量都已落后于 0005/0006。
- 建议：把迁移链补到 `0006`、表数改为 28（或改成「≥ 27」的措辞），并同步 §9 第 1 项。

### MINOR-05（实现风格 / 脆弱性）`cfg.cmd_opts = argparse.Namespace(x=[...])` 覆盖私有属性

- 位置：`scripts/migrate_and_bootstrap.py:38`
- 现状：已验证在 alembic 1.20.1 下正确 —— 全库仅 4 处读 `cmd_opts`：
  `config.py` 的 `getattr(cmd_opts, "verbose"/"quiet", False)` 与
  `runtime/environment.py:399-400` 的 `cmd_opts.x or []`，缺省属性均有兜底。
- 风险：直接赋值 `cmd_opts` 会丢弃任何既有 `-x` 参数（本脚本当前无 CLI `-x`，故无实际影响），
  且把 alembic 私有属性当作公开 API 使用；升级 alembic 大版本时属于需要回归的点。
- 建议：`Config(str(ROOT / "alembic.ini"), cmd_opts=argparse.Namespace(x=[f"db_url={database_url}"]))`
  （官方构造参数），或保留/合并既有 `x` 列表：
  `x = list(getattr(cfg.cmd_opts, "x", []) or []); x.append(...); cfg.cmd_opts = Namespace(x=x)`。

### INFO-01 entrypoint 的 fsguard 预检依赖 cwd=/app

- `deploy/entrypoint-console.sh:8` 使用 `python -m console.db.fsguard`：`-m` 依赖 cwd 在
  `sys.path` 上。镜像 `WORKDIR /app`，实测正常；但 `docker run -w /` 或有人从别处
  `sh /app/deploy/entrypoint-console.sh` 时会 `ModuleNotFoundError`（与 DEF-012 同类）。
- 建议（非阻断）：脚本开头 `cd /app`，或改为 `python /app/console/db/fsguard.py`（其 `__main__` 路径需确认）。

### INFO-02 「77 paths」来源不可现场复现，但已排除代码侧漂移

- 独立计数：`aaadfae/6b6073a=73`、`03033e9/6908053/f9a2116=74`、`199a9b8/80ec0fb=79`，
  HEAD=`79`；仓库契约=项目级契约=HEAD spec=79，双向差集 0、方法级漂移 0。
- 因此「77」只能来自**未在该 commit 重建的运行中容器**（文档的推断），代码侧无 77 的来源，
  结论方向正确；只是该容器已销毁，无法再做因果实证。建议后续把「容器 digest ↔ commit」
  写进 /ready 或启动日志，避免同类问题再次只能靠推断。

### INFO-03 证据采集方式：`-q` 双写导致摘要行缺失

- `pyproject.toml` 已配 `addopts = "-q"`，再追加 `-q` 后 verbosity=-2，pytest **不打印**
  `N passed` 摘要行（本次我的日志同样如此，故用进度标记逐字符计数：563 = 562 `.` + 1 `s`）。
- 建议证据命令统一为 `pytest -o addopts="" --junitxml=...` 或直接 `pytest`（不叠加 `-q`），
  让「passed 摘要 + junit tests 数」天然可核对。

---

## 4. 正向观察

1. **修复方向正确且最小**：只在 `console.*` 首次导入前插入 ROOT，不改变任何业务逻辑；
   `if str(ROOT) not in sys.path` 避免重复插入，`insert(0)` 保证优先级高于镜像 ENV/外部 PYTHONPATH。
2. **根因解释经得起推敲**：父提交上 `--help` 全绿、真跑全崩，恰好证明缺陷在「导入时机」而非
   「导入语句缺失」；旧版因 alembic `env.py` 先灌 `sys.modules` 而长期潜伏，与代码事实一致
   （`console/migrations/env.py:14-15` 确实先导入 console）。
3. **测试层级选对**：明确写清「pytest in-process 测不出」，用子进程 + 清空 PYTHONPATH +
   cwd=仓库根复刻 entrypoint，这是本缺陷唯一能证伪的层级。
4. **顺带修掉第二个真实缺陷**：`-x db_url` 覆盖 `FA_DATABASE_URL`，否则人类复现命令本身
   会「迁移写 A 库、bootstrap 写 B 库」。我用镜像实跑验证：`/tmp/t.db` 30 表、`/data` 为空，
   证明优先级修复生效，且没有把数据写进 env 指向的库。
5. **脚本审计覆盖到位**：15 个脚本（含 probes/ 与 evidence/）全部有 guard；我用独立 AST
   复核（按作用域与行号，而非文本 grep），结论一致。
6. **文档三处呼应**：08 §2.5.5（mock-mcp 重建 checklist）、§2.5.6（PYTHONPATH 废弃 + 自证命令）、
   09 §2.6（排障）、deployment §4.2/§9（验收项 7/8），内容与 compose / 脚本事实一致；
   契约同步测试用 `exported == spec` 全量比对，固化了 77/79 结论。

---

## 5. 安全审查（权重最高项）

| 检查项 | 结果 |
|---|---|
| SQL 注入 / 拼接 | N/A（本次改动仅 sys.path 与 alembic 配置，无 SQL） |
| 命令注入 | 无（未引入 shell/eval/exec；docker 命令仅出现在文档） |
| 敏感信息硬编码 | 1 处测试口令字面量（MINOR-02，非生产）；无密钥/token |
| 口令日志泄露 | 迁移脚本只打印 `admin_username`，不打印口令；`--admin-password` 走 argv 属既有设计（文档已推荐 env 注入） |
| sys.path 注入风险 | 插入的是脚本自身仓库根（由 `__file__` 解析），无外部可控输入，且仓库根无同名 stdlib 模块 |
| 权限/越权 | 不涉及 API 变更；迁移与 bootstrap 为运维一次性命令 |
| 依赖/供应链 | 未新增依赖 |

`security_issues = 0`（无新增可利用漏洞）。

---

## 6. 最终判定

**approved = true**

- 0 BLOCKER，0 MAJOR；DEF-012 修复经父子提交对照 + 子进程 + 真实镜像三层独立复跑验证通过。
- 5 MINOR 均为测试有效性/文档陈旧/实现风格问题，不影响本次交付；建议 MINOR-01、MINOR-04
  在下一轮修复批中顺手收掉（前者关系回归有效性，后者关系运维验收口径）。
- 全量回归 562 passed / 1 skipped / 0 failed，契约 79 paths 三方一致、零漂移。

> 审查纪律声明：本文所有「PASS」均来自本会话独立执行的命令输出（父提交 worktree 复现、
> HEAD 子进程测试、HEAD 重建镜像 docker 实跑、独立 AST 审计、独立 OpenAPI 计数），
> 未采信修复方自报日志作为结论依据；镜像与容器、临时 worktree 已在审查结束后清理。
