# 工程日志 — [v1.4.0][FA-03 修复·R1] 2 MAJOR + 3 MINOR 清零

## 元数据

- 任务：`t_c76b9047`
- 角色：backend_dev
- 仓库：`backend/flash-agent-backend/.worktrees/v14-fa03`
- 分支：`v1.4/fa03-equiv-l4`
- 审查基线：`06e6d90`
- 五项修复 HEAD：`c4af608`
- 权威审查报告：`docs/code_review_report_fa03_r1.md`

## 执行摘要

第一轮已逐项完成并提交 2 MAJOR + 3 MINOR，五个 commit 分别为 `efa97d0`、`d417b6e`、`99c36ef`、`4a15d0b`、`c4af608`。该轮在启动全量矩阵时耗尽迭代预算；经 lead 核验后，本轮限定为矩阵实跑、真实凭据扫描、证据与工程日志归档、基线 worktree 清理和完成交接，没有重写修复或重跑已绿的聚焦/契约套件。

## 逐项修复记录

| 项目 | commit | 修前 → 修后 | 状态 |
|---|---|---|---|
| MAJOR-1 | `efa97d0` | 未显式选 Profile 时等价 L4 请求 `profile_id=None`，2 failed → Console 下发生效 applied Profile，路由 + Console→plane→Runtime 端到端 2 passed | 清零 |
| MAJOR-2 | `d417b6e` | 等价 L4 缺 `local_exec` 且写工具开关硬编码，2 failed → 与企微共用 local specs 与写面判定，2 passed，相关回归 41 passed | 清零 |
| MINOR-1 | `99c36ef` | 旧形状无条件新增 6 字段，1 failed → 按 `execution_profile` 门控，27 passed；旧规范 JSON 字节相等 | 清零 |
| MINOR-2 | `4a15d0b` | README 复跑写归档且比较器入口缺失，1 failed → 库外 scratch 重放 + 仅排除两个 prompt hash 叶子，比较器与最终重放均 1 passed | 清零 |
| MINOR-3 | `c4af608` | Schema 预算下 privileged local tool 未 pinned，1 failed → local spec 可达并保留 pinned 路径，28 passed | 清零 |

before/after 原始日志与 JUnit 位于 `docs/evidence/v14_fa03_fix_r1/`。

## MAJOR-1 方案选择

采用审查建议的 Console 侧继承方案，而非 Runtime 宽容 `None`：当 `execution_profile=runtime_equivalent` 且 `payload.profile_id is None` 时，将生效配置 `body.profile.profile_id` 写入下发请求。

理由：

- Runtime 的 Profile 快照严格校验保持不变，不放宽身份语义；
- 用户未显式选择 Profile 时，Console 下发的是当前生效配置的真实 Profile 修订；
- 等价 L4 与企微因此消费同一 Profile，端到端用例覆盖路由请求与 Runtime 成功路径。

## 验证结果

- 聚焦回归：**221 passed**（既有 214 + 本卡新增 7），0 failed / 0 skipped，108.30s。
- 契约护栏：**6 passed**。
- FA-04 定向回归：**13 passed**。
- MAJOR-2 相关回归：**41 passed**。
- 旧形状兼容：修前/修后 JSON 均为 476 字节，SHA-256 `e52a3ac6100ea015af896a15a3739f53c1d1ce6fe05f6bd56785be4f8468c0cd`，`cmp exit=0`。
- 全量 PG 矩阵：**2869 tests = 2861 passed + 8 skipped**，**0 failed / 0 errors**，1398.83s（0:23:18）。
- 真实凭据扫描：`secret/pg.env` 的 **3 个 PASSWORD 值**，覆盖新增代码、测试、证据、矩阵 XML 与本日志，共 **57 个文件 / 0 命中**，结果 PASS。

## 环境与纪律

- 矩阵环境：Linux / Python 3.13.5 / PostgreSQL `192.168.112.55`，每用例独立 schema；宿主机零项目容器。
- 仅使用进程内 loopback Provider/ERP 替身，零真实外部连接。
- 未重写 T02 探针主体、契约副本、预置用例、6 diff 归因、fail-closed 加固或能力闸门。
- 未进入 FA-05/06 的 `task_status` / 事件流范围。
- 最终证据提交只添加本卡证据目录与本日志路径。

## 交付

- 证据目录：`docs/evidence/v14_fa03_fix_r1/`
- 证据说明：`docs/evidence/v14_fa03_fix_r1/README.md`
- 工程日志：本文件
- 最终证据 commit：见分支 `v1.4/fa03-equiv-l4` 的后续提交；实现 HEAD 保持 `c4af608`。
