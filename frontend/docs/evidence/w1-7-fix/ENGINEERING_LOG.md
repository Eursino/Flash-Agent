# 工程日志 — [v1.2][W1-7-FIX] F2 前端方法枚举文案修订（t_9fbfb83a）

- 日期：2026-11-27（UTC）
- 分支：`v1.2/w1-6-http-fe`，基线 `ab6bccd`（W1-6-FINISH 收尾提交）
- 依据：R1 审查报告 `docs/code_review_report_v12_f2_frontend_r1.md`（t_cf539f2f，approved=false：0 BLOCKER / 1 MAJOR / 3 MINOR / 6 INFO）
- 契约源：backend `main` @ `d13db76`（`runtime/http_policy.py` L157-163 运行期权威）
- 纪律执行：只 add 本卡路径；未 push；main 未动；后端未改；未重做已提交主体；契约快照未动（md5 `27a6ba1882ef308273d9a80dd5de1626` 与 R1 一致）。

## 1. MAJOR-1 修订（必修，已完成）

后端权威（d13db76 实测）：`READ_ONLY_METHODS={GET,HEAD}`；`WRITE_METHODS={POST,PUT,PATCH,DELETE,OPTIONS}`；两集不相交；`http_tool.py` L96/L122 的 tool schema enum 直接 `sorted(...)` 这两个集合。

前端误述：把 OPTIONS 写成只读工具方法（3 处），写工具枚举/风险文案漏 OPTIONS（3 处）。按 grep 全量命中修订 **3 文件 6 行**（R1 表述「4 行」为口径差，types.ts 实为 2 行、HttpToolEditor.vue 实为 3 行）：

| 文件 | 行 | 修订 |
|---|---|---|
| `src/api/types.ts` | 454 | 只读注释 `GET/HEAD/OPTIONS` → `GET/HEAD` |
| `src/api/types.ts` | 456 | 写工具注释 `POST/PUT/PATCH/DELETE` → `POST/PUT/PATCH/DELETE/OPTIONS` |
| `src/components/HttpToolEditor.vue` | 44 | `WRITE_TOOL_RISK_TEXT` 写工具枚举补 OPTIONS |
| `src/components/HttpToolEditor.vue` | 185 | 已启用 hint `GET/HEAD/OPTIONS` → `GET/HEAD` |
| `src/components/HttpToolEditor.vue` | 211 | 三重闸门红色警示写工具枚举补 OPTIONS |
| `src/utils/configSchema.ts` | 666 | `CONFIG_BODY_GUIDE.tools.http_request` desc 一行两处同修（`ConfigBodyEditor` SCHEMA_HELP 单源派生，改源头即覆盖 UI 帮助面） |

排除项：`docs/deployment/03_frontend.md:313` 的 `POST/PUT/PATCH/DELETE` 属 CSRF Token 语境，与 HTTP 工具无关，不改（R1 已认定）。

同步测试断言（`tests/httpToolConfig.test.ts` 新增 describe）：desc 必须含 `http_request（GET/HEAD，read_only）` 与 `http_request_write（POST/PUT/PATCH/DELETE/OPTIONS，privileged）`；`OPTIONS` 全文仅 1 次且必须在 `DELETE/OPTIONS` 写枚举上下文；禁 `GET/HEAD/OPTIONS`、禁 `POST/PUT/PATCH/DELETE，`。R1 逃逸根因（818 用例对方法枚举文案零覆盖）已补护栏。

## 2. MINOR 收口

- **MINOR-1（编辑器组件零测试）— 已修**：新增 `tests/httpToolEditor.test.ts`（5 用例，jsdom × createApp × Element Plus 真实挂载，沿用仓库 harness 惯例，无新依赖）：
  - E1 运行期默认值 10/262144/3/8/[80,443]/enabled=false/allow_write=false（镜像 http_policy；R1 变异 M4 护栏）+ body=null 不可用态；
  - E2 allow_write fail-closed：点击→风险确认框（文案含 OPTIONS）→取消保持 false 无警示→确认 true+三重闸门警示（R1 变异 M5 护栏）；
  - E3 「写入配置 body」emit 九字段全量 + tools 其余键（allowed/denied/max_tools_per_request/local_exec）原样保留（合并非替换）；
  - E4 读工具 hint = GET/HEAD 不含 OPTIONS（MAJOR 组件层护栏）。
- **MINOR-2（控制字符 repr 差异）— 已修**：`configSchema.ts::pyReprString` 对 C0（\t\n\r 除外）/DEL/C1（0x7f、0x80-0x9f）按 Python repr 输出 `\xNN`。FE esbuild CJS 与 backend d13db76 真实函数（`_host_entry_error`/`http_request_config_errors`/`repr`）同输入对拍 **13 项 0 差异**（见 repr-parity-probe.txt）；新增 2 用例锁定（pyRepr 9 值 + hostEntryError 3 值 + 语义错误全路径 1 值）。R1 记录的 50 例主机名差分中 2 处文案差异根因消除。
- **MINOR-3 / H-1（分支基线漂移）— 记录不修**：按卡纪律「禁重做主体」，本轮不在 fix 分支 rebase main；R1 已实测合并 0 冲突且 D10 保留，留待集成卡处理。
- **INFO-5（EOF 无换行）— 顺带修**：`configSchema.ts` 末尾补换行。

## 3. 四门禁（本机亲跑，日志见本目录）

| 门禁 | 结果 | 备注 |
|---|---|---|
| vitest run | **826 passed / 47 files**，rc=0，27.62s | 基线 818 + 新增 8（httpToolConfig 3 + httpToolEditor 5） |
| vue-tsc --noEmit | rc=0 | |
| npm run build | rc=0，14.73s | 仅 element-plus chunk>500kB 既有告警（与基线一致） |
| eslint . | rc=0，**0 error / 8 warning** | 与基线逐条持平（ProfileEditorView 4 + RuntimeDetailView 4，均非本卡文件） |

## 4. 变异见证（新护栏可证伪）

三个变异注入后定向 vitest 全部 rc=1（转红），随后逐字节复原（sha256 校验）：
- M-MAJOR：desc 读枚举回退 `GET/HEAD/OPTIONS` → MAJOR-1 断言红；
- M4（R1 逃逸项）：`DEFAULT_MAX_RESPONSE_BYTES` 262144→65536 → E1 红；
- M5（R1 逃逸项）：移除 allow_write 风险确认（.then/.catch 块→直接赋值）→ E2 waitFor 确认框超时红。

## 5. 遗留与建议

- MINOR-3 基线漂移留待集成卡（R1 合并演练 0 冲突）。
- R1 INFO-1（IDN 归一键 2 处文案差异）非本卡范围：属归一化键展示差异、判定一致，未动。
- 修复后请 lead 派 R2 复审（通过标准 0 BLOCKER / 0 MAJOR）。
