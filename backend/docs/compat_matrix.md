# nanobot 上游兼容性矩阵（BL-02）

| 项目 | 值 |
|---|---|
| 上游仓库 | https://github.com/HKUDS/nanobot |
| 锁定 Commit | `607de63fb417fb6cb51f4fb010243356b50e3f50` |
| 审计方式 | 只读源码审计（未修改 upstream/nanobot 任何文件） |
| 审计路径 | `/opt/data/projects/flash-agent/upstream/nanobot` |
| 审计时间（UTC） | 2026-11-19 |
| 审计人 | backend_dev |
| 关联需求 | FR-001~FR-010、§10.1、§12 |
| 结论 | **可复用**：AgentRunner/AgentRunSpec/AgentHook/Provider 均提供了足够的注入点，无需修改上游即可实现 FlashAgent 的预算控制、执行模式与观测。需 2 处隔离层适配（见 §9 风险 R-1、R-2）。 |

---

## 1. 上层构造入口（构造 Runner 的三条路径）

| 入口 | 位置 | 说明 | FlashAgent 采用 |
|---|---|---|---|
| `AgentLoop.__init__` | `nanobot/agent/loop.py:279` | 组装 Bus、Provider、SessionManager、ToolRegistry、Hooks，内部创建 `AgentRunner()`（`loop.py:391`） | 仅作为「完整 Gateway」参考；FlashAgent Runtime 不启动完整 Gateway |
| `AgentLoop.from_config` | `nanobot/agent/loop.py:457` | 配置驱动的工厂，读取 `ToolsConfig`/`NetworkConfig`/模型预设 | 不使用（配置源是 FlashAgent Console 下发的版本化配置） |
| `AgentLoop._run_agent_loop` | `nanobot/agent/loop.py:1146` | 单轮执行入口；构造 `AgentRunSpec` 后调用 `self.runner.run(spec)`（`loop.py:1287`） | **主集成点（native 模式）** |
| `AgentRunner().run(spec)` | `nanobot/agent/runner.py:300` | 最底层、无产品层耦合的执行入口 | **直接使用（native 模式的落地实现）** |
| `AgentLoop.submit_cron_turn` / `submit_local_trigger_turn` | `loop.py:710` / `loop.py:713` | 定时/触发型 turn | 不使用 |

**关键结论**：`AgentRunner.run(AgentRunSpec)` 不依赖 `AgentLoop`，也不依赖 `MessageBus`。FlashAgent 可以在「无 Gateway」的情况下直接驱动 Runner —— 这是 native 回退路径成立的基础。

---

## 2. 消息生命周期

```
InboundMessage(bus/events.py:28)
  channel, sender_id, chat_id, content, media, metadata,
  session_key_override, input_role, session_generation
  → session_key = f"{channel}:{chat_id}"（可被 override）
        ↓  AgentLoop.run() 循环 consume_inbound（loop.py:1383）
  _dispatch_inbound(msg)（loop.py:1427）
        ↓
  _persist_user_message_early（loop.py:726）  ← 先落盘用户消息，防崩溃丢输入
        ↓
  _build_transcript_input(ctx)（loop.py:777）→ TranscriptInput
        ↓
  _run_agent_loop(...)（loop.py:1146）
        ↓  ContextBuilder.build_transcript → messages: list[dict]
        ↓  AgentRunner.run(spec) → _run_core（runner.py:400）
        ↓
  [ model request → tool 执行 → 回填 → 下一轮 ] × max_iterations
        ↓
  AgentRunResult(runner.py:146)
        ↓
  session.add_message / provider_state / summary_checkpoint 落盘
        ↓
  OutboundMessage(bus/events.py:57) → publish_outbound → BaseChannel.send()
```

要点：

- `InboundMessage.is_user_input`（`events.py:49`）区分 `system` channel 消息，FlashAgent 的企微/Web 入口必须设置正确的 `channel`。
- 用户消息**先落盘**（`loop.py:726`），这是 Runtime 崩溃恢复的前提；FlashAgent flash 路径需要等价行为，否则 M2 的"重启后 Session 保留"验收会失败。
- 模型侧消息统一为 OpenAI Chat 风格 `list[dict[str, Any]]`（`role`/`content`/`tool_calls`/`tool_call_id`），flash 实现必须输出同一形状才能与 Session 存储互通。

---

## 3. Hook 体系（`nanobot/agent/hook.py`）

