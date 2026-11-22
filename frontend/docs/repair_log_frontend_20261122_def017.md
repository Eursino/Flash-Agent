# DEF-017 前端交付日志 — 模板管理+配置发布闭环（含收尾复验，2026-11-22）

- 任务链：DEF-017 批1-4（前序卡）+ 收尾卡 Kanban t_a645fe42「旅程复验+归档（精准接力）」
- 仓库：`frontend/flash-agent-frontend`，交付 HEAD 见 §4（未 push，树干净）
- 结论：**旅程 4 检查点全部 PASS（真实后端 18099 + preview 4173 浏览器复验）；三门禁引用前序全绿证据（本卡仅 docs 改动，按卡指令不重跑）；证据 17 件归档；宿主机零残留**

## 1. 代码工作（前序卡已完成，本卡禁止重做，仅列账）

| commit | 批 | 内容 |
| --- | --- | --- |
| `e7eaff5` | 批1 | 契约再生成（83 paths/111 routes）+ 模板 CRUD API 层 + ConfigBody 逐键对齐真实 schema + configSchema 镜像模块（golden 探针逐字 parity） |
| `1369e87` | 批2 | 模板管理 UI（列表/创建/编辑/删除+作用域选择器+409 引用保护/SCOPE_LOCKED 如实展示）+ ConfigBodyEditor + Runtime 详情「去配置」预筛跳转 + mock 全量镜像 + 59 schema parity 用例 |
| `7d8c629` | 批3 | 18 视图级用例 + stateMachine retired 终态对齐后端 DB CHECK |
| `69dc25d` | 批4 | DiffOut.changes 镜像后端 `_flat_diff` 扁平 dict（旅程实证修复） |

## 2. 本卡旅程复验（真实后端，admin 重新登录，wire 钩子 13 条）

| 检查点 | 结果 | 证据 |
| --- | --- | --- |
| 模板列表可见 def017-闭环模板（作用域 Runtime：def017-验证机） | PASS | `09_template_list_v1_published.png` |
| 版本 v1 已发布，desired=`25859b5f-e6c3-4fce-8308-febc9a3056e1`（与交接一致） | PASS | 同上 + wire `GET /config-versions` 200 |
| Runtime 详情配置 tab：`config:diff` 200 扁平 dict（provider/runner/schema_version/tools，left none→right 25859b5f）；`config:effective` 200 三级继承（company-default v1 + Runtime 覆盖 def017-闭环模板 v1），生效值含发布内容（provider.api_key_ref=6bf44b8b 引用、max_tokens 2048、runner/tools 全键），SHA-256 b51611bf72ac…；rt-def017 offline 故 applied 为空属正常 | PASS | `10_runtime_config_tab_diff.png` / `11_runtime_config_effective.png` |
| 「去配置」跳转 `/config-publish?scope_type=runtime&scope_id=rt-def017`，预筛横幅+模板筛选器预选 def017-闭环模板，模板列表 1 条（company-default 被过滤） | PASS | `12_goto_config_prefilter.png` |

wire 级证据：`13_journey_reverify_wire.json`（13 条 req/res，登录请求不在钩子安装后故无密码 body）。
前序 run 曾出现 `config:effective` IntegrityError（server.log），本次复验 200 正常，未复现。

## 3. 三门禁（引用前序 run @69dc25d 最终代码态，本卡仅 docs 改动不重跑）

| 门禁 | 结果 | 证据（前序日志原样归档） |
| --- | --- | --- |
| lint（eslint .） | 0 error 0 warning | `gate_lint_69dc25d.txt` |
| tsc（vue-tsc --noEmit） | 0 error | `gate_tsc_69dc25d.txt` |
| vitest 全量 | 20 files / **419 passed** / 0 failed | `gate_vitest_69dc25d.txt` |
| build | ✓ built in 11.95s（13:25:35，HEAD commit 之后重建） | `gate_build_69dc25d.txt` |

## 4. Commit 清单（未 push，树干净）

| commit | 内容 |
| --- | --- |
| `d78e0e4` | 旅程前半程截图 8 件归档（前序未提交项，敏感值扫描全 CLEAN） |
| `4594c69` | 旅程复验归档 5 件（截图 4 + wire JSON；真秘密值扫描全 CLEAN，命中项为资源 ID/schema 字段名） |
| `c3b71df` | 三门禁证据引用归档 4 件（.log→.txt 惯例） |
| （本 commit） | 工程日志 |

证据目录 `docs/evidence/def017_fe/` 共 **17 件**（12 PNG + 1 wire JSON + 4 gate txt），`git ls-files` 对账一致。

## 5. 清理（宿主机零残留，脚本逐项验证）

- 后端 pid 17420（18099，/proc cmdline 校验归属 def017_fe_server.py）SIGTERM 停止；端口 18099 关闭
- preview pid 17587/17586（4173）停止；端口 4173 关闭
- browser session def017：Cookie 先清（CDP deleteCookies），daemon 经 harness admin 优雅 shutdown，11 个 chrome 子进程全清，user-data-dir 删除
- 临时库 `scratch/def017-fe/console.db`（含 shm/wal）整目录删除；def017 scratch 探针/日志 30 件删除；daemon runtime dir 删除
- 终验：两端口 connect 失败、进程扫描零残留（仅清理脚本自身）

## 6. 纪律

- 未 push；无伪造输出，全部数字来自 wire JSON/重定向日志实读。
- 证据入库前运行时敏感值扫描：admin 密码/FA_MASTER_KEY/种子 secret 值全 CLEAN（粗扫命中项经分类为资源 ID 与 schema 字段名，非秘密）。
- 本卡未改任何业务代码，未重做 UI；未使用容器。