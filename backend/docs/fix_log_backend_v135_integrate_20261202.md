# v1.3.5 INTEGRATE 工程日志（后端四分支集成）

- 卡：`t_bc17fff0`（[v1.3.5][INTEGRATE-BE] 四分支集成+契约+重验）
- 集成分支：`v1.3.5/integrate`（基 `33d0040` = `origin/main`；本地 `main` 仍 `602775a`，未动）
- 交付：`e0dc48d`（merge local-exec）、`35a6e0a`（merge conversation-approval，含 skill-workdir-ux）、
  `ad1cfff`（交集用例）、证据包 `docs/evidence/v135_integrate/`（本日志随后一次提交）
- **未 push**：按纪律由 lead 核验后 FF 推送 main。

## 1. 做法

1. 从 `origin/main`（`33d0040`）拉 `v1.3.5/integrate`，隔离 worktree
   `/opt/data/projects/flash-agent/.worktrees/t_bc17fff0`（共享仓库有并行 worker，不在主仓工作）。
2. `--no-ff` 依次合并：
   - `c69d126`（local-exec-toggle；其祖先已含 `04a6bd6` tools-allowed-default）
   - `da61ce5`（conversation-approval；其祖先已含 `04a6bd6` + `639a19a` skill-workdir-ux）
   两次合并**零文本冲突**，无需手工解冲突；按 lead 口径「四修复并存」逐条复核语义（证据包 §2）。
3. 新增交集用例 `tests/test_v135_integrate_intersections.py`（4 例）。
4. 重导契约（仓库副本 + 项目级）并同步前端快照副本，三副本 md5 一致。
5. 定向回归 168 passed → 全量 PG 矩阵两轮（第 1 轮 1 红已归因；第 2 轮被 PG 主机网络中断）。

## 2. 关键判断

- **「零冲突」不等于「语义正确」**：本次四个修复互相削弱/推翻对方前提的风险点是
  ①省略 `allowed` 推翻「空 allowed = 全禁」、②免审批推翻「privileged 必挂起」的默认叙述、
  ③物化使 hint 与磁盘一致、④空白名单从 fail-closed 改为会话者模式。复核结果见证据包 §2；
  文档与契约都随口径更新，没有留下「按旧前提写」的说明。
- **免审批不能顺带放宽审批面**：②的放行集合只由服务端生效配置派生（`auto_approve_tools`），
  请求体无法声明；交集用例把「①省略 allowed（可见性放开）× ②auto_approve」交叉验证为
  「写工具仍挂起」。
- **卡片不弹的新语义**：`auto_approve=true` 时不是「发卡被跳过」，而是**根本没有审批单**
  （`approvals.snapshot()==[]`、无 `approval_*` 审计）；`last_card_skip_reason` 保持 `None`，
  与旧 `no_approver` 可观测口径不混淆。
- **矩阵单红先归因再动手**：`test_governance_api::test_drift_detection_and_correction` 的 503
  在文件级复跑与单用例 ×3 全绿，且本卡 diff 不含该逻辑 → 判为并发 `40001/40P01` 重试耗尽，
  不改产品代码（避免「为绿而改」）。

## 3. 数字

| 项 | 数字 |
|---|---|
| 合并 | 2 次 `--no-ff`，文本冲突 0，10 个提交全在 |
| 交集用例 | 4 passed（新文件） |
| 变异 | M1 4 红 / M2 2 红 / M3 3 红 / M4 1 红（4 组均有鉴别力） |
| 定向回归 | 168 passed / 0 failed / 0 skipped |
| 契约 | 113 paths，md5 `9dd557e32ef5cece35080c45bb331577` 三副本一致 |
| PG 全量（第 1 轮，共享主机） | 2726 passed / 8 skipped / **1 failed**（并发 503，已归因） |
| PG 全量（第 2 轮，共享主机） | 中断（PG 主机 `192.168.112.55` 不可达，`No route to host`） |
| PG 全量（替代：本机 PG16 容器） | **2727 passed / 8 skipped / 0 failed**（1292.14s，2735 总数与前轮对齐） |
| 凭据 | secret_values=6，hits=0 |

## 4. 遗留 / 交接

1. **共享测试主机恢复后补跑一轮全量**：`192.168.112.55` 在本轮 ~04:26 起网络不可达
   （同网 `192.168.112.20` 正常）。已用本机临时 PG16 跑出 **0 failed**（2727P/8S，总数与第 1 轮
   对齐），但发布基线仍建议在共享主机复跑一次；命令 `bash var/run_matrix.sh`。
2. 恢复后重导一次契约三副本（项目级与前端快照副本在共享路径，可能被并行卡覆盖）。
3. lead 核验后 FF 推送：集成分支已包含四修复全部语义，`main` 未被本卡改动。

## 5. 复跑

```bash
cd <repo>/.worktrees/t_bc17fff0
bash var/run_targeted.sh    # 168 passed（需 ../../secret/pg.env）
bash var/run_matrix.sh      # 全量 PG 矩阵
```
