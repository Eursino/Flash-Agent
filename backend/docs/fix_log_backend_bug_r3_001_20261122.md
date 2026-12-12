# BUG-R3-001 修复日志：Provider 故障审批误报 executed（通道 runner 吞错）

- **任务**：`t_ba353ed9`（backend_dev，收尾接力卡；主体由前序卡 `c05e19b`/`7bc2ddc`/`81fc818` 入库）
- **缺陷**：R3 快验 §B6 —— mock-llm 注入 `error_500` → 批准写审批：状态误报 `executed`，
  用户收不到任何回复（投递报 `MESSAGE_TEXT_REQUIRED`），再批准返回 `already_executed`，
  业务写**从未发生**且**无重试入口**（违反 WC-006「状态如实」）
- **仓库**：`backend/flash-agent-backend`（本地 commit，**未 push**）
- **部署影响**：未改 compose / 镜像 / 容器；运行时行为变化见 §2

---

## 1. 根因

`runtime/service.py::_channel_runner` 是 Runtime 注入给通道的 runner 回调，旧实现：

```python
async def _channel_runner(session_key: str, text: str) -> str:
    try:
        result = await _execute(request)
    except Exception as exc:
        return f"处理失败：{type(exc).__name__}"        # 故障当"成功回复"
    return str(result.get("final_content") or "")       # 只取正文，丢掉 succeeded/user_message/error
```

- Provider 500 时 `/v1/execute` 返回 `succeeded=false`、`final_content=None`、`user_message="模型服务暂时不可用，本次执行未完成。"`；
- runner 把它压成**空字符串**，回调契约（`Callable[..., str]`）**没有表达"失败"的通道**；
- `WeComChannel.approve()` 于是：`mark_executed()`（状态失真）→ 投递空串被 `send()`
  拒为 `MESSAGE_TEXT_REQUIRED` → `claim` 不释放 → 重试命中 `already_executed`。

即：**信息在 runner 边界被丢弃**，通道层无从判断真假成功。

## 2. 修复内容（4 处代码 + 1 处契约）

### 2.1 新增结果契约 `runtime/channels/runner_result.py`（`c05e19b`）

- `ChannelRunResult(reply, succeeded, user_message, error, state, stop_reason)`：
  - `notice`：成功取 `reply`，失败取 Runtime 的 `user_message`（空则用
    `DEFAULT_FAILURE_NOTICE`，**绝不返回空串**）；
  - `failure_code`：`RUNNER_<STOP_REASON|STATE|FAILED>`，只进日志/存储，不外泄 Provider 报文；
  - `from_execute_result()`：**唯一字段映射点**，把 `succeeded/user_message/error/state/stop_reason`
    一并带出（空回复即失败，不再被当成成功）；
- `normalize_runner_result()`：`ChannelRunResult` 原样、`Mapping` 走映射、
  `str/None` 视为成功（兼容既有字符串注入，行为向后兼容）。

### 2.2 `_channel_runner` 返回结构化结果（`runtime/service.py`）

- `/v1/execute` 的 `succeeded=false`（Provider 故障/超时/取消/空回复）→ 结构化失败；
- 异常分支同样如实失败（`succeeded=False` + 可读 `user_message`），不再把「处理失败：X」当成功回复。

### 2.3 通道层走失败路径（`runtime/channels/wecom.py`）

- `approve()`：`succeeded=false` → **复用 DEF-015 MAJOR-01 的失败路径**
  （`ApprovalStore.release()` 释放 claim + 派生状态 `failed`，可再次批准），
  `user_message` 作为故障提示 `reply/segments` 回给用户；
- `handle()`：入站普通消息同样不再把吞掉的故障报成 `replied`，改为
  `status=failed` + 故障提示分段；
- `RunnerCallback` 类型放宽为 `ChannelRunResult | str`（旧字符串注入仍可用）。

### 2.4 Manager 归一 + 稳定错误码（`runtime/channels/manager.py`）

- `RunnerCallback` **改为从 `wecom` 直接导入**（同源），杜绝"一处改契约、另一处忘改"的漂移；
- `approve()` 的 `executed|failed` 都投递回复（失败时投递的是故障提示）；
- 失败结果补稳定 `error_code`：`failed → APPROVAL_EXECUTION_FAILED`，`message` 带 Runtime 的
  `user_message`（"哪一步失败、能不能重试"）。

