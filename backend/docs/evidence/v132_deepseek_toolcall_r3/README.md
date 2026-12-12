# v1.3.2 FIX-DEEPSEEK-TOOLCALL-R3：MINOR-R1 静默成功回归 + MINOR-R2 示例吞真实调用

- 卡片：`t_4e6cff8d` / `[v1.3.2][FIX-DEEPSEEK-TOOLCALL-R3] 回归+示例微修`
- 审查依据：`docs/code_review_report_v132_deepseek_toolcall_r2.md` §5.1 / §5.2（approved=true + 新增 2 MINOR）
- 分支：`v1.3.2/deepseek-toolcall-fix`，基线 **2c2d3d3** → 本卡代码提交 `a5e4f45`（未 push、main 未动）
- 代码：`runtime/compat/tool_text_fallback.py`（+59/−8）
- 用例：`tests/test_v132_deepseek_toolcall_r3.py`（15 条）
- 探针：`probe_r3.py`（同一脚本两棵树跑：`probe_before.log` @2c2d3d3 / `probe_after.log` @a5e4f45）

---

## 1. MINOR-R1（回归，优先）：非规范 DSML 变体从 fail-closed 退化成静默 COMPLETED

### 1.1 根因

R2 的 MINOR-1 收紧要求「必须是**规范**调用结构」(`<|DSML|` / `<tool_call>` + JSON /
`<local_exec>` + 子标签)。真实模型把调用写成**非规范拼写**时（`<dsml_tool_call>{json}`、
`<dsml_call>{json}`、`DSML 调用：{json}`、`<tool-call>{json}`、`<local_exec.call>{json}`），
检测返回空 → 走「普通答复」分支 → run 报 `COMPLETED`、标记原文当答复、通道侧
`succeeded=True` 且不发 notice —— 正是本卡要消灭的「静默成功」（基线 3e395a1 在这类输入上
是 fail-closed）。

### 1.2 修法（约 40 行，含文档注释）

`runtime/compat/tool_text_fallback.py`：没有**规范结构**时多判一档「弱结构」，标记必须同时满足

1. **形态**：`<\w*dsml\w* …>` / `tool[._-]?call` / `local_exec[._-]?call` 变体标签，
   或裸 `dsml` 词（`DSML 调用：{…}`）；
2. **负载**：标记之后 512 字符内出现 `"name"` / `name:` / JSON 花括号。

命中 → `error=noncanonical_tool_markup`、`calls=[]` → 上层
`_unresolved_tool_intent_result`（`INCOMPLETE / unresolved_tool_intent`，保留原文、
零执行、零 pending）。**MINOR-1 不回退**：没有负载特征的裸字样（`DSML 是一种标记语言…`、
`<tool_call> 标签`、`<local_exec.log>`）仍判普通答复。

实现细节：负载位置只扫一遍（`finditer` 取位置），标记位置排序后**单调双指针**匹配
（`loads[cursor] - marker_end <= 512`）——不做「每个标记各扫一个 512 字符窗口」：
240KB / 40k 标记的病态输入仍是毫秒级（`test_minor_r1_weak_detection_stays_linear_on_pathological_input`
断言 < 1s，实测见 `targeted_pytest.log`）。示例区域内的弱结构（`示例：\n<dsml_tool_call>{…}`）
走 MINOR-2 的示例豁免（`examples_only`，不审批、不执行）。

### 1.3 证伪（before=2c2d3d3 / after=a5e4f45，同一 `probe_r3.py`）

| 场景（真实模型形态） | before 2c2d3d3 | after 本卡 |
|---|---|---|
| `<dsml_tool_call>\n{"name": "local_exec", …}`（审查 §5.1 实抓 E2/E3 形态） | completed（静默成功） | **incomplete / unresolved_tool_intent**，executed=0 |
| `<dsml_call>{json}</dsml_call>` | completed | **unresolved**，executed=0 |
| `DSML 调用：{json}`（裸标记 + 负载） | completed | **unresolved**，executed=0 |
| `<tool-call>{json}</tool-call>` | completed | **unresolved**，executed=0 |
| `<local_exec.call>{json}` | completed | **unresolved**，executed=0 |
| （不回退）`DSML 是一种…标记语言` / `cat <local_exec.log>` / `<tool_call> 这种标签` / `<local_exec> 表示执行意图` | completed | **completed**（`detected=False`） |

