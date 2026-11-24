# 审批 R3 MAJOR-N1 修复日志：规范化贯穿校验 + 执行双侧（安全）

- **卡**：`t_e76b3a49`（[修复] FlashAgent 后端 - 审批规范化校验执行双侧（安全））
- **被审提交**：`ff2fa21`（分支 `t_259da1d1`，R2 MAJOR-N1 修复）
- **本修复**：分支 `t_259da1d1` 之上继续（父提交 `ff2fa21`；随后 `Merge branch 'main' into
  t_259da1d1` 对齐 `main@93bee35`，**未 push**）
- **审查报告**：`docs/code_review_report_approval_r3.md`（approved=false，1 MAJOR / 2 MINOR / 5 INFO）
- **口径**：所有结论以**真实进程内 uvicorn + 真实 mock-mcp + 真实内置 `local_exec` + 真实 `/v1/execute`**
  的效果为准；关键数字来自亲跑日志（`docs/evidence/approval_r3_fix/`）。

---

## 1. 缺陷（R3-N1，安全）

指纹规范化**只落在校验边界**，执行边界仍按原始键名取值 → 同一个请求有**两种解释**：

| 变体 | 修复前行为（亲跑复现） |
|---|---|
| `args` 别名 | 凭据校验通过（指纹按 `args` 归一），执行端 `item.get("arguments")` 取到 `None` → **以 `{}` 真实写**（落库空标题） |
| `tool_call_id` 别名 | 执行端拿不到 `id`/`call_id` → 合成 `approved-0` 作效果账本键 → **同一审批单 + 同一凭据第二次真实写**（工单 1→2；privileged `local_exec` 执行 2 次） |
| `tool_name` 别名 | `str(item.get("name") or "")` 为空 → 条目被过滤 → 200 **静默丢弃**，什么都没执行 |

根因：`runtime/service.py::_prepare` 只做 `dict(item)` 拷贝（`ff2fa21:738`），
`runtime/flash_runner.py::_replay_approved_calls` 直接 `item["id"]/["name"]/["arguments"]`，
而凭据校验用的是 `canonical_call()` 归一后的指纹 —— 两个边界对「这是什么调用」的判断不一致。

## 2. 修复（单一规范化函数贯穿两侧）

1. **`runtime/approvals.py`：新增 `canonical_calls()`**（导出）——把一批已批准调用一次性
   规范成 `{name, call_id, arguments}`；**任何无法规范化的条目**（非 Mapping / 别名冲突 /
   参数不可序列化 / 嵌套 > 32）抛 `CallFingerprintError`（fail-closed），绝不做裸拷贝兜底。
2. **`runtime/service.py::_prepare`：边界即规整**——`approved_tool_calls` 先
   `canonical_calls(...)`，无法规范化 → **403**（`APPROVAL_CREDENTIAL_INVALID`，零副作用）；
   随后 `verify_approval_credential` 校验的对象、`ToolApprovalPolicy.authorized_calls`、
   `RunRequest.approved_tool_calls`、MCP 写审批判定**全部使用这一份规范形态**。
3. **`runtime/flash_runner.py::_replay_approved_calls`：执行端复用同一函数**（纵深防御，
   覆盖其它可能直接构造 `RunRequest` 的内部调用方）：
   - 按 `canonical_call` 取值 → `args`/`tool_name`/`tool_call_id` 别名与规范写法执行结果相同；
   - 无法规范化 → **不执行**并回填显式错误 `APPROVED_CALL_INVALID`（不再静默丢弃、更不空参执行）；
   - `call_id` 缺失时用**调用自身指纹**派生稳定 id（`approved-<fingerprint[:16]>`，不再用位置
     序号 `approved-N`）→ 同一调用反复重放落同一个效果账本键。

> 设计取舍：**边界规整 + 执行端再规整**（报告建议 a + c 一起做）。只做 (a) 会让
> `Runtime` 内部其它入口（通道/测试中心/未来新调用方）重新暴露同一缺口；(b)「直接拒绝非规范键」
> 会破坏 Console/通道历史数据的兼容性，因此保留别名归一，但只允许它在**规范化函数内部**存在。

