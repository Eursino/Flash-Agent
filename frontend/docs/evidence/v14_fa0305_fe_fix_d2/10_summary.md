# D2 收尾交付摘要（t_da705439）

- 分支 `v1.4/fa03-05-fe`（复用 worktree `.worktrees/v14-fe`），基线 **`cc52dc8`**（未 push、main 未动）
- 权威锚点：`/opt/data/projects/flash-agent/docs/code_review_report_fe_fa0305_delta_d2.md`（approved=true，0 BLOCKER / 0 MAJOR / **1 新 MINOR** + INFO-2）
- 实现提交与证据提交哈希见 `git log`（本目录随证据提交入库）
- 后端取证 HEAD：`ffdd00f10dfb35efd4a421bf501717e0618d20c3`（只读，未改后端/契约）

## 交付范围（2 项全部完成）

| # | 项 | 落地 |
|---|---|---|
| 1 | **D2-MINOR-1** provider-presets token 单位/越界族 code | `src/mocks/handlers/resources.ts` 新增 `providerFormError()`（`:403-410`）；POST `:1125` / PATCH `:1273` 由 `fail(400,'VALIDATION_ERROR','表单校验失败',errors)` 改为**按实机分派**：非 token 族错误存在 → 仍 `VALIDATION_ERROR`（Pydantic 先行），仅 token 族（`max_tokens` / `context_window_tokens`）→ **`INVALID_PROVIDER_OPTION`**；`message` 与 `details` 形状零改动。`tests/tokenUnitsGolden.test.ts:260-275` `expect(err?.code)` 同步 + **新增 4 条守卫** |
| 2 | **D2-INFO-2** `POST /secret-bindings` | `resources.ts:2025` 绑定目标密钥不存在：`fail(400,'VALIDATION_ERROR','Secret 不存在')` → **`fail(404,'SECRET_NOT_FOUND','Secret 不存在')`**（后端 `secret_service.py:259-263` 实机 404，触发条件 = `db.get(Secret, secret_id) is None`）；`tests/secretReferrers.test.ts` **新增 2 条守卫**（404 断言 + 已存在密钥对照） |

## 关键数字

- **改动面**：3 文件 **+129 / −6**（`resources.ts` +28/−3；`tests/tokenUnitsGolden.test.ts` +65/−3；`tests/secretReferrers.test.ts` +36/−0）；生产组件 / 视图 / util / api / store / 契约 / 生成类型 **零 diff**
- **变异承重 3/3 CAUGHT**（`02_mutation_summary.txt`，工作区临时改写 + 逐次 sha256 还原 `RESTORED_IDENTICAL=True`）：
  - M-D2a token 族 code 回退 `INVALID_PROVIDER_OPTION→VALIDATION_ERROR` → `3 failed | 120 passed`（仅 3 条 token 守卫红）
  - M-D2b secret-bindings `404 SECRET_NOT_FOUND → 400 VALIDATION_ERROR` → `1 failed | 122 passed`（仅该条红）
  - M-D2c 一刀切（全映射 `INVALID_PROVIDER_OPTION`）→ `2 failed | 121 passed`（仅 2 条非 token 族守卫红）
  - 基线 / 还原后定向复跑均 `123 passed`；基线 sha256 `d8fb55d0caef2063…` 与终态一致（`FINAL_IDENTICAL=True`）
- **三门禁全绿（最终提交树实跑）**：
  - `npm run typecheck` rc=0（`04_typecheck.txt`）
  - 全量 `npx vitest run`：**72 文件 / 1323 passed**（基线 1317，+6 新守卫，零回归）rc=0（`03_vitest_full.txt`）
  - `npm run build` rc=0（13.77s，`05_build.txt`）
  - eslint：改动 3 文件 **0 problems**（`06_eslint_changed.txt`）；全量 **0 errors / 8 warnings**（全部基线既有，`07_eslint_full.txt`）
- **契约零 diff**：`docs/contracts` / `tests/contract-snapshot` / `src/api/generated` 均无改动；受管副本 MD5 恒 `724f75dd4151b79c39a462e064b8e5e0`（`08_diff_and_contract.txt`）
- **存量不回退**：`src/`、`tests/` 的 `fail(422` = **0**；D1 的 32 处 400 收敛与 3 条守卫未动
- **凭据扫描**：敏感 needle（真实 `.env` 值）+ 通用形态 → **0 命中 ALL_CLEAN**（`11_credentials.txt`）

## 已知限制（如实登记，均超出本卡「2 项错误码口径」边界，未越卡修改）

1. `timeout_ms` / `temperature` 越界或类型错：后端 `_range`（`resource_service.py:431` / `:433`）同样返回 400 `INVALID_PROVIDER_OPTION`；mock 仍回 `VALIDATION_ERROR`。**非 token 族**，按卡面边界未纳入。
2. `base_url` 非空但不合 URL 策略（非 http(s) / 内嵌凭据 / 带 query·fragment / 链路本地）：后端 `url_policy.py:68-93` 返回 400 `INVALID_URL` / `URL_TOO_LONG`；mock 仍归 `VALIDATION_ERROR`（空串 / 超长走 Pydantic，与实机一致）。
3. 未知 option 键（后端 `:415-420` `INVALID_PROVIDER_OPTION`）与 `extra_params` 受管字段（`:492` `PROVIDER_EXTRA_PARAM_REJECTED`）：mock 未实现这两类校验。
4. 同名预设：后端 `resource_service.py:502-503` → 409 `PROVIDER_NAME_TAKEN`；mock 仍为 409 `DUPLICATE`。
5. `POST /secret-bindings` 404 文案：mock 保持既有「Secret 不存在」，后端为「密钥不存在」——本卡只对齐状态码与错误码。
6. `max_tokens > context_window_tokens` 为 mock-only 更严规则（后端无此规则）；该键属 token 族，随分派取 `INVALID_PROVIDER_OPTION`。
7. 既有登记（不在本卡范围）：`admin.ts:110` `LAST_ADMIN` mock-only 更严规则 + mock 专有 code；`device.ts:53` mock 字段 `device_id` 与后端 `DeviceRotationRequest`（`device_type` / `device_credential`）不同名。

## 产物

- 证据目录：`docs/evidence/v14_fa0305_fe_fix_d2/`
  `01_targeted_after.txt` / `02_mutation_summary.txt`（+ `02_mutation_*.txt` 逐次原始输出）/ `03_vitest_full.txt` / `04_typecheck.txt` / `05_build.txt` / `06_eslint_changed.txt` / `07_eslint_full.txt` / `08_diff_and_contract.txt` / `09_backend_alignment.md` / `10_summary.md` / `11_credentials.txt`
- 工程日志：`docs/project_engineering_log.md`（同日新增 D2 条目）
