# v1.3.4 FIX-BE-MINOR 证据包（P2-1 ReDoS 长尾 + P3-1 风险级权威源）

- 卡：`t_4556b152` `[v1.3.4][FIX-BE-MINOR] P2-1 ReDoS+P3-1风险源`
- 基线：backend `f8b7aa3`（v1.3.3 现网基线 = `origin/main`）
- 分支 / worktree：`v1.3.4/be-minor-fix` @ `.worktrees/t_4556b152-be`（未 push，未动 main）
- 代码+测试+探针提交：`46f2062`
- 报告来源：`docs/test_report_v133_deepseek_retest.md` §6 P2-1 / §6 P3-1

## 1. P2-1：示例围栏洪水 O(n²) + 规模闸未前置

形态（报告原样）：`("示例：\n```\n<local_exec>echo hi</local_exec>\n```\n" × N)`。

**根因**：`runtime/compat/tool_text_fallback.py::_mask_examples` 里「示例：」引出行用
`for next_start, next_line in lines[index + 1:]` 取后续行 —— 每个「示例：」行都复制一遍
剩余行列表，N 个示例块 → **O(N²)**；`MAX_PARSE_BYTES` 闸位又排在示例屏蔽之后，
所以 288KB/576KB/1.15MB 仍被完整屏蔽+解析。

**修法**：
1. **规模闸前置**：`parse_text_tool_calls` 入口先判 `len(raw.encode()) > MAX_PARSE_BYTES`，
   超限只做一次**线性结构检测**（`_detect_forms` / `_detect_loose_forms`，不抹示例、不配对
   解析）→ 有结构即 `content_too_large_for_parse` fail-closed；无结构的长纯文本**不会**被
   误判成工具意图（长答复不回归）。
2. **示例屏蔽单次线性扫描**：引出行改为按下标 `range(index+1, len(lines))` 取后 1~2 行
   （不切片、不复制列表）。

同探针 `probe_redos_examples.py`（before=基线快照 `tool_text_fallback_before.py`）：

| 规模 | before（`probe_before.log`） | after（`probe_after.log`） |
|---|---|---|
| 32KB | 16.89 ms | 10.71 ms |
| 64KB | 46.50 ms（2.75×） | 20.50 ms（1.92×） |
| 128KB | 151.75 ms（3.26×） | 44.08 ms（2.15×） |
| 255KB | **516.73 ms**（3.41×） | **83.81 ms**（1.90×） |
| 288KB | 619.61 ms，`examples_only=true`、**error=null（闸未生效）** | 1.36 ms，`error=content_too_large_for_parse` |
| 576KB | 2 311.06 ms，**闸未生效** | 2.69 ms，fail-closed |
| 1.15MB | **>5 000 ms（超时；报告 10 792 ms）** | **4.84 ms**，fail-closed |

规模闸边界（`probe_after.log` D 段，`MAX_PARSE_BYTES=262144`）：

| 输入 | 字节 | 结果 |
|---|---|---|
| 255KB | 261 120 | `ok=True`，解析出 1 个 `local_exec`（闸下，正常解析） |
| 256KB | 262 144 | `ok=True`（`>` 才拦，等号不拦） |
| 257KB | 263 168 | `error=content_too_large_for_parse`，`calls=0`（fail-closed） |

正常示例屏蔽不回归（`probe_after.log` E/F 段）：文档示例 / 行内反引号 / `For example`
围栏 → `examples_only=true`、零调用；未标注调用与「比如可以运行：」真实调用 → 正常解析；
超闸纯文本（无结构）→ `detected=false`（不误判）。

**回归用例**：`tests/test_v134_be_minor_fix.py`
（`test_p21_example_fence_flood_is_linear` / `..._oversized_flood_fails_closed_before_masking` /
`..._size_gate_boundary_255_256_257kb` / `..._oversized_plain_text_is_not_tool_intent` /
`..._example_masking_semantics_do_not_regress`）。

**变异 M1**（把引出行改回 `lines[index+1:]` 切片）：`test_p21_example_fence_flood_is_linear`
立即红 —— 见 `mutation_m1.log`（1 failed），证明用例对 O(N²) 敏感。

## 2. P3-1：审批风险级权威源（privileged 不得降级为「业务写」）

**核实结论**：Runtime 判定本身正确（`pending_tool_payload.risk_level` 来自
`authoritative_risk_level` / `required_risk`，审批项落库 `highest_risk(...)`）；
`ChannelApprovalOut` 因 `extra="allow"` 也没把 `risk_level` 从响应里剥掉。真正的缺口是：

1. **契约未声明** `risk_level` / `pending_tool_calls` —— 前端 `ChannelApproval` 类型由
   OpenAPI 生成（`frontend/src/api/types.ts: S['ChannelApprovalOut']`），拿不到该字段，
   于是 `src/utils/approvalInbox.ts` 写死 `riskLabel: '业务写（需人工批准后由 Runtime 执行）'`
   （前端文案对齐另卡处理；本卡只保证后端权威源可消费）。
2. **历史数据降级**：审批单 / 工具项缺 `risk_level` 时，旧实现按 `business_write`
   展示（卡片、回执、Console 列表同源），把 privileged 高危降级成业务写。

**修法**（后端）：
- `runtime/channels/wecom.py::approval_risk_level`：落库值优先 → 缺字段按
  `pending_tool_calls[].risk_level` 取最高档 → 工具项也没有则 **privileged（fail-closed，
  绝不 business_write）** → 无待执行调用返回 `""`（不编造）。统一用于 `approval_payload`、
  审批卡片、挂起回执、`create()`、续审刷新。
