# W4-FIX-FE-FIX2 工程日志（t_c78e3feb · R1 唯一 MAJOR-1 一行修正）

- **分支**：`v1.2/w4-fix-fe`（基线 `5d799e2`，未 push；main 未动 `45ff144`；未改后端）
- **修复提交**：`1e5e79f`（2 文件，+7/-4；哈希见 git log）
- **范围纪律**：只修 MAJOR-1 一行字符串 + M3 守卫断言同步 + 同文件镜像注释同步；P3-1/P3-2/其余镜像零改动（MINOR-1 command 文本、MINOR-2 null 容忍等均未触碰）；只 add 本卡 2 路径。

## 时间线（UTC）

| 时间 | 动作 |
|---|---|
| 05:39 | 读卡 + R1 报告（`docs/code_review_report_v12_w4_fix_fe_r1.md` §9 MAJOR-1）；核实前端仓基线 `v1.2/w4-fix-fe @ 5d799e2` 工作树干净 |
| 05:40 | **核实后端真源**：`git show 45eb61d:shared/protocols/provisioning.py` —— L140 `MANUAL_FALLBACK_ENDPOINT = "/api/v1/runtimes/{runtime_id}/enrollment"`；L464 `endpoint = MANUAL_FALLBACK_ENDPOINT` **无条件**（deprovision 分支只改 command/message，不改 endpoint）。契约核对：`tests/contract-snapshot/openapi.json` 中 deprovision 真实路径为动作式 `/api/v1/runtimes/{runtime_id}:deprovision`，**不存在** `/api/v1/runtimes/{id}/deprovision` |
| 05:41 | **RED 见证**：先给 M3 补守卫断言 `expect(fb.endpoint).toBe(EP)`（EP=`/api/v1/runtimes/rt-dev-02/enrollment`），对未修 mock 定向跑 M3 → **1 failed / 16 skipped**，失败信息恰为 MAJOR-1 分歧：`expected '/api/v1/runtimes/rt-dev-02/deprovision' to be '/api/v1/runtimes/rt-dev-02/enrollment'`（`gate_vitest_major1_red_witness.txt`） |
| 05:41 | **修复**：`src/mocks/provisioningState.ts` endpoint 三元分支 → 单行 `const endpoint = \`/api/v1/runtimes/${runtimeId \|\| '{runtime_id}'}/enrollment\``（与后端逐字一致）；同步 L145 镜像注释（原注释宣称 deprovision endpoint=/deprovision，一并纠正）+ 新增 2 行出处注释 |
| 05:41 | **定向绿**：`npx vitest run tests/w4FixFe.test.ts tests/provisioningF1.test.ts` → **36 passed (2 files)**，29.77s，rc=0（`gate_vitest_fix_green.txt`） |
| 05:42 | 提交 `1e5e79f`：仅 `src/mocks/provisioningState.ts` + `tests/w4FixFe.test.ts`（+7/-4） |
| 05:42-05:43 | **四门禁对提交树亲跑**（见下） |
| 05:44 | 残留核查：`grep -rn '}/deprovision' src/ tests/` = **0 命中**；eslint 8 warn 与 R1 基线逐条相同（ProfileEditorView 591/647、RuntimeDetailView 822/829，全部 vue/multiline-html-element-content-newline）；main 仍 `45ff144` |

## 四门禁（对修复提交 1e5e79f 树亲跑）

| 门禁 | 结果 | 日志 |
|---|---|---|
| `npx vitest run` | **885 passed / 885（52 files）**，34.49s，rc=0 —— 与 R1 基线 885 持平（断言加在既有 M3 内，无新增 it 块，总数不变） | `gate_vitest_full.txt` |
| `npx vue-tsc --noEmit` | **rc=0**（日志带 rc 行，避免 R1 MINOR-6 口径问题） | `gate_vue_tsc.txt` |
| `npm run build` | **rc=0，✓ built in 13.36s**（仅既存 chunk>500kB 提示） | `gate_build.txt` |
| `npx eslint .` | **0 errors / 8 warnings**，rc=0 —— 与基线逐条相同，零新增 lint 债务 | `gate_eslint.txt` |

## 修复内容（唯一 MAJOR）

R1 MAJOR-1：`manualFallback` 镜像的 deprovision `endpoint` 被前卡误改为 `/api/v1/runtimes/{id}/deprovision`（契约不存在该路径，后端恒用 `/enrollment`）。

```diff
-  const endpoint = isProvision
-    ? `/api/v1/runtimes/${runtimeId || '{runtime_id}'}/enrollment`
-    : `/api/v1/runtimes/${runtimeId || '{runtime_id}'}/deprovision`
+  // 后端 endpoint=MANUAL_FALLBACK_ENDPOINT 恒定（两种 operation_type 均 /enrollment；
+  // deprovision 分支只改 command/message）；契约无 /deprovision 路径（真实为 :deprovision 动作式）
+  const endpoint = `/api/v1/runtimes/${runtimeId || '{runtime_id}'}/enrollment`
```

守卫断言（tests/w4FixFe.test.ts M3，按 R1 修复建议补 1 条）：

```ts
expect(fb.endpoint, 'deprovision 亦须 enrollment endpoint（逐字镜像 45eb61d）').toBe(EP)
```

修复后 R1 差分矩阵 C3/C4/C8/C9/C11/C15 的 endpoint 分歧全部消除（6/6 → 0）；message/code/operation_type 原本 15/15 逐字不受影响。command 文本非逐字（MINOR-1，继承项）与 null 容忍（MINOR-2）不在本卡范围，未触碰。

## 纪律核对

- 未重做 P3-1/P3-2/其余镜像；未 push；main 未动（`45ff144`）；未改后端任何文件。
- 只 add 本卡路径（2 产品/测试文件 + 本证据目录）。
- 凭据零出现：新增文件仅含公开 endpoint 路径与测试文案，无令牌/口令。