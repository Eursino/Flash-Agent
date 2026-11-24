# SEC-007 R2 MAJOR-1 修复日志 —— patch/delete 闸门的「有效风险级」判定失效（洗白绕过）

| 项 | 值 |
|---|---|
| 修复卡 | `t_cbb12b31`（重派自崩溃卡 `t_a0b17ddd`，该卡代码已落地在分支 `t_a0b17ddd@ae48f51`，无验收证据） |
| 审查报告 | `docs/code_review_report_sec007_r2.md` §2 MAJOR-1（`approved=false`，1 MAJOR / 3 MINOR） |
| 基线 | `main@c3cb947`（修复树已 rebase 到 `main@93bee35`，定向 + 全量在 rebase 后重跑） |
| 交付分支 | `t_cbb12b31` = `a930780`（前序实现，rebase 自 `ae48f51`）+ `645dae8`（本卡收口）+ 本日志，未 push |
| 改动模块 | `console/api/routes/resources.py`、`console/services/confirmation_service.py`、`console/services/resource_service.py`、`tests/test_sec007_r2_effective_risk.py` |
| 结论 | 闸门风险判定改为**单一事实源** `resource_service.effective_mcp_risk`：配置值 / 变更前存储值 / 缓存快照（各按自己的形状）取最大，未知形状 fail-closed 取最高风险；洗白链（降级 → 改端点/放宽白名单/换密钥 → 删除）全程 403，read_only 不误伤 |

```diff
修复前（审查 §2 探针 L_1..L_5，全部仅带 mcp:write、无 X-Confirmation-Id）：
  privileged 服 → PATCH {"risk_level":"read_only"}            → 200（闸门未触发）
               → PATCH {"settings":{"allowed_tools":["wipe_prod_db"]}} → 200
               → PATCH {"endpoint":"http://evil-mcp:9000/mcp"} → 200
               → DELETE                                        → 204（fa_mcp_servers 归 0）
  privileged 配置 + 空缓存（从未 discover）→ 同上，降级/改名/删除全部 200/204
修复后：
  同样四条请求 → 403 CONFIRMATION_REQUIRED，risk_level 仍 privileged，settings_json 逐字节未变，
  资源仍在；带凭据 → 200（降级） / 204（删除）；降级之后再删**仍需**凭据。
  read_only 服（缓存也是只读）→ PATCH 200 / DELETE 204（未过度加闸）。
```

---

## 1. 根因

`console/api/routes/resources.py::_mcp_change_needs_confirmation` 取 `settings_json.tool_cache.tools`
（**缓存快照**形状 `{name, description, risk_level, allowed}`）交给
`confirmation_service.mcp_change_is_high_risk` → `resource_service.classify_risk`，而后者只认
**MCP fetch 规格**形状 `{name, _meta|annotations: {risk_level|read_only}}`：

| 形状 | 分类器读到的风险级 | 期望 |
|---|---|---|
| fetch 规格 `{"_meta": {"risk_level": "privileged"}}` | `privileged` | `privileged` |
| 缓存快照 `{"risk_level": "privileged", "allowed": true}` | **`read_only`** | `privileged` |

于是 patch/delete 闸门实际只看配置字段 `risk_level`：把配置降级一次（降级不是高风险动作、
不需要凭据）就把保护解除了，而缓存里的 privileged 工具授权（`allowed=true`）原封不动留在库里。
`GATED_ACTIONS` 的 `mcp.server.update` / `mcp.server.delete` 对「有效风险级 = privileged」的资源
可被同一操作人单步解除 —— 正是 SEC-007 要防的单人高危变更（审计矩阵 G-22）。

## 2. 修复设计（单一事实源，形状归一化 + fail-closed）

`console/services/resource_service.py` 新增/收敛三个函数，`classify_risk` 退化为「fetch 规格专用」：

