# P2-1 已注销 Runtime 列表可达 — 修复冒烟 + 门禁证据包（v1.2 W4-R2-FIX-FE）

- 修复提交：`18c5dd0`（分支 `v1.2/w4-r2-fix-fe`，基 frontend main `6dafed9`，未 push、main 未动）
- 实现卡：t_9307e9af（两次尝试预算耗尽，代码与冒烟已完成）；收尾卡：t_32bc34ee（本包）
- 后端真源：backend worktree t_3b72b81b（`v1.2/w4-r2-fix-be`，P1-1 软注销终态修复，基线 45eb61d）
- 冒烟时间：2026-11-28 07:26–07:47 UTC（真实浏览器 + 真实后端，非 mock）

## 验收走查 → 证据映射

| 验收点 | 证据 |
| --- | --- |
| 基线：在线 Runtime 1 行；默认列表不含 revoked；status=revoked=0；include_revoked=1 | `api_baseline_online.txt`、`shot_01_list_online.png` |
| 状态筛选含「已注销」选项 | `shot_02_status_filter_revoked_option.png` |
| 软注销确认框文案引导「已注销」筛选 + 清理容器/物理删除 | `shot_03_revoke_confirm.png` |
| 删除成功 toast「已注销」 | `shot_04_revoked_toast.png` |
| **≥20s（22s）后仍 revoked，不以「在线」复活**（生产心跳时序 15s/45s，不加速） | `api_after_revoke_22s.txt`（default=0 / status=revoked=1 / detail=revoked）、`shot_05_after22s_default_list.png` |
| 「已注销」筛选可见行 + 行入口「清理容器 / 物理删除」 | `shot_06_revoked_filter_row_entries.png` |
| revoked 详情 200 可达 + deprovision 面板 | `shot_07_detail_revoked_deprovision_panel.png` |
| 清理容器（deprovision）确认 → 执行 → 成功 | `shot_08_deprovision_confirm.png`、`shot_09_deprovision_done.png`、`shot_10_deprovision_success.png`、`shot_11_recent_ops_deprovision.png`、`shot_12_deprovision_succeeded_ui.png` |
| 物理删除（purge）确认 | `shot_13_purge_confirm.png` |
| purge 后默认列表与「已注销」筛选均空，行从列表消失 | `shot_14_after_purge_default_empty.png`、`shot_15_after_purge_revoked_empty.png`、`api_after_purge.txt`（三口径 total=0，detail=None） |
| 默认列表口径不破坏（revoked 死行不出现在默认列表） | `api_after_revoke_22s.txt` default=0、`shot_05`、`shot_14` |

## 四门禁（收尾卡在提交树 18c5dd0 复跑，新鲜证据）

| 门禁 | 结果 | 日志 |
| --- | --- | --- |
| vitest 全量 | **904/904 passed（53 files）exit=0** = 基线 885 + 本卡新增 19 | `vitest_gate.txt`、`gates_head.txt` |
| vue-tsc --noEmit | exit=0，零诊断 | `vue_tsc_gate.txt` |
| vite build | exit=0，13.35s | `build_gate.txt` |
| eslint . | 0 errors / 8 warnings（与基线逐条相同，基线既有不动） | `eslint_gate.txt` |

- 基线对照：`vitest_baseline.txt`（885/885 @ 基线）、`red_baseline.txt`（新用例对基线 6dafed9 证伪：15 红 / 4 绿）、`vitest_prev_card.txt`（前卡同提交 904/904 全绿）。
- vitest 首跑偶发说明见 `engineering_log.md` §3（2 条 unhandled rAF rejection，既存文件时序偶发，复跑全绿）。
- `gates_summary.txt` 为四门禁终态汇总。

## Wire / 环境证据

- `ws_wire_node.jsonl` / `ws_wire_runtime.jsonl`：fake Node/Runtime 与 Console 的控制 WS 帧流水（HELLO/WELCOME/HEARTBEAT/ACK/命令下发；信封字段真源为 `type`）。
- `console_serve.txt`：隔离 Console（127.0.0.1:18199）服务日志（生产心跳时序）。
- `fake_node.txt` / `fake_runtime.txt`：fake agent 日志（deprovision 命令执行等）。
- `vite_dev.txt`：vite dev（127.0.0.1:5273，真实后端模式 VITE_USE_MOCK=false）。
- `scripts/`：冒烟脚本（环境搭建/探针/fake agents），凭据运行时生成，**smoke.env/state.json 不入库**。

## 凭据扫描

`credential_scan.txt`：13 个真实秘密值（新旧两代 master key/session secret/admin 密码/PG 连接串与密码、设备/节点凭据、demo 密码）对全部 44 个候选文件（含 PNG）字节串匹配，**real_value_hits=0**，无需掩码。

## 上报项（不在本卡修）

`job-progress` 命名路由缺失：`RuntimeDetailView.vue` 3 处 `router.push({name:'job-progress'})`，路由表未定义（测试以 stub 绕过）。既存缺口，前卡已拟跟进卡，详见 `engineering_log.md` §6。