> after 的 `run.error` 均为 `UNRESOLVED_TOOL_INTENT: parse_failed:noncanonical_tool_markup`；
> `final_content` = 原文（保留证据）。原始日志：`probe_before.log` / `probe_after.log`。

---

## 2. MINOR-R2（残留）：示例启发式吞掉真实调用

### 2.1 根因

`_mask_examples()` 把「**任何**含示例标记且以 `：` 结尾的行 + 后 1~2 行」整段抹成空白。
`比如可以运行：\n<local_exec><command>echo hi</command></local_exec>` 因此被判
`examples_only` → `COMPLETED`，真实调用**静默丢弃**（方向安全、无提权，但审批人永远看不到
这次调用，与 MINOR-3「不静默丢文本意图」的修法精神冲突）。

### 2.2 修法

示例标记分两档：

- **明确标注**（`示例 / 例子 / 举例 / 示例格式 / 不是真的 / 不要真的 / 别真的 / example /
  e.g. / sample`）→ 仍豁免该行 + 以 `：` 引出的 1~2 行示例体；
- **口语化举例**（`比如 / 例如`）→ **不再**豁免所在行/后续行，只作为**围栏代码块**的
  语境标记（``例如可以这样写：\n```\n…\n``` `` 仍是示例）；
- 行内反引号引用仍按文档引用处理（``系统支持 `<tool_call>…` 这种语法``）。

于是「真实调用 + 口语化示例语境」重新进入审批链路，`source=text_fallback` 标注不变。

### 2.3 证伪

| 场景 | before 2c2d3d3 | after 本卡 |
|---|---|---|
| `比如可以运行：\n<local_exec><command>echo hi</command></local_exec>` | examples_only → **completed** | **approval_required**，pending=[`local_exec`]，executed=0 |
| `例如可以用这个：\n<local_exec>…` | examples_only → completed | **approval_required** |
| `比如：<tool_call>{json}</tool_call>`（同行） | examples_only → completed | **approval_required** |
| （不回归）`示例：\n<local_exec>…` | examples_only → completed | **completed**，executed=0 |
| （不回归）`调用格式如下（示例，不是真的要执行）：…` | examples_only | **examples_only** |
| （不回归）`例如可以这样写：\n```…``` ` | examples_only | **examples_only**（围栏 = 展示块） |
| （不回归）行内反引号引用 | examples_only | **examples_only** |
| 示例区 + 区域外的真实调用 | — | **approval_required**，pending 只有区域外那条（`echo hi`） |

---

## 3. 安全核心不回归（`probe_r3.py` SEC-*，before/after 逐字段一致）

| 场景 | before | after |
|---|---|---|
| 文本调用（规范 DSML）未批准 | approval_required，executed=0 | 同 |
| 批准后重放 | 恰执行 **1** 次（`['local_exec:echo hi']`） | 同 |
| 未知工具 | unresolved，`unknown_tool:['nonexistent_tool']`，executed=0 | 同 |
| `direct` 阶段禁工具 | unresolved，`tools_forbidden_in_this_phase` | 同 |
| 解析失败（`<local_exec></local_exec>`） | unresolved，`parse_failed:local_exec_missing_arguments` | 同 |
| 只读工具文本调用 | 直通执行 1 次（`search_docs`） | 同 |

**变异证伪**（证明新增分支是**活门**，不是装饰）：

| 变异 | 改法 | 结果 |
|---|---|---|
| m1 | `parse_text_tool_calls` 里 `loose = []`（关掉弱结构分支） | R1-a…e 全部回到 **completed**（静默成功复现）⇒ 弱结构分支是唯一拦住它的代码（`mutation_m1.log`） |
| m2 | 行豁免改回 `_EXAMPLE_MARKER_RE`（弱标记也吞行） | R2-a…c 回到 **examples_only / completed** ⇒ 标记分档承重（`mutation_m2.log`） |