| Hook | 位置 | 触发时机 |
|---|---|---|
| `AgentHook.before_run / after_run / on_error / on_finally` | `hook.py:83-92` | 整个 run 的生命周期（`runner.py:314,335,321,358`） |
| `before_model_request` | `hook.py:95` | 每次模型请求前（`runner.py:1002`） |
| `before_iteration / after_iteration` | `hook.py:99,166` | 每轮循环 |
| `on_stream / on_stream_end(resuming)` | `hook.py:102,105` | 流式增量与分段结束 |
| `on_provider_tool_event` | `hook.py:108` | Provider 解析出的工具调用事件 |
| `before_execute_tools / before_execute_tool / after_execute_tool / on_execute_tool_error` | `hook.py:123-145` | 工具批次与单工具执行 |
| `emit_reasoning / emit_reasoning_end` | `hook.py:155,158` | 推理内容流 |
| `finalize_content` | `hook.py:169` | 最终内容改写 |
| `wants_streaming()` | `hook.py:73` | 是否要求流式（Runner 据此选择 `chat_stream_with_retry`） |
| `CompositeHook` | `hook.py:176` | 多 Hook 合并，`_for_each_hook_safe` 保证单个 Hook 异常不打断主流程 |

**FlashAgent 用法（native 模式）**：

- `TraceHook`（A-07）：`before_model_request` 记请求时刻；`on_stream` 首次回调记 TTFT；`on_stream` 中首个「非推理」可见内容记 TTFV；`after_run` 落总耗时。
- `ToolGuardHook`：`before_execute_tool` 做 ToolSelector 二次校验（防止模型幻觉调用未授权工具 —— 即使 Schema 未下发也要拦，见 FR-010）。
- `BudgetHook`：`before_model_request` 检查预算（**仅作二次防线**，真实计数在 Provider 边界，见 §5）。

`AgentHook.__init__(reraise: bool = False)`：默认吞掉 Hook 内部异常，FlashAgent 的 Hook 不得依赖异常传播。

---

## 4. `AgentRunSpec` 字段全表（`runner.py:116-142`）

| 字段 | 类型 | 默认 | 说明 / FlashAgent 处理 |
|---|---|---|---|
| `initial_messages` | `list[dict] \| None` | 必填（二选一） | 与 `transcript_input` 互斥（`runner.py:380`） |
| `tools` | `ToolRegistry` | 必填 | 工具注册表；**空 Registry = 无工具 Schema**，用于 `direct` |
| `runtime` | `LLMRuntime` | 必填 | `utils/llm_runtime.py:14`，frozen dataclass，封装 provider+model+generation+context window |
| `max_iterations` | `int` | 必填 | 模型轮次上限；FlashAgent 的 `max_model_calls` 更严格，需同时约束 |
| `max_tool_result_chars` | `int` | 必填 | 工具结果截断 |
| `transcript_input` / `transcript_builder` | 可选 | None | 与 `initial_messages` 二选一 |
| `hook` | `AgentHook \| None` | None | 见 §3 |
| `error_message` / `max_iterations_message` | `str \| None` | 默认英文 | FlashAgent 需注入中文结构化文案 |
| `concurrent_tools` | `bool` | False | 并发执行同批工具；FlashAgent 默认 False（保持顺序确定性） |
| `workspace` | `Path \| None` | None | 工具工作目录 |
| `session_key` | `str \| None` | None | 用于 usage source 归属 |
| `provider_retry_mode` | `str` | `"standard"` | `standard`=最多 4 次（`_CHAT_RETRY_DELAYS=(1,2,4)`）；`persistent`=无限重试直到相同错误 10 次（`base.py:386-387`）**必须显式设为 standard** |
| `checkpoint_callback` | `Callable[[AgentCheckpoint], Awaitable]` | None | 恢复边界回调，`phase ∈ {model_input, awaiting_tools, tools_completed, final_response}`（`runner.py:73-87`） |
| `consolidate_history` | `HistoryConsolidator` | **必填（否则 ValueError）** | 上下文压缩；native 模式必须传入 |
| `consolidate_provider_compaction` | 可选 | None | Provider 原生压缩 |
| `injection_callback` / `terminal_injection_callback` | 回调 | None | 运行中插入用户消息 |
| `continuation_callback` | 回调 | None | 执行策略续跑 |
| `finalize_on_max_iterations` | `bool` | **True** | 达到 max_iterations 时再发一次「收尾请求」→ **额外 1 次模型调用**，破坏 FR-002 严格计数，FlashAgent native 模式必须置 `False` |
| `provider_state` | `ProviderConversationState \| None` | None | 跨轮会话状态（Responses API 类 Provider） |
| `llm_usage_source` | `LLMUsageSource \| None` | None | usage 归属 |
| `events` | `EventSink` | `NO_EVENTS` | `ModelRequestEvent` 等事件流；可用于 `model_calls` 计数 |

