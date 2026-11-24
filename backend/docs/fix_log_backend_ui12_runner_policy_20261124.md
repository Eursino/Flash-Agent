# 修复日志 · UI-12 Runner 策略 API 族（M-09 缺口补齐）

- 卡号：`t_cc9d0ad1`（后端）
- 日期：2026-11-24
- 工作目录：`/opt/data/projects/flash-agent/backend/flash-agent-backend`
- 基线 HEAD：`5afcaa5`
- 本地 commit（**未 push**）：`430b30c`（shared/runtime 单一事实源）、`c17a4ae`（console API 族 + 契约 + 测试）

## 1. 问题

人类实测 Runner 策略页（UI-12）显示「后端能力未就绪（M-09）」：后端既没有 `/runner-policy`
端点，配置中心的模板/版本表单也不是「模式 + 预算 + 工具批次 + 超时」这套策略语义。
UI-12 是已确认需求（需求 §6.4 字段与校验、§4.2 建议起始策略、§6.3 ``config source``
可视化），本批把缺的 API 族补齐。

## 2. 设计口径（lead 定：单一事实源 = 配置管线）

runner 策略**不是**新配置体系，它就是生效配置 `body["runner"]` 的一段
（`mode` / `max_model_calls` / `max_tool_rounds` / `max_visible_tools` /
`timeout_seconds`），由 `config_service` 三级继承（global → runtime_group → runtime）
解析下发。`/runner-policy` 只是面向 UI-12 的便捷门面：

| 端点 | 行为 | 底层复用 |
|---|---|---|
| `GET /api/v1/runner-policy?runtime_id=` | 生效策略 + 全局默认 + 逐字段来源 + §4.2 预设 + §6.4 边界 + 草稿/已发布版本 | `config_service.effective_config()` / `runtime_layers()` |
| `PUT /api/v1/runner-policy` | 写该 Runtime 作用域的 `runner-policy` 模板**草稿版本** | `config_service.create_template/create_version/update_version` |
| `POST /api/v1/runner-policy/publish` | validate → publish | `config_service.validate_version` + `publish_version` |
| `POST /api/v1/runner-policy/test` | 候选策略试跑（L4 / 隔离会话） | `test_service.create_test_run` + 控制面 `TEST_REQUEST` |

写侧语义：

- **其余段继承当前生效**：草稿体 = 当前生效配置（去掉运行期资源段 `channels`）+ 合并后的
  `runner` 段。`channels` 由资源表按归属动态下发（DEF-008），写进配置体只会过期，故剔除；
- **部分更新**：合并基准是「当前草稿」（存在时）否则「当前生效策略」，避免「保存草稿 →
  再改一个字段」把上一次改动悄悄退回；
- **模式切换补齐预算**：提交 `mode` 且与基准模式不同、又没提交预算字段时，预算取该模式
  的建议预设（§4.2）。否则「fast_tool 2/1 切 direct」必然越界（direct 恰好一次、0 工具
  批次）。补齐结果原样回显在 `data.runner`，不是静默行为；
- **草稿原地更新**：已有 `draft` → 原地更新（`If-Match: *`，同一 Runtime 的策略表单是
  单一编辑器），内容无变化则不写库、不造新版本；最新版本已是 `validated`/`published`
  → 新建草稿（已校验/已下发版本不允许原地改写）。

## 3. 校验规则（`shared/protocols/runner_policy.py`，写入侧与运行期同源）

| 规则 | 错误码 |
|---|---|
| `mode` ∈ {direct, fast_tool, complex} | `INVALID_MODE` |
| `max_model_calls` 1~20（20 = 组织上限，需求 §6.4） | `OUT_OF_RANGE` / `ORG_LIMIT_EXCEEDED` |
| `max_tool_rounds` 0~10，且 **direct 必须 0** | `OUT_OF_RANGE` / `DIRECT_REQUIRES_ZERO_TOOL_ROUNDS` |
| `max_visible_tools` 0~50 | `OUT_OF_RANGE` |
| `timeout_seconds` 1~600 | `OUT_OF_RANGE` |
| 不超过该模式**运行期硬上限**（direct 1/0、fast_tool 2/1、complex 16/8） | `MODE_CEILING_EXCEEDED` |
| 未知字段 | pydantic `extra="forbid"` → `400 VALIDATION_ERROR`（service 侧亦拒绝 `UNKNOWN_FIELD`） |

硬上限不是「多此一举」：运行期 `ModePolicy.clamp()` 会把配置夹到上限内，写入侧若放行
越界值，UI 显示 5 次、设备只跑 1 次 —— 那就是「假装生效」。故 `runtime/modes.py` 的
`HARD_LIMITS` 改为直接取 `shared.protocols.runner_policy.MODE_LIMITS`，只此一份。

组织上限：当前无独立组织策略表，需求 §6.4 给出的 20 即组织硬上限，集中在
`ORG_MAX_MODEL_CALLS`，以后接入真实组织策略时只改一处。

## 4. `max_visible_tools` 是真生效字段（不是装饰）

- `RUNTIME_CONFIG_SCHEMA` runner 段新增可选 `max_visible_tools`（0~50），公司默认 16；
- `runtime/service.py`（生产执行）与 `runtime/test_executor.py`（L4 测试）的
  `ToolSelector(max_tools=...)` 改为读配置值（0 = 不向模型暴露任何工具），不再硬编码 16；