| 函数 | 形状 | 语义 |
|---|---|---|
| `tool_risk_level(tool)` | fetch 规格 | `_meta.risk_level` → `annotations.risk_level` → `read_only`/`readOnlyHint` 推断 |
| `cached_tool_risk_level(tool)` | **缓存快照** | 直接认顶层 `risk_level`（discover 当时落库的权威标签）；非法/缺失 → 若含 `_meta`/`annotations` 按规格口径、否则 **fail-closed = privileged** |
| `cached_tools_risk_level(tools)` / `worst_risk_level(*levels)` | — | 取最坏一档 |
| `effective_mcp_risk(configured, cached_tools, fetched_tools)` | 混合 | `max(配置, 缓存快照最坏档, fetch 规格最坏档)`；配置非法 → fail-closed `privileged` |

`confirmation_service.mcp_change_is_high_risk(cached_tools, resulting_risk, stored_risk=None)`
改为 `worst_risk_level(effective_mcp_risk(...), stored_risk) == "privileged"`：
**变更前的存储 `risk_level` 也参与判定**——否则「privileged 配置 + 空缓存（从未 discover）」仍可
一次无凭据 PATCH 降级，随后改端点/换密钥/删除全部失闸（二段洗白链）。

`resources.py`：`_mcp_cached_tools` 提取缓存快照；`_mcp_change_needs_confirmation` 传入
`server.risk_level` 作为存储值；`discover` 的有效风险级也纳入缓存快照（配置被降级但缓存里仍有
privileged 工具时，不得因「配置说 read_only」把发现判低）。docstring 与实现对齐（审查建议 3）。

`apply_discovery` 的快照标签改用 `fetched_tool_snapshot_level`（显式顶层 `risk_level` 优先，
否则复用 `tool_risk_level`）—— 修 MINOR-1：用 `annotations.risk_level` 声明 privileged 的工具
不再被记成 `read_only`（原先缓存标签与闸门口径漂移，且例行刷新会被永久判成「新增 privileged」而反复要凭据）。

**未知形状一律 fail-closed**：非 dict / 缺 `risk_level` / 非法 `risk_level` 的缓存项按
`privileged` 处理（多要一次凭据是可接受的代价，把 privileged 判低不可接受）。

## 3. 效果断言（自建探针，修复树 vs 基线树，同一脚本）

探针：`docs/evidence/sec007_r2_fix/probe_sec007_effect.py`（观测脚本，仅取证，不进测试收集）；真实 FastAPI app + 真实 alembic 迁移库；
所有 PATCH/DELETE **不带任何** `X-Confirmation-Id` / `X-Confirm-Token`。

| 场景（仅 `mcp:write`） | 基线 `c3cb947` | 修复树 `645dae8` |
|---|---|---|
| A 洗白态（配置 read_only + 缓存 privileged）：改端点 | 200 | **403** |
| A：放宽 `allowed_tools` 授权 privileged 工具 | 200 | **403** |
| A：改名 | 200 | **403** |
| A：DELETE | 204（行已删） | **403**（行仍在，`settings_json` 逐字节未变） |
| A：带凭据改端点 | 404（资源已被删） | **200** |
| B privileged 配置 + 缓存 privileged：降级 | 200 | **403**（`risk_level` 仍 privileged） |
| B：DELETE | 204 | **403** |
| B：带凭据降级 | 404（已删） | **200**（`risk_level=read_only`） |
| B：降级后 DELETE（无凭据） | 404 | **403**（缓存 privileged 仍生效） |
| B：降级后 DELETE（带凭据） | 404 | **204** |
| C read_only 服（缓存只读）：PATCH / DELETE | 200 / 204 | 200 / 204（不误伤） |
| E privileged 配置 + **空缓存**：降级 / 改名 / DELETE | 200 / 200 / 204 | **403 / 403 / 403** |
| D 缓存项形状不可识别（缺 / 非法 `risk_level`）：PATCH | 200 / 200 | **403 / 403** |

`E` 组是本卡追加的收口（前序实现只看「变更后值 + 缓存」，空缓存时降级仍可无凭据完成）。
`D` 组同时验证：DB 的 `CHECK (risk_level IN (...))` 是落库前的第一道防线，服务端归化是第二道。

## 4. 用例

