# 修复日志 · UI-12 Runner 策略审查两 MAJOR（发布继承破坏 / 静默不生效）

- 卡号：`t_6ce2d81e`（后端）
- 依据：`docs/code_review_report_ui12_be_r1.md`（审查卡 `t_64ee42db`，approved 但 2 MAJOR 必修）
- 日期：2026-11-24
- 工作目录：`/opt/data/projects/flash-agent/backend/flash-agent-backend`
- 基线 HEAD：`f9d4236`（修复时主工作区 HEAD；期间并行卡又提交了 `6373e01`、`4d80395`，均未触碰本卡文件）
- 本地 commit（**未 push**）：见 §6

## 1. 两个 MAJOR 的根因（审查方证据已复核，均亲跑复现）

| # | 现象 | 根因 |
|---|---|---|
| MAJOR-1 | 策略发布后，全局默认改 provider/tools **不再下发**到该 Runtime | `runner_policy_service.draft_policy` 把「当前生效整份配置（含 provider/tools/mcp/profile）」+ runner 段一起写成 runtime 层版本。`config_service` 的分层解析里 runtime 层整层参与 `deep_merge` → 那一刻的快照永久遮蔽 global 层的一切后续变更（三级继承被破坏） |
| MAJOR-2 | 同 scope 有第二份 runtime 模板（如 `runtime-config`）时，`publish` 返回 **200 但策略静默不生效** | `runtime_scope_templates` 按 `(name, id)` 排序 + `ordered_layers` 只按 `(scope_type, scope_id)` 稳定排序 → 同 scope 内**模板名字典序靠后**的那层最后合并、覆盖同名键。`runtime-config` > `runner-policy`，于是策略层永远被压住，且接口只回 200 |

两处都是「看起来成功了，实际没生效」——与本卡要守的「不许假装生效」直接冲突。

## 2. 修复（写入侧只固化差异 + 解析侧按模板身份定层序 + 发布前预演生效值）

### 2.1 MAJOR-1：策略版本只固化 `runner` 段差异

- `console/services/runner_policy_service.py::draft_policy`
  - 版本体从 `{**当前生效整份配置, "runner": merged}` 改为 **`{"runner": merged}`**；
  - provider / tools / mcp / profile 全部继续由 global / runtime_group 继承；`channels` 是
    运行期资源段（资源表按归属动态生成），永远不进配置体；
  - 仍校验「合并后的**完整生效配置**」（`deep_merge(当前生效, {"runner": …})` 走
    `validate_config_body(..., partial=False)`），即落库的虽只是差异，但跑出来的必须是合法配置；
  - `changed_paths` 改为对「合并结果」求 diff（只落在 `runner.*`，不会因为其余段没被复制而
    出现一堆假的删除路径）。
- `console/services/config_service.py::_layer_body`（新增，解析期第二道）
  - 策略模板层在参与合并时**裁到 `{"runner": …}`**：`is_policy_template(template)` 为真时只取
    runner 段。这样**修复前已发布的存量版本**（整份冻结体）也立刻回到继承口径，不需要数据迁移
    / 重发布（探针 C01 实证）。

### 2.2 MAJOR-2：层序按模板身份确定，不再靠名字排序猜

- `shared/protocols/runner_policy.py`：`POLICY_TEMPLATE_NAME` 常量移到 shared（写入侧与解析侧
  单一事实源），`console/services/runner_policy_service.py` 改为从 shared 导入（保持模块内可见）。
- `shared/protocols/config_merge.py`：`ConfigLayer` 新增 `precedence`（同作用域显式优先级，
  默认 0 = 历史行为），`ordered_layers` 排序键变为
  `(作用域层级, 作用域 id, precedence)`；新增常量 `POLICY_LAYER_PRECEDENCE = 10`。
  `precedence` 不进 `as_dict()`，**OpenAPI 契约零变化**。
- `console/services/config_service.py`：新增 `is_policy_template()` /
  `template_layer_precedence()`；`runtime_scope_templates` 排序改为
  `(precedence, name, id)`；`runtime_layers` / `config_for_version` / `classify_preview` 三处
  构层全部带上 precedence（否则 dry-run / last_good 探测会算出与运行期不同的生效值）。
- 结论：策略层**永远**在同作用域最后合并——绑定的是模板身份（固定名 + 唯一作用域 → 唯一模板），
  不是「名字靠后就赢」的巧合。