### `AgentRunResult` 字段（`runner.py:146-165`）

`final_content`, `messages`, `tools_used`, `usage`, `round_usages`, `stop_reason`, `error`, `failure_error_kind`, `tool_events`, `had_injections`, `pending_stream_content`, `provider_state`, `summary_checkpoint`, `provider_compaction_applied`。

- `stop_reason` 取值：`completed` / `max_iterations` / `error` / `cancelled`。**没有 `budget_exhausted`** → FlashAgent 必须在隔离层把 `max_iterations` + 预算计数映射为结构化 `incomplete/budget_exhausted`（FR-006）。
- `round_usages`：每个 runner 可见模型轮一条，恢复请求折叠进同一轮（`runner.py:153-155`）。**不能直接当 `model_calls` 用**。

---

## 5. Provider 层（`nanobot/providers/base.py`）

### 5.1 接口

```python
class LLMProvider(ABC):
    async def chat(self, messages, tools=None, model=None, max_tokens=4096,
                   temperature=0.7, reasoning_effort=None,
                   tool_choice=None) -> LLMResponse                  # base.py:742
    async def chat_stream(self, ...) -> LLMResponse                  # base.py:1088
    async def chat_stream_with_context(self, ...)                    # base.py:1140
    async def chat_stream_with_retry(..., retry_mode="standard",
                                     on_retry_wait=None)             # base.py:1234
    async def chat_with_retry(..., retry_mode="standard")            # base.py:1302
    def set_llm_call_observer(self, observer: LLMCallObserver|None)  # base.py:477
```

`LLMResponse`（`base.py:316`）关键字段：`content`, `tool_calls: list[ToolCallRequest]`, `finish_reason`, `usage`, `generation_ms`, `ttft_ms`, `error_status_code/error_kind/error_type/error_code`, `provider_state`。

`LLMResponse.should_execute_tools`（`base.py:371`）：仅当 `has_tool_calls` 且 `finish_reason ∈ {tool_calls, function_call, stop}` 才执行工具 —— 这天然阻断 `refusal`/`content_filter` 场景的注入调用。

### 5.2 重试语义（对 FR-002 至关重要）

- 重试发生在 `_run_with_retry`（`base.py:1596`）内部：**一次 `chat_stream_with_retry()` 可能产生多次真实 HTTP 请求**（最多 4 次，`_CHAT_RETRY_DELAYS=(1,2,4)`）。
- 流式场景下，若已输出内容后超时，会走 `on_stream_recover` → **重建流并重发请求**（`base.py:1645-1660`）。
- 因此：**在 `chat_stream_with_retry` 外层计数会漏计重试与流重建**（违反 FR-002 / §10.1「model_calls 包含重试/恢复，采集于 Provider 请求边界」）。

### 5.3 正确计数点

`_observe_llm_call`（`base.py:528`）/ `_observe_llm_call_async`（`base.py:548`）在**每一次真实请求返回后**调用一次，回调 `LLMCallRecord`（`nanobot/llm_usage/models.py:10`：`started_at_ms/duration_ms/provider/model/source/stream/finish_reason/usage/error_*`）。重试与流重建各计一次。

**FlashAgent 决策**：
- flash 模式：`StrictModelBudget` 由 flash runner 自身在「每次 `provider.chat()` 调用前」原子扣减（flash runner 自己实现循环，不存在隐藏重试），并对重试显式建模 → 计数与真实请求 1:1。
- native 模式：`CountingProvider` 包装器 + `set_llm_call_observer`，以观察者计数为准（pre-charge 时用 `reserve()`，观察者返回后 `commit()`），保证「不能隐式越界」。
- 两者共用同一 `StrictModelBudget` 接口，预算耗尽抛 `BudgetExhaustedError`，由隔离层转成 `stop_reason=budget_exhausted`。

---

## 6. Streaming