- `console/api/schemas.py::ChannelApprovalOut`：显式声明 `risk_level: Literal[三档,""]` 与
  `pending_tool_calls`，契约可见、前端可生成类型（不再靠 extra 透传）。
- `console/api/routes/resources.py`：审批列表 / approve 响应统一走 `_approval_risk_level`
  （兼容 Console 先于 Runtime 升级的旧 Runtime 审批项；脏值归一，未知 → privileged）。

同探针 `probe_p31_risk_level.py`（before=基线 worktree `t_82fad75c` @ f8b7aa3）：

| 观测点 | before（`probe_p31_before.log`） | after（`probe_p31_after.log`） |
|---|---|---|
| 历史审批单 `payload.risk_level` | `''` | `'privileged'` |
| 审批卡片「风险级」 | `business_write`（**降级**） | `privileged` |
| 挂起回执待执行工具行 | `风险级 business_write：业务写（会改变业务数据）` | `风险级 privileged：高危（需人工确认）` |
| 落库 privileged 透传 | `privileged` | `privileged` |
| 契约 `risk_level` / `pending_tool_calls` | `false` / `false` | `true` / `true` |
| `response_model` dump `risk_level` | `privileged`（extra 透传，但契约不可见） | `privileged`（显式字段） |

**回归用例**：`tests/test_v134_be_minor_fix.py` P3 段 6 条（契约声明、payload 不降级四档、
卡片/回执口径、Console 列表 privileged、旧 Runtime 回填、脏值 fail-closed）。

## 3. 门禁数字（本 worktree 亲跑）

| 项 | 结果 | 日志 |
|---|---|---|
| 定向回归（deepseek 3 件 + v134 + def015 + audit_tool_chain + f3p0 + wecom_channel + 契约同步） | **143 passed** | `targeted_v134.log` |
| 全量 PG（`FA_TEST_DB_DIALECT=postgres`） | **2656 passed / 8 skipped / 0 failed**（junit `tests=2664 failures=0 errors=0`，1379.38s） | `pg_full_v134.log` / `pg_full_v134.xml` |
| 契约重导（schema 变：ChannelApprovalOut 新增 2 字段） | 113 paths，md5 **42d6b6dfa492eb8512bd6fcdd460cb0d**，三副本一致 | 见 §4 |
| 凭据扫描（secret/*.env 真实值当针） | `real_value_hits=0`，`pattern_hits=0`（needles=5，files_scanned=19） | `credscan.log` |

## 4. 契约三副本（md5 42d6b6dfa492eb8512bd6fcdd460cb0d）

1. 仓库副本：`backend/flash-agent-backend/.worktrees/t_4556b152-be/docs/contracts/openapi.json`
2. 项目级（前端依赖）：`docs/contracts/openapi.json`
3. 前端镜像：`frontend/flash-agent-frontend/tests/contract-snapshot/openapi.json`

导出命令：
```bash
PYTHONPATH=. .venv/bin/python scripts/export_openapi.py \
  --output /opt/data/projects/flash-agent/docs/contracts/openapi.json \
  --repo-output docs/contracts/openapi.json
cp docs/contracts/openapi.json \
  /opt/data/projects/flash-agent/frontend/flash-agent-frontend/tests/contract-snapshot/openapi.json
```

## 5. 复现命令

```bash
# P2-1 before/after（worktree 根）
PYTHONPATH=. .venv/bin/python docs/evidence/v134_be_minor/probe_redos_examples.py before
PYTHONPATH=. .venv/bin/python docs/evidence/v134_be_minor/probe_redos_examples.py after

# P3-1 before/after（before 的 PYTHONPATH 指向 f8b7aa3 基线 worktree）
PYTHONPATH=/opt/data/projects/flash-agent/.worktrees/t_82fad75c \
  .venv/bin/python docs/evidence/v134_be_minor/probe_p31_risk_level.py before
PYTHONPATH=. .venv/bin/python docs/evidence/v134_be_minor/probe_p31_risk_level.py after

# 定向 / 全量
FA_TEST_DB_DIALECT=postgres FA_TEST_PG_URL=... pytest tests/<...> -o addopts=""
FA_TEST_DB_DIALECT=postgres FA_TEST_PG_URL=... pytest tests -o addopts="" \
  --junitxml=docs/evidence/v134_be_minor/pg_full_v134.xml
```

## 6. 工程日志

1. 建独立 worktree `v1.3.4/be-minor-fix` @ f8b7aa3（本地 `main` 落后 origin/main 8 个提交，
   基线按 origin/main 的 f8b7aa3，不动 main）。
2. 先落基线快照 `tool_text_fallback_before.py` + 同探针跑 **before**（255KB 516.73ms、
   1.15MB >5s、288KB 闸未生效）→ 复现报告 P2-1。P3-1 用 f8b7aa3 worktree 跑 **before**
   （卡片 `business_write`、契约无 `risk_level`）→ 复现 P3-1。
3. 改代码（规模闸前置 + 引出行不切片；审批风险级权威解析 + 契约补字段 + Console 兼容面），
   新增 11 条回归用例；`after` 探针全绿（255KB 83.81ms、1.15MB 4.84ms、翻倍 1.92/2.15/1.90×）。
4. checkpoint commit `46f2062`（只 add 本卡路径，未 push）。
5. 变异 M1（改回切片）→ 对应用例红（`mutation_m1.log`）后还原。
6. 契约重导三副本 md5 一致；定向 143 passed；全量 PG 2656 passed / 8 skipped / 0 failed；
   凭据扫描 0。范围仅 P2-1 + P3-1（未扩到前端文案/其它卡）。
