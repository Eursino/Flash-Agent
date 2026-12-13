# FA-04 微修 R1 证据（2 项 MINOR 清零）

## 基线与范围

- 分支：`v1.4/fa04-termination`；基线 **4efc9ca**。
- worktree：`backend/flash-agent-backend/.worktrees/v14-fa04`。
- 仅处理审查报告 `docs/code_review_report_fa04_r1.md` 的 MINOR-1 / MINOR-2；未重写三项终止语义主体，未触碰 FA-03/05/06。
- 未重跑全量矩阵；宿主项目容器 0，真实模型 / 企微 / ERP 连接 0。
- 环境说明：本运行环境不存在 `/opt/data/rules/DIRECTORY_STRUCTURE.md`（`/opt/data/rules` 亦不存在），因此按任务书、既有仓库结构与 worktree 约定执行。

## MINOR-1：空正文截断 / 不完整流文案

实现 commit：**532ccf6**。

- 空正文 + `length`：「模型输出已达到长度上限，本次未返回有效内容，请重试或缩小问题范围。」
- 空正文 + EOF：「模型响应流未完整结束，本次未返回有效内容，请重试或缩小问题范围。」
- 非空正文：保留原有「以下仅为部分结果，本次执行未完成。」文案。

Before / after：

| 证据 | 结果 |
|---|---|
| `minor1_red.log` / `.xml` | 新用例 **2 failed / 2 passed**；两条空正文用例按预期失败 |
| `minor1_green.log` / `.xml` | **4 passed** |
| `minor1_mutation_red.log` / `.xml` | 改回固定文案后 **2 failed / 2 passed**；仅空正文两条红 |
| `minor1_fa04_suite.log` / `.xml` | FA-04 套件 **13 passed** |

## MINOR-2：FA-01 README / 快照一致性

实现 commit：**9c002a1**。

- `docs/evidence/v14_fa01_baseline/README.md` 更新 6–8 项为翻转后现实，并追加 FA-04 翻转说明；diff 见 `minor2_readme.diff`。
- `tests/baseline_v14/README.md` 与 FA-02 历史证据 README 的“现状”口径改为“当时现状”，保留时间线。
- 项目工程日志 `docs/project_engineering_log.md` 的 FA-01 / FA-02 历史条目同步改为“当时现状”，未改写历史结论。
- `FA01_RECORD_EVIDENCE=1` 重跑 FA-01：**19 passed**（`minor2_record.log` / `.xml`）。
- 快照治理：删除旧名 3 份，入库新名 3 份，另外 5 份字节不变；清单见 `minor2_snapshot_governance.md`，前后哈希见 `minor2_snapshot_hashes_before.txt` / `minor2_snapshot_hashes_after.txt`。

## 定向回归

`focused_regression.log` / `.xml`：

```text
tests/baseline_v14 tests/test_fa04_termination.py tests/test_conversation_builder.py tests/test_runtime_runner.py
70 passed / 0 failed / 0 errors
```

即原聚焦 66 项加本卡新增 4 项文案用例；未重跑全量矩阵。

## 静态与凭据

- `verification_summary.json`：改动 Python 文件 `py_compile`、新增 diff 行危险模式扫描、真实 `pg.env` PASSWORD 值扫描、快照治理与 JUnit 计数复核。
- 凭据扫描覆盖本卡改动文件、新证据目录与项目工程日志；真实密码值不打印、不落盘。
- 原始 pytest 日志 / XML 保留原始空白，源码 whitespace 门禁仅对 `runtime/` 与 `tests/` 执行。
