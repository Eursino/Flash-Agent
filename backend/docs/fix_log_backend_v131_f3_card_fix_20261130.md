# v1.3.1 F3 P1 FIX 工程日志（后端）：修净审查 4 MINOR

- 任务卡：`t_a034411f`（[v1.3.1][F3-P1-BE-FIX] 修复4MINOR）
- 审查来源：`t_084c3f6a`（approved=true，0B/0MAJOR/4 MINOR），报告
  `docs/code_review_report_v131_f3_card_be_r1.md` §5
- 基线：`v1.3.1/f3-card` @ **dc08f02**（+ 证据 `ff9ca55`）
- 本卡分支/worktree：`v1.3.1/f3-card-fix` @ `.worktrees/t_a034411f`（未 push、未改 main，main 仍 `32d42f4`）
- 证据包：`docs/evidence/v131_f3_card_fix/`（README + 探针/日志/junit/md5/扫描）

## 1. 口径纠正（MINOR-1 的后半句）

审查指出 `fix_log ≈ §3 第 2 条` 把「四眼」列为已复用能力，与 `feat_log §1.1`（四眼需独立卡）
互相矛盾。**审查结论正确**：修复前 Runtime 侧全仓无 `require_four_eyes`，`WeComConfig` 无该字段，
契约把该键当未知键拒绝（400），卡片与文本两条路径都放行自批。

本卡做了两件事，避免再次「口径比代码乐观」：

1. 代码：真正实现四眼（见 §2 MINOR-1）；
2. 文档：`fix_log_backend_v131_f3_card_20261130.md` §3 第 2 条改为如实口径（「四眼当时并未实现，
   本条原写法属口径失真，已由 t_a034411f 落地」）；`feat_log_backend_v131_f3_card_20261130.md`
   §1 注明该句原意仅指 Console 侧 RBAC 四眼，Runtime 侧由本卡落地。

## 2. 四个 MINOR 的修复

### MINOR-1（安全）：四眼/自批防护真正落地

- 契约：`shared/protocols/channel_schema.py` 新增 `require_four_eyes`（`boolean`，默认 **false**，
  与设计 D9 一致：默认开启会让单人小团队无人可批）；`WeComConfig` 增加同名字段并由
  `from_settings()` 读取；`manager._settings_of()` 纳入 round-trip（重建通道不丢开关）。
- 判定：`self_approval_forbidden(item, decided_by, approvers)` —— 发起人取审批项 `user_id`
  （企微 userid），**两侧都先经 `approvers` 映射**再比较 `decided_by`，避免「userid vs Console 用户名」
  口径错位；无发起人身份时不判定（不放宽其它授权）。
- 落点：`_handle_approval_command()`（卡片点击 `source=wecom_card` 与文本指令 `wecom_command`
  **共用同一入口**）在 `approvers` 白名单判定之后、状态机之前拒绝，回执明确文案并
  `_log_approval_denial(reason=SELF_APPROVAL_FORBIDDEN)`；审批项保持 `pending`、零执行。
- 卡片展示：新增展示态 `self_forbidden`（`CARD_TITLES`/`CARD_STATUS_LINES`/
  `card_state_for_result`），**不落盘为审批项 card_state**（自批是「某个人」被拒，不能把整张卡的
  状态改掉，否则其他审批人重连后看到错误状态）。
- 证伪：开关开启时卡片自批 → `approval_self_forbidden`、`executed=False`、`runtime.executed=[]`；
  文本自批同拒；开关关闭（默认）自批照旧执行（说明修复未改默认口径）。

### MINOR-2（文档）：台账路径

`docs/deployment/05_runtime.md` 的台账路径变量名由 `FA_RUNTIME_` + `DATA_DIR`（不存在的变量）改为
`$FA_RUNTIME_STATE_DIR/channels/<name>/wecom_card_events.json`。与代码一致
（`runtime/service.py` `root = state_dir or os.environ["FA_RUNTIME_STATE_DIR"]` →
`os.path.join(root, "channels")`；`manager._start` 再拼通道名；`WeComChannel` 落
`wecom_card_events.json`）。同时把 07 章 §4.5 的刷新/补发 `task_id` 口径补全。
证伪用例同时断言：全仓 `docs/**/*.md` 不再出现 `FA_RUNTIME_DATA_DIR`。

### MINOR-3（真机风险）：刷新/补发改用新 task_id + Mock 补唯一校验