### 2.5 Console 映射 502 + 契约（`7bc2ddc`）

- `_APPROVE_HTTP_STATUS` 新增 `failed → 502`；`_APPROVE_FAILURE_CODES` 新增
  `failed → APPROVAL_EXECUTION_FAILED`；`_APPROVE_ERROR_STATUS` 显式映射 Runtime 的
  `APPROVAL_EXECUTION_FAILED → 502`；
- 502 文案附带 Runtime 如实 `user_message`，审计按 `failure` 留痕；审批列表 `status=failed`
  可见、可重试；`ChannelApproveOut` 描述同步；
- 重导出 `docs/contracts/openapi.json`（81 paths），项目/仓库两副本逐字节一致（§4.4）。

### 2.6 回归测试（`81fc818`，三层）

`tests/test_bug_r3_001_provider_failure.py`（338 行，7 个用例）+ Console
`tests/test_def015_approval_control_api.py::test_approve_provider_failure_is_502_failed_and_retryable`

- **契约层**：`from_execute_result` 保留失败字段；空回复（INCOMPLETE）判失败；字符串 runner 兼容；
- **通道层**：失败 → `failed` + `claimed=false` + 故障提示投递 + 落盘重载仍可重试；
  重试成功只执行一次；入站普通消息不再报 `replied`；
- **端到端**：真实 Runtime app + 真实 HTTP mock-llm，`error_500` → 批准 → `failed`
  （502 `APPROVAL_EXECUTION_FAILED`、故障提示真投递、模型只调 1 次）→ 切回 `auto` 重试 →
  `executed`（模型 2 次）→ 幂等重放 `already_executed`（仍 2 次）。

## 3. 提交清单（本地，未 push）

| commit | 内容 |
|---|---|
| `c05e19b` | 通道 runner 结构化结果，Provider 故障走 failed 可重试（4 files，+184/-9） |
| `7bc2ddc` | Console 502 `APPROVAL_EXECUTION_FAILED` 映射 + 契约重导出 |
| `81fc818` | 三层回归测试（425 行） |
| `d2db3b8` | 修复验证探针 `docs/evidence/bug_r3_001/probe_after_fix.py` |
| 本提交 | 修复日志 + 证据归档（探针 stdout / 变异 red-green / 全量 pytest / 契约核对） |

## 4. 验证证据（本卡全部亲跑，`docs/evidence/bug_r3_001/`）

### 4.1 端到端探针 `probe_after_fix.py` → 20/20 PASS（0 FAIL）

真实 `create_app`（真实 `_channel_runner` → `/v1/execute` → 真实 `OpenAICompatibleProvider`
→ 真实 HTTP `mock-llm`）+ 真实 `ChannelManager`/`WeComChannel`/`ApprovalStore` 落盘 + 真实 HTTP 出站。

关键断言（`probe_after_fix_stdout.txt`）：

- `ok=false` / `error_code=APPROVAL_EXECUTION_FAILED` / `status=failed`（**不是 executed**）；
- `item.executed=false`、存储 `executed=false`、`claimed=false`（领取权已释放）、`failed=true`；
- `reply` = Runtime `user_message`「模型服务暂时不可用，本次执行未完成。」，出站方**真收到**该文案；
- session 里**没有伪造的 assistant**（`roles == ["user"]`）；故障期间模型只调 1 次；
- Provider 恢复后重试 → `executed`、`executed=true` 且 `failed` 标记清除、模型调用 1→2（只多一次）；
- 再次批准 → `already_executed`，模型调用不再增加（成功执行只有一次）。

### 4.2 变异验证：还原 `_channel_runner` 吞错 → 红；还原修复 → 绿

变异体（仅改 `runtime/service.py::_channel_runner`，其余代码不动）：

```python
        except Exception as exc:                        # 旧行为
            return ChannelRunResult(reply=f"处理失败：{type(exc).__name__}")
        return ChannelRunResult(reply=str(result.get("final_content") or ""))
```

| 阶段 | 命令 | 结果 |
|---|---|---|
| 基线（修复态） | 定向 8 用例（三层 e2e + 通道 + 契约 + Console 502） | **8 passed** |
| 变异 | 同上 | **1 failed / 7 passed** ← `test_end_to_end_provider_500_approval_failed_then_retry`：`assert failed["ok"] is False` 失败（变异后被误报成功） |
| 还原（`git checkout -- runtime/service.py`） | 同上 | **8 passed** |