- Provider 层：`chat_stream(..., on_content_delta, on_thinking_delta, on_tool_call_delta, on_stream_recover)`（`base.py:1088`）。
- Runner 层：仅当 `hook.wants_streaming()` 为真时走流式（`runner.py:474, 1051`）；`_invoke_model` 固定调用 `chat_stream_with_retry`（`runner.py:1005`），**非流式也走该入口**，因此对 `chat()` 的 patch 不会生效。
- `LLMResponse.ttft_ms` 由 Provider 本地测量（`base.py:322-327`，首个 streamed reasoning/content delta），`generation_ms` 不含 TTFT 与重试间隔。
- **TTFV 上游没有定义**：必须由 FlashAgent Hook 在 `on_stream` 中判断「首个非 reasoning 的可见内容」得出（FR-008）。
- `pending_stream_content`（`runner.py:161`）：未通过流下发的尾部内容，`loop.py` 在 `max_iterations` 时会补发 `StreamDeltaEvent`+`StreamEndEvent`。

---

## 7. Recovery（崩溃/中断恢复）

| 机制 | 位置 | 语义 |
|---|---|---|
| `AgentCheckpoint` + `checkpoint_callback` | `runner.py:73-90`, `runner.py:1527` | 在 4 个恢复边界回调；`phase` 表示「模型输入已就绪 / 等待工具 / 工具完成 / 最终响应」 |
| `Session.checkpoint` 落盘 | `loop.py:1125 _checkpoint_turn` | 写入 Session 的 `runtime_checkpoint` |
| 存储表 `checkpoints` | `session/sqlite_store.py:76` | 独立于 messages 表，便于重放 |
| `_MAX_EMPTY_RETRIES = 2` | `runner.py:99` | 空响应内部重试（**额外模型调用**） |
| `_MAX_LENGTH_RECOVERIES = 3` | `runner.py:100` | 截断续写恢复（**额外模型调用**） |
| `_try_finalize_after_max_iterations` | `runner.py:1336` | 超轮次后再发一次收尾请求 |
| `provider_state` 持久化 | `loop.py:1345` | Responses/native compaction 续跑状态 |

**FlashAgent 影响**：

1. native 模式下的空响应重试/长度恢复/收尾请求都会增加真实请求数，必须计入 `max_model_calls`，或通过 `finalize_on_max_iterations=False` + Hook 拦截禁用（FlashAgent 选择禁用并显式建模）。
2. FR-007 要求「恢复预算独立、Fast 默认 0」：native 模式通过 `AgentRunSpec.error_message` 与 hook 无法完全约束内部恢复 → **默认生产路径使用 flash runner**，native 仅作对照/回退，并在 runner 结果中标注 `recovery_calls`。

---

## 8. Session 存储格式

- 存储实现：`SqliteSessionStore`（`nanobot/session/sqlite_store.py`），目录 `SessionLocation`（`session/location.py`），文件名 stem 为 base64url 编码的 session key（`manager.py:459 safe_key`）。
- PRAGMA：`journal_mode=WAL`（`sqlite_store.py:287`）、`synchronous=FULL`（`:228`）、`foreign_keys=ON`（`:227`）、`user_version` 版本化迁移（`:156, :297`）。
- 表结构（`sqlite_store.py:64-130`）：`storage_meta(key,value)`、`sessions(key,created_at,updated_at,metadata,...)`、`messages(...)`、`checkpoints(...)`、`pending_inputs(...)`、`history_heads/turns/entries`、`session_archives`。
- 会话消息形状：OpenAI Chat dict（`role/content/tool_calls/tool_call_id`），另含内部元数据键 `HIDDEN_HISTORY_META`、`_meta.response_input_ids`、`_meta.input_id`。
- `sessions.metadata` 为 JSON：`session_type`、`parent_session_key`、`subagent_task.origin_turn_id`、模型选择（`SESSION_MODEL_KEYS`）。

**对 FlashAgent 的影响**：

- FlashAgent Console 的 25 张 `fa_` 表与 Runtime 的 Session 存储是**两套独立库**（Console 管配置/审计；Runtime 管会话/checkpoint）。两者都用 SQLite+WAL，但**不可混用同一个 DB 文件**（写入者必须单一：需求 §8.1）。
- flash runner 必须复用**同一消息形状**，否则 native/flash 切换会破坏 Session 连续性（FR-001 验收：相同 Session 可回退）。
- 迁移/升级：`user_version` 由上游管理；FlashAgent 不修改上游 Session schema，只在 Runtime 本地挂载卷 `/data` 下保留。

---

## 9. 扩展点与风险

### 9.1 可用扩展点（无需改上游）

