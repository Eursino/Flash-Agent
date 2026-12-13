# 工程日志 — [v1.4.0][FA-02 修复·R1] 2 MAJOR + 7 MINOR 清零

## 元数据

- 任务：`t_c1a286f6`
- 角色：backend_dev
- 仓库：`backend/flash-agent-backend/.worktrees/v14-fa02`
- 分支：`v1.4/fa02-builder`
- 审查基线：`66a1f02`
- 10 个修复 commit 的 HEAD：`5547301`
- 权威审查报告：`docs/code_review_report_fa02_r1.md`

## 执行摘要

第一轮已完成 2 MAJOR + 7 MINOR 的逐项修复并提交，且全量 PG 矩阵已跑完；该轮在证据收尾阶段耗尽迭代预算。lead 核验现有 XML 为 2779 tests / 0 failures / 0 errors / 8 skipped 后，限定续做范围仅为：矩阵证据归档、XML 离线摘要、真实凭据扫描、工程日志 / README、最终证据 commit 与 kanban_complete。

本轮没有重写 10 个修复 commit，没有重跑全量矩阵或已绿的定向回归，没有修改生产代码或测试，没有进入 FA-03/04 范围。

## 逐项修复记录

| 项目 | commit | 修前 → 修后 | 状态 |
|---|---|---|---|
| MAJOR-1 | `597ee7b` | nested 工具 `[] != ['lookup']` + ToolSpec TypeError → nested 入选且安全元数据保真 | 清零 |
| MAJOR-2 | `d9afd88` | 企微 `as_dict()` 缺 conversation → 增量输出脱敏 conversation，旧字段不变 | 清零 |
| MINOR-1 | `6c9f4fc` | trimmed_messages 为负 / 少算 → 使用 `dropped_messages`，2P | 清零 |
| MINOR-2 | `3ed0b32` | runner 只有配置值 → configured 与 effective 分列，fast_tool × complex 探针通过 | 清零 |
| MINOR-3 | `8a6b51c` | 阶段 `[7,5,2]` → 实际 Schema→策略顺序 `[7,4,2]` | 清零 |
| MINOR-4 | `eecc95f` | Profile 超窗无 warning → warning 保留 | 清零 |
| MINOR-5 | `068818f` | 嵌套 `api_key_ref` 泄漏 → 递归剔除且深拷贝，输入不变 | 清零 |
| MINOR-6 | `11f8bd8` | 高阶边界未说明 → 明确纯函数 / FA-03 / 生产 `_prepare` 边界 | 清零 |
| MINOR-7 | `5976777` | harness / 扫描器缺失 → 可重放脚本入库，扫描覆盖代码+测试+证据 | 清零 |
| 补强 | `5547301` | fallback 快照与阶段日志覆盖补齐，最终新增回归 13 项 | 清零 |

before/after 原始日志位于 `docs/evidence/v14_fa02_fix_r1/`。

## MAJOR-2 方案决策

选择 `ChannelRunResult.conversation` 可选字段，并在 `as_dict()` 中仅当字段存在时增量输出。理由：

- 企微主入口已经通过 `metadata.conversation` 持有同源配置快照与按轮记录，直接透传可避免第二套记录管道；
- 转换边界与输出边界递归剔除密钥、正文、真实 call id，FA-06/T02 可消费同一脱敏结构；
- 旧字符串 runner / 旧适配器没有该字段时返回形状不变，既有字段逐项保留，兼容风险最低；
- 不采用旁路日志 / 事件方案，避免主结果与旁路证据分叉或双写不一致。

FA-01 的 state / 计数 / 判定断言未翻转；快照格式未变，无需重生成。

## 验证结果

- 构建器 + FA-01：**44 passed**（新增回归 13 + 原构建器 12 + FA-01 19）。
- 定向回归六文件：**81 passed**。
- 等价 harness：**4 组 / 7 请求**，request diff **0**，result diff **0**。
- 全量 PG 矩阵：**2779 tests = 2771 passed + 8 skipped**，**0 failed / 0 errors**，**1321.58s（0:22:01）**。
- 矩阵 XML 离线解析：`postgres_matrix_summary.json`；8 个 skip 均为客户端工具缺失或平台位宽限制。
- 真实凭据扫描：`secret/pg.env` 的 **3 个 PASSWORD 值**，覆盖最终代码、测试、证据、矩阵 XML 与本日志，**0 命中**；报告 `credential_scan.json`。
- `git diff --check` 通过；最终证据 commit 只添加本卡证据与工程日志路径。

## 环境与纪律

- 矩阵环境：Linux / Python 3.13.5 / pytest 9.2.0 / PostgreSQL `192.168.112.55`；owner 连接串由 `secret/pg.env` 分量构造，每用例独立 schema。
- 宿主机零项目容器；零真实外部模型 / 企微 / ERP 连接。
- 未修改 guard、selector、flash_runner、provider 判定逻辑；仅 `channels/runner_result.py` 按 MAJOR-2 增量扩展通道结果契约。未重写等价 harness、快照脱敏、RecordingProvider、`_prepare` 同源上下文接线等已核验核心。
- 未执行 FA-03 的 identity / test_options / attachments / 执行器组装，未执行 FA-04 的预算或 finish_reason 判定改造。

## 交付

- 证据目录：`docs/evidence/v14_fa02_fix_r1/`
- 证据说明：`docs/evidence/v14_fa02_fix_r1/README.md`
- 工程日志：本文件
- 最终证据 commit：见分支 `v1.4/fa02-builder` 的后续提交；实现 HEAD 保持 `5547301`。