### 2.3 「发布 ≠ 生效」必须显式报错（MAJOR-2 的兜底）

- `runner_policy_service.effective_runner_preview()`：用运行期同一份解析
  （`config_service.config_for_version`，把该层替换成待发布版本再按三层合并）预演「发布后的
  生效 runner」。
- `runner_policy_service.assert_publish_takes_effect()`：预演值 ≠ 待发布版本的 runner 段 →
  **`409 RUNNER_POLICY_SHADOWED`**，`details` 带
  `reason`（`version_not_applicable` / `shadowed_by_layer`）、`expected_runner`、
  **当前**真正生效的 `effective_runner`、发布后 `preview_runner`、以及 `layers` 层序清单。
- `console/api/routes/runner_policy.py::publish_runner_policy`：在 `publish_version` **之前**
  调用（不生效就一行都不写，版本仍是 validated/draft，可修正后重发）。说明写在函数体注释而
  不是 docstring——docstring 会进 OpenAPI operation description，改它就得连带重新导出契约，
  会把并行卡在飞的 spec 变更一起带进本卡。

## 3. 效果级回归（不是「配置已存」）

### 3.1 独立探针（自建，不复用 `tests/test_ui12_runner_policy.py` 的任何 helper）

`docs/evidence/ui12_runner_policy/r1_fix/probe_major_r1.py`（真 Alembic 迁移库 + 真
`create_app` + 真 HTTP 登录/CSRF；改公司默认走 `config_service.create_version →
validate_version → publish_version` 真管线）：**17/17 PASS**（日志同目录 `probe_major_r1.log`）

| 段 | 断言 | 结果 |
|---|---|---|
| A01 | 策略版本体只有 `runner` 段 | PASS `['runner']` |
| A02 | 发布即生效（响应 `effective_runner` = 策略） | PASS complex / 9 |
| A03 | 发布后 provider 仍来自全局默认 | PASS `mock-small` |
| A04 | 对照组（无策略 Runtime）跟随全局 | PASS `mock-company-big` / 20 |
| **A05** | **MAJOR-1 转绿**：改全局 provider 后，已发布策略的 Runtime 也随之变（原 C09 FAIL） | PASS `mock-company-big` |
| **A06** | **MAJOR-1 转绿**：`tools.allowed` 也跟随全局 | PASS `['search_docs','create_ticket']` |
| A07 | 策略段仍以 Runtime 策略为准 | PASS complex/6/4/9/120 |
| B01 | `runtime-config` 覆盖体先生效（fast_tool 1/0/5/30） | PASS |
| **B02** | **MAJOR-2 转绿**：同 scope 已有 `runtime-config` 时策略发布真的生效（原 200 假成功） | PASS complex / 9 |
| B03 | `config:effective` 同源：策略段 = 5/3/9/120 | PASS |
| B04 | `runtime-config` 的非策略段仍生效（策略只对 runner 有权威） | PASS `['search_docs']` |
| B05 | 字段来源如实指向 `runner-policy` 层（模板身份绑定） | PASS |
| C01 | **存量数据**：修复前「整份冻结体」在解析期被裁到 runner 段 → provider 跟随全局 | PASS |
| C02 | 冻结体里的策略值仍然生效（7/45） | PASS |
| D01/D02 | 版本与 Runtime 不匹配 → `409 RUNNER_POLICY_SHADOWED`（不静默 200），带 reason/层序 | PASS |
| D03 | 被拒绝的版本没被发布（仍草稿，生效值未变） | PASS |

### 3.2 新增/更新用例（`tests/test_ui12_runner_policy.py`，29 → 33）

- 更新 `test_put_creates_runtime_scope_draft_inheriting_other_sections`：断言草稿体
  `set(body) == {"runner"}`、`changed_paths` 只落在 `runner.*`（原断言「body 里带 provider/tools」
  正是 MAJOR-1 的错误口径）；
- 新增 `test_policy_publish_only_freezes_runner_section`（MAJOR-1：发布策略后改公司默认
  provider/tools/runner 上限 → `config:effective` 随之变，策略段仍以策略为准）；
- 新增 `test_policy_publish_beats_second_runtime_scope_template`（MAJOR-2：先有 `runtime-config`
  再发布策略 → 生效、来源指向策略层、`runtime-config` 的非策略段仍生效）；