## 3. 效果证据（缺什么就补什么，一律亲跑）

### 3.1 审查方 R3 探针（82 观测点 / 13 种 evil MCP 变异）逐字复跑

```bash
cd docs/evidence/approval_r3_fix    # 分支 tip 下
PYTHONPATH=. <venv>/python -m pytest -o addopts="" -p no:cacheprovider probe_approval_r3.py -q -s
```

| 版本 | 结果 | 失败观测点 |
|---|---|---|
| 修复前（`ff2fa21` 基线，本卡亲跑） | **78 PASS / 4 FAIL** | 3.5 `args` 别名空参写、6.3 dry_run 矛盾元数据、10.1 二次真实写、10.2 privileged 二次执行 |
| 修复后（本卡 tip） | **80 PASS / 2 FAIL** | 6.3（= R3-N2，本卡范围外，见 §5）、3.6（探针判据在修复后**方向反转**，见下） |

- 日志：`probe_before_fix_baseline.log` / `probe_after_fix.log`（`[PROBE-SUMMARY] total=82 pass=80 fail=2`）。
- **3.6 说明（不是缺陷）**：探针的 3.6 判据是修复前的「可用性缺陷」口径
  `r.status_code != 200 or calls == []`（当时它打印 FAIL 是因为审批调用被静默丢弃）。修复后该调用
  **真的执行**了（`calls=['create_ticket']`），同一判据因此反转为 FAIL。报告 §2 的放行条件写的是
  「`tool_name` 别名 → **要么执行、要么明确失败**，不得 200 静默丢弃」，本卡选「执行」，并用
  `recheck_probe_3_6.py` 把执行内容摆出来：

  ```
  [PROBE-3.6] approval_args={'title': '同步数据任务', 'body': '由 mock-llm 触发的业务写'}
  [PROBE-3.6] status=200 calls=['create_ticket']
              executed_args=[{'title': '同步数据任务', 'body': '由 mock-llm 触发的业务写'}]
              titles=['同步数据任务']
  ```

  即「执行参数 == 审批参数」而不是空参（日志 `recheck_probe_3_6.log`）。

### 3.2 新增效果级回归（`tests/test_approval_alias_execution_r3.py`，12 例）

基线（`ff2fa21` + 仅可导入的 `canonical_calls` 空壳，生产代码未修）**7 failed / 5 passed**，
修复后 **12 passed**（`new_tests_on_baseline.log` / `new_tests_after_fix.log`）。断言口径：

| 用例 | 效果断言 |
|---|---|
| `test_args_alias_replay_executes_approved_arguments` | `args` 别名重放 → 真实写 1 次且**落库参数 == 审批参数**（非空） |
| `test_tool_name_alias_replay_executes_normally` | `tool_name` 别名 → 真实执行 1 次、参数一致（不静默丢弃） |
| `test_tool_call_id_alias_replay_is_idempotent` | 10.0 原样重放幂等 + 10.1 `tool_call_id` 别名重放 → 工单数/MCP 调用数**不增加** |
| `test_privileged_call_alias_replay_executes_once` | 10.2 privileged `local_exec` 别名重放 → 执行次数不变 |
| `test_unbounded_or_conflicting_calls_fail_closed`（3 参数化） | 别名冲突（`id`+`call_id`、`args`+`arguments` 不一致）、参数嵌套 40 层 → **403 + 零调用零工单** |
| `test_canonical_calls_normalizes_every_alias_and_is_idempotent` | 一次性归一到 `{name, call_id, arguments}`，再归一不变（幂等） |
| `test_runner_replay_reads_canonical_arguments_not_raw_keys` | **绕过 `/v1/execute` 直接构造带别名的 `RunRequest`** → 执行器拿到审批参数、`call_id` 为审批单原值 |
| `test_runner_replay_without_call_id_uses_stable_id` | 无 `call_id` 时两次重放的派生 id **相同**（效果账本键不漂移） |
| `test_runner_replay_refuses_uncanonicalizable_call_without_executing` | 执行端遇到不可规范化条目 → 0 执行 + `APPROVED_CALL_INVALID` 显式错误 |

