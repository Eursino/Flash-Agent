# FA-03 等价 L4 execution_profile 全链交付记录

- 日期：2026-12-13
- 任务：`t_7a48ff3f`
- 分支：`v1.4/fa03-equiv-l4`
- 基线：`d985719`（FA-04 已合入）
- 实现提交：`2a24d80`（Console）、`f3c65c7`（Runtime）、`f51ac12`（capability/T02/契约）、`a21c2d3`（Profile 版本校验）、`8f799ed`（仅 L4 允许 execution_profile）、`332f100`（引擎回退/工具发现失败显式拒绝）、`45172ed`（探针直接执行 sys.path 引导）

## 交付项

1. **execution_profile 全链**
   - `TestCreate` 新增 `runtime_equivalent` / `explicit`；省略字段保持旧请求形状与旧行为。
   - Console 以 `test_execution_profile` capability 拒绝旧 Runtime；创建与下发各校验一次，缺能力显式失败且不下发命令。
   - `runtime_equivalent` 固定 Runtime 当前已应用发布版本，校验 `config_version_id/config_sha256/profile_id/profile_digest/profile_version`；plane 下发存储快照而非实时指针。
   - Runtime 经 `conversation_builder.build_conversation` 装配生效配置、Profile、原生 `ToolSpec`、合成历史、Provider 适配参数与有效预算。
2. **隔离与安全**
   - 只读请求提供的合成历史；`test_session_id` 必须为 `test:` 前缀；不读写生产 Session。
   - 工具目录发现与生产/企微同源，但执行统一走 `ReplayToolExecutor`：默认 mock，可注入脱敏回放；不调用 MCP 业务工具、本地执行器或生产 ERP。
   - 原生 `ToolSpec` 全程保留 `read_only_evidence/idempotency_fields/dedupe/server/risk_level`，不退化为 Schema 字典。
3. **explicit / 预置保留**
   - explicit 保持调用者工具、参数与提示词；零工具返回 `zero_tool_reason=model_only` 与“本次仅测模型回复”。
   - 预置用例仍走 `case_runner` 固定场景/断言，新增 `model_source=fixture`；普通真实 Provider 调用为 `runtime`。
4. **差异与逐轮证据**
   - 结果新增实际 Profile、配置快照、可见工具、有效预算、请求差异、零工具标记与 `conversation.request_rounds`。
   - 逐轮记录仅含工具名、角色、生成参数、适配结果、预算与 call-id 占位；不含消息正文、凭据或真实 call id。
5. **契约与前端镜像**
   - OpenAPI 四副本 MD5 均为 `724f75dd4151b79c39a462e064b8e5e0`。
   - 前端生成类型、`TestResult` 镜像与三处契约哈希标记同步；前端提交 `9c6c50a`。

## 验证

- T02 独立探针：`scripts/probes/fa03_equivalence_probe.py` **1 passed**。企微与等价 L4 首轮 Profile hash/chars、角色、模型/生成参数、工具名、tool_choice、有效预算一致；L4 回放业务调用 0，生产历史字节不变。
- T03 数据面：显式零工具 → `visible_tools=[]`、`zero_tool_reason=model_only`、差异标记就位；技术 `passed` 语义不变。
- FA-02 等价 harness 归档重放：`request_diff_count=0`；`result_diff_count=6` 已逐字段对照 FA-04 `change.diff` 归因，全部为显式零预算与原始结束原因字段的合法变更，无 FA-03 回归。详见 `docs/evidence/v14_fa03_equiv_l4/fa02_replay_attribution.md`。
- 聚焦回归（FA-03、FA-01、FA-02、FA-04、Console/控制面/预置/策略）：**214 passed**。
- 契约护栏：**6 passed**。
- 前端：`npm run typecheck` 通过；契约/对齐测试 **52 passed**。
- 静态：15 个 Python 文件编译通过，0 超长行；`git diff --check` 通过。
- 首轮 PG 矩阵：**2853 passed / 1 failed / 8 skipped**；唯一失败为 `tests/test_script_entrypoints.py::test_all_scripts_insert_repo_root_before_project_imports`，指出 FA-03 探针缺少 `sys.path` 引导。已在 `45172ed` 修复，静态护栏 + T02/T03 探针定向复验 **2 passed**；首轮原始证据保留为 `postgres_matrix_attempt1.*`。
- 全量 PG 矩阵（HEAD `45172ed`）：**2854 passed / 0 failed / 8 skipped**（2862 collected，22:47）；JUnit 权威计数见 `docs/evidence/v14_fa03_equiv_l4/postgres_matrix_summary.json`。8 个 skip 均为既有环境限制（7 个 pg_dump/pg_restore 客户端不可用，1 个 64 位符号位探针不适用）。
- 凭据真实值扫描：**2093 个文件 / 3 个 PASSWORD 真值 / 0 命中**，结果见 `docs/evidence/v14_fa03_equiv_l4/credential_scan.json`。

## 边界

- 未引入 FA-05 业务判分/`task_status`，未引入 FA-06 事件流。
- Dry Run 现有语义不变；等价 L4 的 replay-only 执行是独立安全边界，不继承 Dry Run 的只读真实执行语义。
- 本卡未连接真实模型、企微、ERP 或生产 Console；宿主机项目容器 0。