证据：`mutation_red_channel_runner_swallow.log` / `mutation_green_restored.log`。

**观察（供审查方参考，非本卡缺陷）**：通道层两个用例直接注入结构化 `ChannelRunResult`，
覆盖的是 `WeComChannel` 的失败分支而非 `_channel_runner` 的映射——所以只有端到端用例对
`_channel_runner` 变异敏感。该映射同时由契约层 `from_execute_result` 用例正面覆盖，
组合起来无盲区；若后续要给通道层加"真实 runner 映射"用例，可在该文件扩展。

### 4.3 全量回归：616 passed / 1 skipped / 0 failed

```
$ .venv/bin/python -m pytest -o addopts="" --junitxml=/tmp/pytest_full_r3.xml
============ 616 passed, 1 skipped, 1 warning in 467.26s (0:07:47) =============
# junit 权威计数：tests=617 failures=0 errors=0 skipped=1
```

证据：`pytest_full_after_r3.log` / `pytest_full_after_r3_summary.txt`。
（注：pyproject 的 `addopts` 自带 `-q`，再传 `-q` 会变 `-qq` 吞掉计数行，故本卡用
`-o addopts=""` + `--junitxml` 取权威计数。）

### 4.4 契约重导出核对

```
$ .venv/bin/python scripts/export_openapi.py \
      --output ../../docs/contracts/openapi.json --repo-output docs/contracts/openapi.json
wrote ../../docs/contracts/openapi.json (81 paths)
wrote .../backend/flash-agent-backend/docs/contracts/openapi.json (81 paths)
$ cmp docs/contracts/openapi.json ../../docs/contracts/openapi.json  → BYTE-IDENTICAL
sha256 = 6cdbdc3b33deeed026cfd5ae8c771dcd614af16f14e2947d64f658765396a9e4（两份同值）
```

契约内已含 `APPROVAL_EXECUTION_FAILED` 的 502 描述（`/api/v1/channels/{channel_id}/approve`）。
证据：`openapi_contract_check.txt`。

## 5. 同类吞错点核查结论

逐点核查"把执行失败当成功 / 丢弃失败信号"的同类位置：

| 位置 | 结论 |
|---|---|
| runner 回调调用点 | 全仓仅两处：`wecom.handle()`（`self.runner(...)`）与 `wecom.approve()`（`callback(...)`），**均已** `normalize_runner_result` 归一，无第二处只取字符串 |
| 其它通道实现 | `runtime/channels/` 下只有 `wecom.py` 一个通道实现（`manager/transports/wecom_protocol` 为基建），无飞书/钉钉式并行实现需要同步修复 |
| 回调类型定义 | 原先 `manager.py` 与 `wecom.py` 各写一份 `RunnerCallback`（漂移风险来源），现已改为单一定义、`manager` 直接导入 |
| 空回复 | `runtime/service.py` 在 `session_key` 存在时用 `final_content or ""` 写 assistant 轮，但 `config_store.append_session_turn()` **过滤空 content**（`if ... and message.get("content")`），因此故障时不会落一条空 assistant（探针已断言 `roles == ["user"]`）。属既有守卫，本卡未改：它不是静默吞失败，只是不写空内容 |
| 控制面 NACK 路径 | `runtime/control_client.py` 把失败转成 NACK + `error_code` 上抛（Console 据此 502/409/503），不吞失败；原 Console 侧"非 executed 一律 `APPROVAL_IN_PROGRESS`"的笼统映射已由 `7bc2ddc` 换成稳定码表 |
| 状态派生 | `failed` 已参与 `approval_state()` 派生（`executed > failed > 存储状态`），审批列表与 `approve` 响应同源，重复批准不再命中 `in_progress` 死锁（DEF-015 MAJOR-01 机制未被弱化） |

## 6. 边界与未做

- 未 push（守规则）；未改 compose / 镜像 / 容器；未动前端（前端需按 `status=failed` 展示，
  由后续卡处理）。
- 未新增"通道层真实 runner 映射"用例（见 §4.2 观察）：现有三层组合已无盲区，未在本卡扩张范围。
