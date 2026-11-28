# W4-FIX-FE-FIX2 证据包（t_c78e3feb）

R1（t_0b028f7e）唯一 MAJOR-1 一行修正：mock `manualFallback` deprovision endpoint 改回 `/api/v1/runtimes/{id}/enrollment`（逐字镜像 backend `45eb61d` `MANUAL_FALLBACK_ENDPOINT` 恒定）。

- 分支 `v1.2/w4-fix-fe`：基线 `5d799e2` → 修复 `1e5e79f`（2 文件 +7/-4）→ 本证据提交。未 push、main 未动 `45ff144`、未改后端。
- 后端真源核实：`git show 45eb61d:shared/protocols/provisioning.py` L140/L464 —— endpoint 无条件 `MANUAL_FALLBACK_ENDPOINT`；契约真实 deprovision 路径为 `:deprovision` 动作式，`/deprovision` 不存在。

## 数字速览

| 项 | 结果 |
|---|---|
| RED 见证（守卫断言 vs 未修 mock，M3 定向） | 1 failed / 16 skipped，失败信息恰为 `/deprovision` vs `/enrollment` 分歧 |
| 定向 vitest（w4FixFe + provisioningF1） | **36/36 绿**（2 files，29.77s） |
| 全量 vitest | **885/885（52 files）**，与 R1 基线持平 |
| vue-tsc / build / eslint | rc=0 / ✓13.36s rc=0 / **0 err 8 warn**（基线逐条相同） |
| 残留 `}/deprovision` 引用（src+tests） | **0** |

## 文件索引

| 文件 | 内容 |
|---|---|
| `ENGINEERING_LOG.md` | 时间线、后端真源核实、修复 diff、纪律核对 |
| `gate_vitest_major1_red_witness.txt` | 守卫断言对未修基线的 RED 见证（rc=1） |
| `gate_vitest_fix_green.txt` | 修复后定向 36/36 绿（rc=0） |
| `gate_vitest_full.txt` | 全量 885/885（rc=0） |
| `gate_vue_tsc.txt` | vue-tsc --noEmit（rc=0，带 rc 行） |
| `gate_build.txt` | npm run build（rc=0） |
| `gate_eslint.txt` | eslint 0 err / 8 warn（rc=0） |

门禁均对修复提交 `1e5e79f` 树亲跑（证据提交仅新增本目录文档，产品代码零差异）。