- 测试执行器接受候选策略覆盖：只覆盖 `RUNNER_POLICY_FIELDS`，`engine` / 恢复预算等仍取
  生效配置 —— 测试不能成为绕过下发链路改引擎的后门。

## 5. 测试端点

`POST /api/v1/runner-policy/test`：`tests:write` + Runtime 作用域 + `Idempotency-Key`
（与 `POST /runtimes/{id}/tests` 同口径）。创建 L4 `agent_e2e` TestRun，`test_session_id`
= `test:<runtime>:<run_id>`（与生产 session 隔离，TEST-001）；候选策略**已解析的完整 5 字段**
随 `TEST_REQUEST` 下发，回显给 UI 的策略与实际下发/执行的是同一份；策略 `timeout_seconds`
超过测试中心 300s 上限时取 300 并如实回显 `timeout_seconds`。幂等重放返回 200 + 既有任务，
不重复下发、不重复写审计。

## 6. 契约与测试

- `scripts/export_openapi.py --output ../../docs/contracts/openapi.json --repo-output docs/contracts/openapi.json`
  → **83 → 86 paths**，两副本 sha256 一致（`83954c0c…4f60f`，347,272 B）：
  `/api/v1/runner-policy`（GET/PUT）、`/api/v1/runner-policy/publish`、
  `/api/v1/runner-policy/test`；
- 新增 `tests/test_ui12_runner_policy.py`（**29 例**）：生效值/全局默认/预设/边界、
  RBAC（viewer 403、config_editor 可写不可发布）、CSRF、审计（draft/publish/test，
  含失败审计显式提交）、部分更新与模式切换补齐、幂等重放、发布生效后由
  `config:effective` 同源复核、草稿被篡改后发布被 validate 管线拦住、测试隔离与
  超时夹取、`MODE_LIMITS` 与 `runtime.modes.HARD_LIMITS` 同源、`max_visible_tools`
  在运行期真正决定工具是否进模型输入；
- 全量 pytest（一次）：
  `.venv/bin/python -m pytest -o addopts="" --junitxml=/tmp/full_ui12.xml -q > /tmp/full_ui12.log 2>&1`
  → **693 passed, 1 skipped** in 220.73s（基线 659 通过，+29 新用例、其余回归无破坏）。

## 7. 已知边界（如实记录）

1. 本批不新增组织策略表：`max_model_calls` 的组织上限取需求 §6.4 的 20；
2. `/runner-policy/publish` 的作用域判定沿用既有 `configs.py` 的口径（`configs:publish`
   + `(template.scope_type, template.scope_id)`），未扩展为三级 scope chain —— 与既有
   发布端点保持一致，避免同一动作用两套授权；
3. UI-12 之外的 runner 字段（`engine`、`max_recovery_calls`、`finalize_on_exhaustion`）
   仍走配置中心原表单，本门面不接管，也不在预设里臆造取值（§4.2 明文之外的字段一律不填）。

## 8. 真实 HTTP 冒烟（真实 uvicorn + 真实 SQLite + 真实 RBAC/CSRF）

`bash /opt/data/profiles/backend_dev/cache/scratch/ui12_smoke.sh`（脚本会迁移 + bootstrap +
起 uvicorn:18080，跑完即 kill）→ **SMOKE OK**，记录见
`docs/evidence/ui12_runner_policy/real_uvicorn_smoke.log`，逐项：

1. `GET /runner-policy` → effective = 公司默认 fast_tool 2/1/16/60，`sources.mode=global`；
2. `PUT`（complex 6/4/12/90）→ 草稿 v1，`effective` 仍 fast_tool（草稿未下发）；
3. `PUT`（direct + max_tool_rounds=1）→ 真实 **400 `RUNNER_POLICY_INVALID`**
   （`MODE_CEILING_EXCEEDED` + `DIRECT_REQUIRES_ZERO_TOOL_ROUNDS` 两条 issue）；
4. `POST /runner-policy/test` → **202**，`agent_e2e` queued，
   `test_session_id=test:<runtime>:<run_id>`，回显策略 = 下发的候选策略，timeout 90；
5. `POST /runner-policy/publish` → published，`affected_runtime_ids=[runtime]`，
   `effective_runner` 立即变 complex；
6. `GET /runtimes/{id}/config:effective` → runner 段与策略完全一致（单一事实源）；
7. 发布后 `GET /runner-policy` → `sources.mode` 指向 `runner-policy` 模板 v1（runtime 层）；
8. 审计表：`runner.policy.draft` / `.test` / `.publish` 各 1 条 success。

## 9. 证据

- `docs/evidence/ui12_runner_policy/full_pytest.log` / `full_pytest.xml`（全量测试输出与
  JUnit 计数：693 passed / 1 skipped / 220.73s）
- `docs/evidence/ui12_runner_policy/module_pytest.log`（本模块 29 例）
- `docs/evidence/ui12_runner_policy/related_pytest.log`（配置中心/契约同步/运行期等 101 例）
- `docs/evidence/ui12_runner_policy/real_uvicorn_smoke.log`（真实 HTTP 冒烟，SMOKE OK）
- `docs/contracts/openapi.json` 与项目级 `docs/contracts/openapi.json` 同 sha256
  （`83954c0cb9ffca8ca5563ba4e63c36fc2236408e4e7d6784a0002f7f8e14f60f`）