- 根因：刷新（重连）与补发（超 5s 预算）都是 `aibot_send_msg` **新消息**，旧实现复用原 `task_id`；
  官方与真机取证都说「`task_id` 同 bot 不可重复」，真机会静默拒发（`except` 捕获只记 WARNING），
  约束④（重连刷新）与超预算补发表面上「有实现」，生产可能是死的。
- 修复：`ApprovalStore.allocate_card_task()` 按审批项 **`card_task_seq` 单调递增**（随审批项落盘，
  重启继续）派生 `<base_task_id>#r<n>`，**先登记 `card_tasks` 再发送**；`_refresh_one_approval_card()`
  只遍历**根卡**（`derived_from` 缺省）派生新 id，避免每刷一次卡片数翻倍；`_finish_card_followup()`
  同样派生新 id 并重新渲染。事件按 `task_id` 反查（`get_by_task_id`）仍命中同一审批单，授权/幂等不变。
- Mock 补真机语义：`mocks/mock_wecom.py` 对 `aibot_send_msg` 的 `template_card.task_id` 做**同 bot
  唯一校验**（重复 → `40058 duplicate task_id`），`/__mock/state` 暴露 `card_task_ids`。这样「复用
  task_id」在测试面**测得出**（旧实现现在会红）。
- 证伪：同一条探针在 dc08f02 上 `sent=[<原 id>]`（复用）→ FAIL；修复树 `sent=['<id>#r1']` → PASS；
  旧 Mock 接受第二次同 task_id（FAIL）→ 新 Mock 40058（PASS）；两次刷新发送 id 互不相同且都
  能反查到同一审批单。

### MINOR-4（持久性）：rename 后 fsync 父目录

`_atomic_write()` 末尾新增 `_fsync_directory(path.parent)`（`os.open(dir, O_RDONLY|O_DIRECTORY)`
+ `os.fsync` + `close`）。文件系统不支持目录 fsync 时只告警不中断写（不能因平台边界让审批状态写不进去）。
证伪：patch `os.fsync` 观测到 `fsync_kinds=[False(文件), True(目录)]`；并断言顺序为
`replace → fsync(dir)`。基线只有 `[False]`。

## 3. 门禁（原始日志见证据包）

| 门禁 | 结果 |
|---|---|
| 证伪探针（6 条，同一脚本两棵树） | before **0 passed / 6 failed**；after **6 passed / 0 failed** |
| 新增用例（`tests/test_v131_f3_card_fix.py`，11 条） | 11 passed（与作者 23 条合计 34 passed） |
| 定向回归（19 文件，PG16 隔离 schema） | **287 passed / 0 failed**（73.61s） |
| 全量 PG 矩阵（`-m "not sqlite_only"`，2547 采集） | **2539 passed / 8 skipped / 0 failed / 0 errors**（1330.31s，`MATRIX_RC=0`） |
| 契约（重导两副本） | md5 **`69798ce300af010d79151a426721ba30`** ×2，112 paths；diff 仅 +`require_four_eyes`（15 行） |
| 凭据 | credential_values=5 / credential_hits=**0**（identifier 命中为测试账号名，非凭据） |

8 skipped 与基线同集：7 条缺 `pg_dump/pg_restore` 客户端、1 条 64 位平台符号位不可复现；非本卡引入。

## 4. 边界与遗留（如实）

- **四眼覆盖范围**：本实现覆盖 Runtime 通道的**卡片点击与文本指令**两条决策路径（共用
  `_handle_approval_command`）。Console UI 审批走 `WeComChannel.approve()` 直连（Console 侧 RBAC +
  `confirmation_service` 自己的四眼），两者不互相替代；本卡未改 Console 审批口径。
- **MINOR-3 的真机确认**：本次按「安全侧」直接改为派生新 `task_id`（审查建议的方案），Mock 已按
  官方语义补唯一校验；真机 U5（同 task_id 二次 `send_msg` 的实际 errcode）仍是建议的补充取证，
  但即使真机不拒绝，派生新 id 也**兼容**旧行为（只是多几个唯一 id），不构成回退风险。
- `card_tasks` 会随刷新次数增长（每次一条派生登记）。单审批量级下可忽略；已在代码注释说明派生项
  不参与根卡遍历，不会导致重复扇出。
- 未 push、未改 main（main 仍 `32d42f4`）；worktree 内仅 `var/`（测试运行期目录）未跟踪。