> 两次变异后均 `git checkout -- runtime/compat/tool_text_fallback.py` 复原，`git status` 只剩证据文件。

---

## 4. 门禁数字

### 4.1 定向回归

| 树 | 用例 | 结果 |
|---|---|---|
| after `a5e4f45` | `test_v132_deepseek_toolcall_r3.py`(15) + `_r2.py`(21) + `_r1.py`(17) | **53 passed**（`targeted_pytest.log`） |
| before `2c2d3d3`（同一批文件拷入） | 同上 | **6 failed / 47 passed**（`targeted_before.log`） |

6 条 before 红 = 本卡两条修法的直接证伪（R1 五变体检测 + R2 三形态审批 + 弱结构示例豁免），
其余 9 条为不回归哨兵（在两棵树都绿）。

### 4.2 全量 PG 矩阵（PG 16.x，`FA_TEST_DB_DIALECT=postgres` + `FA_TEST_PG_URL`，本 worktree）

- 命令：`pytest -o addopts="" -q -p no:cacheprovider tests --junitxml=pg_full_r3.xml`
- 结果：**`2645 passed, 8 skipped, 0 failed`（1374.22s / 22:54）**
  - junit：`tests=2653 failures=0 errors=0 skipped=8`
  - 与 R2 基线（`2630 passed / 8 skipped`）**恰好 +15** = 本卡新增用例数，0 回落。
- 原始产物：`pg_full_r3.log`（进度 + 汇总）、`pg_full_r3.xml`（逐用例）。

### 4.3 契约（本卡不改路由/模型 → 契约不变）

| 副本 | md5 | paths |
|---|---|---|
| 本 worktree `docs/contracts/openapi.json` | `ca218ae74894f8341e0cb12b3715c01e` | 113 |
| 项目级 `docs/contracts/openapi.json` | `ca218ae74894f8341e0cb12b3715c01e` | 113 |
| `frontend/flash-agent-frontend/docs/contracts/openapi.json` | `ca218ae74894f8341e0cb12b3715c01e` | 113 |
| `frontend/.../tests/contract-snapshot/openapi.json` | `ca218ae74894f8341e0cb12b3715c01e` | 113 |
| live spec（`scripts.export_openapi.build_app().openapi()`，同 `json.dumps` 口径） | `ca218ae74894f8341e0cb12b3715c01e` | 113 |

四份文件副本 + live spec **五者一致**，与 R2 报告同一 md5（未变）。

### 4.4 凭据

- `secret/*.env` 的 5 个敏感取值作 needle，扫本卡改动文件 + 未跟踪证据（17 文件）
  → `real_value_hits=0`、`pattern_hits=0`（`credscan.log`）。
- 证据/日志不含口令；PG 连接串只进子进程 env。

---

## 5. 变更清单

```text
runtime/compat/tool_text_fallback.py   +59/-8   弱结构检测（线性双指针）+ 示例标记分档
tests/test_v132_deepseek_toolcall_r3.py         15 条证伪/回归用例
docs/evidence/v132_deepseek_toolcall_r3/        本证据包（探针/变异/PG/契约/凭据）
```

公共 API 不变（`TextToolParseResult` 字段未增删；`parse_text_tool_calls` /
`contains_tool_text` 签名不变；`contains_tool_text` 仅测试/证据引用）。无迁移、无新依赖、
无 schema 变化、无路由变化。

## 6. 残余（INFO，不影响本卡结论）

1. **规范结构 + 弱结构并存**：规范结构照常走审批/执行，弱结构片段留在可见答复里（不执行、
   不再二次解析）。本卡没有把它升级为整轮 fail-closed —— 那会对「正常答复里提到了格式」
   的散文产生误伤；如要收紧另开卡。
2. **512 字符窗口**（与 R2 `_open_has_structure` 同口径）：负载距标记 >512 字符仍判普通答复，
   语义已由 `test_minor_r1_payload_window_is_bounded_512_chars` 固化。
3. **口语化举例不再豁免**：模型确实只想展示示例但用「比如」措辞时会挂一张审批单
   （方向 fail-closed，拒绝即可）。要豁免请让它用「示例」/围栏/反引号。
