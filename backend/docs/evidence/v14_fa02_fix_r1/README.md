# FA-02 修复 R1 证据（2 MAJOR + 7 MINOR 清零）

## 基线与范围

- 分支：`v1.4/fa02-builder`；审查基线 `66a1f02`；10 个修复 commit 的 HEAD：`5547301`。
- 审查锚点：`docs/code_review_report_fa02_r1.md`（0 BLOCKER / 2 MAJOR / 7 MINOR）。
- 本证据包只做收尾：归档已完成的 PG 矩阵、离线解析 XML、真实凭据扫描、工程日志与 README。
- 未重写已入库的 10 个修复 commit，未重跑全量矩阵或已绿的定向回归；未进入 FA-03/04 范围。
- guard、selector、flash_runner、provider 的判定逻辑未改动；仅 `channels/runner_result.py` 按 MAJOR-2 增量扩展通道结果契约。等价 harness、快照脱敏、RecordingProvider 与 `_prepare` 同源上下文接线保持原结论。

## 逐项闭环

| 项目 | commit | 修前证据 | 修后证据 | 状态 |
|---|---|---|---|---|
| MAJOR-1 嵌套工具形状 / ToolSpec 元数据 | `597ee7b` | `major1_before.log`：2 failed；`[] != ['lookup']`，直接传 `ToolSpec` 报 TypeError | `major1_after.log`：nested `to_openai()` 入选；read-only/server/idempotency/dedupe/risk 元数据保真 | 清零 |
| MAJOR-2 企微 conversation 透传 | `d9afd88` | `major2_before.log`：1 failed / 1 passed；`as_dict()` 无 `conversation` | `major2_after.log`：企微 entrypoint 输出脱敏 conversation；旧字段精确相等 | 清零 |
| MINOR-1 带 system 的 trimmed_messages | `6c9f4fc` | `minor1_before.log`：2 failed（-1、34） | `minor1_after.log`：2 passed；使用 `dropped_messages` | 清零 |
| MINOR-2 configured / effective runner | `3ed0b32` | `minor2_before.log`：1 failed；缺 `configured` | `minor2_after.log`：fast_tool 请求 × complex 配置分别记录 | 清零 |
| MINOR-3 catalog 阶段顺序 | `8a6b51c` | `minor3_before.log`：1 failed；`[7,5,2] != [7,4,2]` | `minor3_after.log`：Schema fit 先于策略，阶段算术正确 | 清零 |
| MINOR-4 Profile 超窗 WARNING | `eecc95f` | `minor4_before.log`：1 failed；warnings 为空 | `minor4_after.log`：1 passed；warning 保留 | 清零 |
| MINOR-5 嵌套密钥递归剔除 | `068818f` | `minor5_before.log`：1 failed；嵌套 `api_key_ref` 仍存在 | `minor5_after.log`：1 passed；深拷贝且输入不变 | 清零 |
| MINOR-6 FA-03 边界说明 | `11f8bd8` | `minor6_before.log`：1 failed；docstring 无 FA-03 | `minor6_after.log`：1 passed；纯函数与生产 `_prepare` 边界明确 | 清零 |
| MINOR-7 证据 / 测试卫生 | `5976777` | `minor7_before.log`：1 failed；等价 harness 不存在 | `minor7_after.log`：1 passed；harness 与扫描器入库 | 清零 |
| fallback 快照 / 阶段日志补强 | `5547301` | 审查点名的 fallback 与阶段算术覆盖缺口 | `tests/test_fa02_fix_r1.py` 最终 13 项；含 fallback requested/actual/reason | 清零 |

每项 before 日志均在 `66a1f02` 上复现，after 日志来自对应修复后的工作树；原始日志保留在本目录。

## MAJOR-2 方案与兼容口径

采用 **`ChannelRunResult.conversation` 可选字段 + `as_dict()` 增量输出**，不另建旁路日志：

1. `from_execute_result()` 从 `metadata.conversation` 读取配置快照与按轮记录；
2. 转换边界与输出边界递归剔除密钥、正文和真实 call id；
3. `as_dict()` 仅在 `conversation is not None` 时新增该键，旧字符串 runner / 旧适配器的返回形状不变；
4. 企微回执、落盘和 FA-06/T02 可直接消费同一份脱敏结构，避免旁路事件与主结果分叉。

兼容核查：既有字段映射未改；无 conversation 时精确字典断言通过；FA-01 的 state / 计数 / 判定断言未翻转。FA-01 快照格式未变，因此无需重生成；新增观测只位于 `metadata.conversation` / 企微结果的增量键。

## 关键验证数字

- `builder_and_fa01_final.log`：**44 passed** = 新增回归 13 + 原构建器 12 + FA-01 全套件 19。
- `targeted_regression_final.log`：定向回归六文件 **81 passed**。
- `equivalence_comparison.json`：**4 组 / 7 请求**，request diff = **0**，result diff = **0**；企微修前无 conversation、修后新增脱敏 conversation，其余结果技术字段一致。
- `postgres_matrix.log` / `postgres_matrix.xml`：**2779 tests = 2771 passed + 8 skipped，0 failed / 0 errors**，耗时 **1321.58s（0:22:01）**。
- `postgres_matrix_summary.json`：对现有 XML 离线解析的权威计数与 8 条 skip 原因；本轮未重跑矩阵。
- `credential_scan.json`：以 `secret/pg.env` 的 **3 个真实 PASSWORD 值**全文匹配扫描最终代码、测试、证据、矩阵 XML 与本工程日志，结果 **PASS / 0 命中**；扫描器不输出真实值。

## 矩阵环境

- Linux，Python **3.13.5**，pytest **9.2.0**。
- PostgreSQL 测试服务器 `192.168.112.55`；`FA_TEST_PG_URL` 由 `secret/pg.env` 的 owner 分量构造，仅注入子进程。
- 每用例独立 schema，执行 `-m 'not sqlite_only'`；宿主机零项目容器、零真实外部模型 / 企微 / ERP 连接。
- 8 个 skip 均为环境能力限制：缺少 `pg_dump` / `pg_restore` 客户端，或 64 位平台无法复现符号位问题；详见摘要 JSON。

## 复跑入口

```bash
# 等价 harness（before/after 数据已归档；脚本可独立重放）
# FA02_OUT 为必需环境变量，指向库外可写的 JSON 输出路径，避免改写已归档证据
# config_snapshot_id / profile.sha256 / 计时字段为每次运行易变量，比较以 fa02_compare_equivalence.py 的排除口径为准
FA02_OUT="${TMPDIR:-/tmp}/fa02_replay.json" \
  .venv/bin/python -m pytest -o addopts="" -q \
  scripts/probes/fa02_equivalence_probe.py
.venv/bin/python scripts/probes/fa02_compare_equivalence.py --help

# 最终凭据扫描（只读，不打印真实值）
.venv/bin/python scripts/probes/fa02_scan_credentials.py \
  --scan runtime tests docs/evidence/v14_fa02_fix_r1 \
  docs/conversation_builder.md docs/fix_log_backend_v14_fa02_fix_r1_20261212.md \
  scripts/probes/fa02_equivalence_probe.py \
  scripts/probes/fa02_compare_equivalence.py \
  scripts/probes/fa02_scan_credentials.py
```

工程日志：`docs/fix_log_backend_v14_fa02_fix_r1_20261212.md`。