- 新增 `test_publish_rejects_version_that_would_not_take_effect`（409 显式报错且零副作用）；
- 新增 `test_policy_layer_precedence_is_template_identity_not_name_order`（层序与列表顺序无关）。

`tests/test_ui12_runner_policy.py`：**33 passed**（`pytest_ui12_r1_tail.log`）。

### 3.3 全量 pytest

| 环境 | 结果 | 说明 |
|---|---|---|
| **隔离 worktree**（`f9d4236` + 本卡 diff，无并行卡未提交改动） | **782 passed / 1 failed / 2 skipped**（298s） | 唯一 failed 是 `test_bug_r3_001_provider_failure::test_end_to_end_provider_500_approval_failed_then_retry` |
| 干净 HEAD 基线（`4d80395`，无本卡改动） | 同一条用例 **failed**（`pytest_head_baseline_r3_tail.log`） | ⇒ 该失败**在本卡之前就存在**（并行卡审批链路改动），与本卡无关 |
| 主工作区当前树（含并行卡未提交改动） | 781 passed / 3 failed | 3 条均为并行卡在飞改动所致：`test_openapi_contract_sync`×2（其新路由/新 schema 尚未导出契约）、`test_review_fixes::test_both_execution_paths_use_guarded_executor`（其 `runtime/flash_runner.py` 改造中） |

### 3.4 契约零漂移

`openapi_drift.log`：本卡改动后 live spec 与**项目级 + 仓库内**两份 `docs/contracts/openapi.json`
**逐字节一致（0 differences）**——修复刻意不改路由 docstring/schema，避免把并行卡的 spec 变更
混进本卡提交。

## 4. 影响面 / 兼容性

- **API 契约不变**（无字段增删、无 operation description 变化）。`PUT` 响应里的 `body` 语义更诚实：
  它是「本模板版本实际固化的内容」（只有 runner 段），不再假装是「整份生效配置」；生效值看
  `effective_runner` 与 `GET /runtimes/{id}/config:effective`。
- **存量数据自愈**：修复前发布的整份冻结体在解析期即被裁到 runner 段（C01/C02），无需迁移；
  存量**草稿**在下次 PUT 时会被改写成 runner-only 体（`reused_draft=true`）。
- 同 scope 其它 runtime 模板（如 `runtime-config`）的**非 runner 段**行为不变（B04）。
- 新增错误码 `409 RUNNER_POLICY_SHADOWED`（前端可提示「发布被遮蔽/版本不属于该 Runtime」并读
  `details.layers` 排查）；正常路径不会触发。

## 5. 未做（留作后续，非本卡范围）

- 审查 MINOR-2（`POST /runner-policy/publish` 可发布非策略模板版本并记 `runner.policy.publish`
  审计）、MINOR-3（未知字段两套错误码）：语义/错误码一致性，未在本卡改动，避免扩大面。
- 全局模板发布时，已有 runtime 层模板的 Runtime 不会被 `publish_version` 标 pending（既有
  `highest_published_scope_rank` 语义）；生效值本身随 `config:effective`/`CONFIG_FETCH` 立即
  跟随（A05/A06），如需「主动推送」是独立的运维便利项。

## 6. 产物

- 探针与证据：`docs/evidence/ui12_runner_policy/r1_fix/`
  （`probe_major_r1.py`、`probe_major_r1.log`、`pytest_ui12_r1_tail.log`、
  `pytest_wt_full_tail.log`、`pytest_main_tree_tail.log`、`pytest_head_baseline_r3_tail.log`、
  `openapi_drift.log`）
- 改动文件：
  - `shared/protocols/runner_policy.py`（`POLICY_TEMPLATE_NAME` 上移为 shared 常量）
  - `shared/protocols/config_merge.py`（`ConfigLayer.precedence` + `POLICY_LAYER_PRECEDENCE`）
  - `console/services/config_service.py`（`is_policy_template` / `template_layer_precedence` /
    `_layer_body`，三处构层带 precedence）
  - `console/services/runner_policy_service.py`（runner-only 版本体 + 发布前预演/409）
  - `console/api/routes/runner_policy.py`（发布前调用预演校验）
  - `tests/test_ui12_runner_policy.py`（1 例更新 + 4 例新增）