| 扩展点 | 用途 |
|---|---|
| `AgentRunner` 子类覆盖 `_invoke_model` / `_request_no_tools` | native 模式下插入预算计数与 tool_choice 控制 |
| `AgentHook` 全生命周期 | Trace、ToolGuard、审计、取消 |
| `set_llm_call_observer` | 真实请求计数（含重试/重建） |
| `ToolRegistry.register/unregister/get_definitions`（`tools/registry.py:40,45,96`） | ToolSelector 过滤后的 Schema 下发 |
| `Tool` 抽象（`tools/base.py:75`：`name/description/parameters/read_only`） | Mock MCP 工具与风险分级 |
| `LLMProvider` 子类 | OpenAI 兼容 Mock Provider |

### 9.2 风险清单

| ID | 风险 | 影响 | 处置 |
|---|---|---|---|
| R-1 | `chat_stream_with_retry` 内部隐藏重试/流重建，外层计数漏计 | 违反 FR-002 | flash 自实现循环；native 用 `set_llm_call_observer` 计数（§5.3） |
| R-2 | `AgentRunSpec.finalize_on_max_iterations=True` 默认会多发一次请求 | 超预算 | native 模式强制 `False`；flash 模式预算耗尽直接返回 `incomplete` |
| R-3 | `consolidate_history` 为必填，缺失即 `ValueError` | native 模式构造失败 | 隔离层提供 no-op consolidator |
| R-4 | 空响应重试(2)/长度恢复(3) 均为额外模型调用且不可配置 | 计数不可控 | 生产默认 flash；native 标注 `recovery_calls` |
| R-5 | `provider_retry_mode="persistent"` 可无限重试 | 请求风暴 | 强制 `standard` |
| R-6 | 上游依赖面极大（40+ 包，含 torch 无关但含 sigstore/lxml 等） | Runtime 镜像膨胀/构建慢 | 隔离层**惰性导入**；仅 native 模式需要完整依赖；flash 模式零上游依赖 |
| R-7 | `stop_reason` 无 `budget_exhausted` | FR-006 无法直接满足 | 隔离层定义 `TerminationState` 映射 |
| R-8 | 上游 Session schema 由 `user_version` 自管 | 升级冲突 | 不修改上游 Session schema；FlashAgent 只读接入 |
| R-9 | `LLMResponse.ttft_ms` 仅本地测量，部分 Provider 为 None | 指标缺失 | Trace 以 Hook 时间戳为准，Provider 值为补充 |
| R-10 | 上游 Rapid 迭代（0.4.1），内部 API 可能变化 | 升级破坏 | 锁定 Commit + 兼容回归清单（§10） |

### 9.3 需要登记到 `upstream/UPSTREAM.md` 的补丁

**当前：0 个补丁**。所有需求均通过 RunnerFactory 隔离层/Hook/Provider 包装实现，未修改上游任何文件。

若未来必须引入补丁，登记模板：

| 序号 | 补丁描述 | 文件 | 原因 | 兼容性回归 | 日期 |
|---|---|---|---|---|---|
| — | — | — | — | — | — |

---

## 10. 兼容性回归清单（升级 Commit 时必跑）

1. `AgentRunner.run(AgentRunSpec(...))` 最小用例：单轮无工具 → `stop_reason=completed`。
2. `AgentRunSpec` 字段集与本文件 §4 一致（新增字段需评估）。
3. `AgentHook` 方法签名一致（`on_stream_end` 的 `resuming` 关键字）。
4. `LLMProvider.chat/chat_stream*` 签名与 `set_llm_call_observer` 存在。
5. `AgentRunResult.stop_reason` 取值集合。
6. `ToolRegistry.get_definitions()` 输出 OpenAI 工具格式。
7. Session SQLite `user_version` 与表结构。
8. 窗口：`direct=1 次调用`、`fast_tool≤2 次`、`超预算→budget_exhausted`、`native 可回退` 四组 FlashAgent 单测全绿。

---

## 11. 本阶段实现落点

| 需求 | 实现位置 |
|---|---|
| FR-001 RunnerFactory native/flash | `runtime/runner_factory.py`、`runtime/compat/nanobot_adapter.py` |
| FR-002/007 StrictModelBudget | `runtime/budget.py` |
| FR-004/005/006 执行模式与终止状态 | `runtime/modes.py`、`runtime/flash_runner.py`、`runtime/types.py` |
| FR-010 ToolSelector | `runtime/tool_selector.py` |
| FR-008 Trace 指标 | `runtime/trace.py` |
