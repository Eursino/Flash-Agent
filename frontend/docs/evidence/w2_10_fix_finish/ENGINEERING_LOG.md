# W2-10-FIX-FINISH 工程日志（t_c50731ce）

- 分支：`v1.2/w2-9-provision-fe`（未 push；main 未动 = 45ff144；未改后端；禁重做已修 MAJOR，本卡仅收尾）
- 提交链（新→旧）：
  - `c7e63fd` test(F1): 4MAJOR 证伪 C1-C4 + B2 文案断言同步 MAJOR-2（本卡）
  - `6a26077` fix(F1): MAJOR-2 容量排除 excludeRuntimeId（前卡 WIP 落盘，本卡 commit）
  - `87ae04d` fix(F1): MAJOR-1/3/4 人工出口同源 + MINOR 超管收敛（前卡，禁重做）
  - `56b4b0c` fix(F1): MAJOR-2 容量收敛单一事实源 + degraded 仅缺能力 + 分级提示保留表单（前卡，禁重做）
  - 基线 `45f5c9a`（W2-9-FINISH 证据包，857/857）

## 4 MAJOR 闭环（修复 → 证伪 → 基线红 → 修复绿）

| MAJOR | 修复 commit | 证伪用例 | 基线 45f5c9a 红因（行为级） |
|---|---|---|---|
| MAJOR-1 人工命令同源 | 87ae04d | C1 | 基线手写 docker run（无 labels/env/卷/chown），与 enrollment 签发命令令牌归一后不相等 |
| MAJOR-2 容量满保留表单 + 排除待供给目标 | 56b4b0c + 6a26077 | C2（双场景）+ B2 文案同步 | 基线无 provision-node-warnings（容量满走 degraded 隐藏表单）；hint 旧文案「受管 Runtime 4 / 容量 8」+ runtime_slots:8 假象能力位 |
| MAJOR-3 provision 失败 command="" 引导 | 87ae04d（mock jobs 同源 manual_fallback） | C3 | 基线 provision 失败给非空 teardown 命令 → 渲染命令框+复制按钮，无 message 引导（guidance null） |
| MAJOR-4 deprovision 人工命令接线 | 87ae04d | C4 | 基线 DetailView 被拒仅 ElMessage.error toast，无 deprovision-manual-dialog 出口 |

- C2 场景二同时是 `6a26077` excludeRuntimeId 的 UI 级探针：node-a runtime_count=3 且 runtime_ids 含 rt-dev-02 → 排除后 used=2<3 → 「支持自动 provisioning」；无排除修复（87ae04d）时此处误报容量满。
- C1/C4 含真实形状探针：C1 断言 3 labels + 7 env + /data /workspace 卷 + chown 10001 + 与二次签发 enrollment 命令逐字同源（令牌归一）；C4 断言命令与 `runtimeTeardownCommand` 逐字一致且默认不含 `docker volume rm`（D8）。
- C3 走真实 UI 全链路：提交 → D8-1 二次确认弹窗（reason 必填）→ 三段式凭据 → op 落库 → 注入 simulate=fail + 回拨 created_at（时间线纯函数立即终态）→ useJobWatch 轮询拾取 → 断言 guidance 含 endpoint `/api/v1/runtimes/rt-dev-02/enrollment`、无空命令框/复制按钮。

## 证伪红绿证据

- 红：`vitest_red_baseline_45f5c9a.txt` —— 临时 detached worktree @ 45f5c9a（跑完已 `git worktree remove`），覆盖新测试文件后 **5 failed | 10 passed (15)**，rc=1。红因全部为行为断言（见上表）；A1-A7 契约 + B1/B3/B4 在基线即绿（契约未重做）。
  - 环境注意：worktree 需复制 `.env*`（gitignore 排除，VITE_DEMO_PASSWORD 缺失会导致 login「密码不能为空」套件级失败，非行为红）。
- 绿：`vitest_f1_single.txt` —— 修复分支 **15 passed (15)**，rc=0。

## 四门禁（修复分支 c7e63fd，全绿）

| 门禁 | 结果 | 证据 |
|---|---|---|
| vitest 全量 | **861/861（51 files）rc=0** = 基线 857 + 新增 C1-C4 共 4 例 | vitest_full.txt |
| vue-tsc --noEmit | **rc=0**（0 error） | vue-tsc.txt |
| npm run build | **rc=0**（✓ built in 12.57s；chunk size 提示为既有 warning） | build.txt |
| eslint . | **rc=0，0 error / 8 warning（与基线持平）** | eslint.txt |

## 过程备注

- B2:318 旧断言 `toContain('容量')` 与 MAJOR-2 复审要求的新文案冲突（新文案「受管 Runtime n · 上限服务端配置（默认 3）」）——按新口径同步断言，未回退实现。
- 首次全量 vitest 出现 2 个瞬时 unhandled rejection（`requestAnimationFrame is not defined`，Vue transition leave 在 jsdom 拆卸后触发，归属 configPublishDef017.test.ts）；复跑全量 rc=0 无错误，该文件单跑 23/23 干净 → 判定为既有拆卸竞态偶发，非本卡改动引入，不在本卡范围处理（如 R2 复现可另开稳定化卡）。最终证据采用 rc=0 复跑。
- 纪律核查：只 add 本卡路径（tests/provisioningF1.test.ts、docs/evidence/w2_10_fix_finish/）；未 push；main=45ff144 未动；未改后端；未重做 56b4b0c/87ae04d 已修内容。