### 3.3 定向套件（审批 / 通道 / FR-012 / 效果账本）

```
146 passed（48.62s）  tests/test_approval_* test_audit_tool_chain_approval test_aud007_*
test_def015_approval_control_api test_fr012_no_duplicate_write test_effects_and_complex
test_review_fixes test_channels_scope_limits test_wecom_channel
```

合入 `main@93bee35` 后复跑 5 个审批核心套件：**69 passed**（26.88s）。
日志：`targeted_suites.log` / `targeted_suites_after_merge_main.log`。

### 3.4 全量 pytest（本卡分支，junit 权威计数）

| 版本 | 结果 |
|---|---|
| 修复提交（`ff2fa21` + 本卡修复） | **1025 例 / 1023 passed / 0 failed / 0 errors / 2 skipped**（359.67s） |
| 合入 `main@93bee35` 后的分支 tip（**最终交付状态**） | **1033 例 / 1031 passed / 0 failed / 0 errors / 2 skipped**（375.64s） |

日志/`junitxml`：`full_pytest_pre_merge.log`、`full_pytest.log` + `full_pytest.xml`（合并后）。
基线（审查方 R3 亲跑）为 1013 例 1012 passed / 1 skipped / 0 failed —— 本卡新增 12 例，
**0 failed 保持**；skip 2 例均为 `tests/test_fs_guard.py` 的平台相关用例（64 位符号位，环境差异，
与本次改动无关）。合入 main 后用例数增加来自 main 侧新增的 `tests/test_rt001_sec005_r1_majors.py`
等（与本卡无关）。

## 4. R1 / R2 闭环项不回归

- 探针 1.x（无元数据 fail-closed）、2.1/2.2（13 种元数据变异 → privileged、请求体降级无效）、
  5.1/5.2/5.3（审批范围/挂起≠失败）、8.x（隐藏工具白名单）、9.x（授权只由服务端派生）、10.0
  （原样重放幂等）在修复后**全部 PASS**（`probe_after_fix.log`）。
- R2 MAJOR-N1 / MINOR-N2 的定向用例在 `targeted_suites.log` 中 0 failed。

## 5. 本卡范围外（如实披露，未伪称闭环）

- **R3-N2（MINOR，跨卡）**：`write_names` 仍按 `spec.read_only` 推导，与判级不同源 → 探针 6.3
  （`dry_run` + 自相矛盾元数据 `read_only=true` + `risk_level=privileged`）仍真实调用 MCP。
  报告 §3 已指定归属 **FR-013 卡 `t_b6f2bcee`**（判据就是「dry run 真实副作用」），本卡不改
  （同一文件 `service.py` 有并行卡在改，避免冲突）。**本卡未声称闭环此条。**
- **R3-N3（MINOR，遗留）**：凭据仍无 `exp`/`nonce`（R2 已建卡跟踪）。本卡不改；本卡修复的
  别名重放窗口在此之上已封闭（同一审批单 + 同一凭据不再能产生第二次真实写）。

## 6. 复跑方式

```bash
cd /opt/data/profiles/backend_dev/cache/scratch/wt-t259      # 分支 t_259da1d1
PYTHONPATH=. <repo>/.venv/bin/python -m pytest -o addopts="" -p no:cacheprovider \
    tests/test_approval_alias_execution_r3.py -q
PYTHONPATH=. <repo>/.venv/bin/python -m pytest -o addopts="" -p no:cacheprovider \
    docs/evidence/approval_r3_fix/probe_approval_r3.py -q -s     # 80/82（剩 6.3 + 3.6 判据反转）
PYTHONPATH=. <repo>/.venv/bin/python -m pytest -o addopts="" -p no:cacheprovider \
    tests/ --junitxml=/tmp/full.xml
```