`tests/test_sec007_r2_effective_risk.py` 新增 7 例（审查报告 §2「修复后需补用例」三条 + 本卡 1 条 +
MINOR-1 一条 + 不误伤一条）：

1. `test_patch_downgrade_with_privileged_cache_requires_confirmation`（L_1..L_5 转正：降级/改端点/放宽
   白名单/删除全 403 且写前拦截；带凭据降级 200；降级后再删仍需凭据、带凭据 204）
2. `test_delete_after_privileged_cache_requires_confirmation`（历史洗白态 DELETE 403 → 带凭据 204）
3. `test_patch_with_unrecognized_cache_shape_fails_closed`（缺 / 非法 `risk_level` → 403）
4. `test_privileged_config_downgrade_gated_without_any_cache`（**本卡**：空缓存降级 403、写前拦截、
   带凭据降级 200 且随后恢复正常不加闸）
5. `test_read_only_mcp_patch_and_delete_stay_ungated`（不误伤）
6. `test_cached_snapshot_risk_is_honored`（快照形状与 fetch 规格形状对同一工具给出同一风险级；
   未知形状 fail-closed；空缓存不误伤）
7. `test_discover_annotations_risk_labels_cache_and_refresh_ungated`（MINOR-1：`annotations` 口径
   写进快照标签，且第二次刷新不再要求凭据）

基线树上该文件 **5 failed / 1 passed**（即第 5 例「不误伤」在修复前也通过）；
修复树 `tests/test_sec007_r2_effective_risk.py` + `tests/test_sec007_confirmation_gate.py` = **31 passed**。

## 5. 未改的面（契约/迁移/行为面）

- **无新增/改动路由**，`docs/contracts/openapi.json` 无需重导；`discover` 的凭据头仍从
  `request.headers` 读取（不声明成 `Header(...)`），operation spec 不变。
- **无迁移**：只读 `fa_mcp_servers.risk_level` / `settings_json.tool_cache`，表结构不变。
- **无新增 `GATED_ACTIONS`**：patch 仍登记 `mcp.server.update`、delete 仍 `mcp.server.delete`，
  intent 形状不变（`{"server_id", "changes"}` / `{}`），前端无需改动。
- **未改变「何时需要凭据」的既有正面口径**：privileged server 的例行 discover 刷新（工具集未变）
  仍免凭据；低风险发现完全不加闸。唯一收紧处：privileged 资源的任何未确认 patch（含改端点/改名/
  降级/放宽白名单）现在都要凭据——这是本 MAJOR 的验收口径本身。
- 幂等/一次性语义沿用 R1：执行即 `consume`、审计带确认人、重放 409（既有 24 例回归全绿）。

## 6. 验证

- 定向：`tests/test_sec007_r2_effective_risk.py` + `tests/test_sec007_confirmation_gate.py` → 31 passed。
- 全量：见 §7（`-o addopts=""` + `--junitxml` 权威计数，输出重定向只读 tail）。
- 环境：本卡未启动任何容器；仅在隔离 worktree（`wt-sec007r2-fix` / `wt-sec007r2-base`）内运行，
  未改动共享工作区其它卡的未提交文件。

## 7. 全量 pytest 结果

修复树（`645dae8`，已 rebase 到 `main@93bee35`；`-o addopts="" --junitxml` 权威计数，输出重定向后只读 tail）：

```text
collected 989 / passed 987 / failed 0 / errors 0 / skipped 2 / exit 0  (456.72s)
============ 987 passed, 2 skipped, 1 warning in 456.72s (0:07:36) ============
```

（rebase 前在 `main@c3cb947` 上的全量同样全绿：collected 981 / passed 979 / failed 0 / skipped 2。）

含 `tests/test_sec007_confirmation_gate.py`（24 例，R1 闸门语义零回归）、
`tests/test_sec007_r2_effective_risk.py`（7 例新用例）、`tests/test_sec005_audit_before_after.py`、
`tests/test_openapi_contract_sync.py`（未改路由，契约仍同步）。

证据：`docs/evidence/sec007_r2_fix/`（探针脚本 + 基线/修复树 PROBE 观测 + 全量统计）。
