# v1.3.1 INTEGRATE 证据包（t_157414cf）

三分支集成合入 + 统一契约 + 清账 6 MINOR。基线 `origin/main` = **`79e1dcb`**；
集成分支 `v1.3.1/integrate`（独立 worktree，`main` 未动，未 push）。

## 1. 集成对象与合并结果

| 分支 | 头部 | 合入提交 | 冲突 |
|---|---|---|---|
| `v1.3.1/audit-fix`（审计出口 P2-1 + P3-2） | `bc207d4` | `8c70eef` | 无 |
| `v1.3.1/wecom-secret-ref`（bot_secret_ref 动态注入） | `603e6be` | `bb4ecf1` | 无 |
| `v1.3.1/http-channel-catalog`（目录 http 同源） | `5aea579` | `26d4ebc` | 无 |

三次 `git merge --no-ff` **零冲突**（三者改不同模块：审计出口 / 密钥解析 / 工具目录；
`docs/contracts/openapi.json` 的文本并集恰好等于重导结果，见 §2）。后续本卡提交：

- `719e38a` 6 MINOR 清账（代码 + 用例 + 文档）
- `b01d261` 交集用例 + 3 条 secret-ref MINOR 回归

## 2. 统一契约（合并后代码重导，三副本一致）

```
$ PYTHONPATH=$PWD python scripts/export_openapi.py \
    --output /opt/data/projects/flash-agent/docs/contracts/openapi.json \
    --repo-output docs/contracts/openapi.json
wrote .../docs/contracts/openapi.json (113 paths)
wrote .../worktrees/t_157414cf/docs/contracts/openapi.json (113 paths)
```

| 副本 | 路径 | md5 |
|---|---|---|
| 仓库副本 | `<repo>/docs/contracts/openapi.json` | `394b7223ab45934833013528900f40e2` |
| 项目级副本 | `/opt/data/projects/flash-agent/docs/contracts/openapi.json` | `394b7223ab45934833013528900f40e2` |
| 前端镜像源 | `frontend/flash-agent-frontend/tests/contract-snapshot/openapi.json` | `394b7223ab45934833013528900f40e2` |

- **paths = 113**（= audit-fix 的 113 并集；`bot_secret_ref` / `decided_via` / `executed_at`
  三处增量同时在契约里）。
- 消除项目级副本漂移：集成前项目级副本 = `5ef05f3b…`（secret-ref 卡的 112 paths 版本），
  与本分支代码不一致；现三副本逐字节相同（`raw/contract_md5.txt`）。
- 前端镜像源同步为同一字节（未提交到 FE 仓库：FE 工作树正被兄弟卡占用，见 §7）。

## 3. 交集用例（audit × secret-ref × http-catalog）

`tests/test_v131_integrate_combo.py`（3 例）——只断言**组合语义**，不重复分支单点用例：

1. `test_combo_fetch_body_drives_injection_catalog_and_connection`
   Console `CONFIG_FETCH` 的一份 body 同时满足三面：`channels[].settings.bot_secret_ref`
   只有引用名 + 明文只在一次性 `secrets` map → **同一份 body** 进目录得
   `http_request` 且写工具受闸门 → **同一份 body** 进 ChannelManager 在**空容器 env** 下
   真建连长连接（真实 ws 协议 Mock，`subscribes=1`），明细不进快照。
2. `test_combo_unresolved_ref_keeps_three_fail_closed`
   引用解析不到 → Console `CONFIG_INVALID`（下发前 409）+ Runtime `credential_missing`
   （`last_error=SECRET_REF_UNRESOLVED:ghost-ref`，容器 env 里的诱饵值**不被采用**）
   + 写面未声明时目录仍不给写工具 —— 三条 fail-closed 同时成立、互不推翻。
3. `test_combo_card_decision_audit_lands_console_for_ref_channel`
   用**同一份 ref 形态 settings** 建 `WeComChannel` → 卡片点击 `approve` →
   `ChannelDecisionAuditClient` **真实打到 Console ASGI app**（设备凭据）→
   `fa_audit_events` 一行，`detail.source=wecom_card`、`decided_by=alice`、
   `channel_id=ch-combo`（通道名 → Console 通道 id 映射），明文不入审计。

配套 `tests/test_v131_integrate_minor.py`（5 例）覆盖 3 条 secret-ref MINOR 的回归面
（引用清单/删除守卫覆盖 `settings.bot_secret_ref`、按密钥 id 写法同样命中、删除被拦下后
`CONFIG_FETCH` 仍成功、导入缺密钥降级 warning + 置空、导入有密钥时引用保留）。

## 4. 证伪（真实执行）

A/B：基线 = 合并后、清账前（`26d4ebc`，含三分支未修 MINOR 的状态），把本卡两个新用例文件
拷入基线 worktree 同命令跑。

```
基线 26d4ebc : 7 failed / 1 passed   (raw/ab_baseline_26d4ebc.log)
修复 HEAD    : 8 passed (3 combo + 5 minor)   (raw/combo_fixed.log / raw/minor_fixed.log)
```

基线红的构成：3 例交集用（写面 fail-open 默认值 + 引用清单缺口 + 导入硬 400）、
4 例 MINOR 回归（`referrers` 名称/id 两条、删除后 CONFIG_FETCH、导入降级）；
唯一绿 = `test_import_keeps_bot_secret_ref_when_secret_exists`（行为本就正确，属护栏）。

单点变异（每条改一处，跑完 `git checkout --` 复原）：

| 变异 | 结果 | 日志 |
|---|---|---|
| MUT-A 决策审计出口失效（`if True: return`） | **1 failed**（审计落库用例） | `raw/mut_a_audit_gate.log` |
| MUT-B ref 解析失败回落 `secret_env` | **1 failed**（fail-closed 用例） | `raw/mut_b_secret_fallback.log` |
| MUT-C 目录写面闸门失效 | **7 failed**（combo + catalog 5 例） | `raw/mut_c_write_gate.log` |
| MUT-D `write_tools_enabled` 默认回 `True` | **1 failed**（新护栏用例） | `raw/mut_d_default_fail_open.log` |

## 5. 门禁数字（本卡亲跑）

| 门禁 | 结果 |
|---|---|
| 定向回归（12 个相关套件：catalog / secret-ref / audit / combo / minor / F3 卡片 / DEF-016 / 治理导入导出 / wecom wiring / 工具链审计 / 契约同步 ×2） | **146 passed / 0 failed**（79.99s）`raw/targeted_regression.log` |
| **全量 PG 矩阵**（`-m "not sqlite_only"`，每用例独立 schema） | **2600 collected / 2599 passed / 1 skipped / 0 failed / 0 errors**（1379.52s，`MATRIX_EXIT=0`）`raw/full_pg_matrix.log` |
| 契约三副本 md5 | 一致 `394b7223…`（113 paths） |
| 凭据真实值 | `secret_values=6`（真值集合非空，扫描有效）→ **hits=0**（41 个文件）`raw/credential_scan.txt` |

唯一 skip = `test_fs_guard` 符号位（64 位平台边界，历史同 skip）。
`test_openapi_contract_sync` 的**项目级副本**断言在集成前是唯一红（漂移），本卡统一后转绿。

## 6. MINOR 清账对照（6/6）

| # | 来源 | 处理 | 位置 |
|---|---|---|---|
| S-1 | secret-ref MINOR-1 | 轮换传播面写清：`rotate` 不产生下发，必须发布/下发一次配置；`reapply` 同版本不开单 | `docs/deployment/07_config_secrets.md` §4.1/§5.4、证据 README §1 表 |
| S-2 | secret-ref MINOR-2 | `secret_referrers()` 增扫 `channels[].settings.bot_secret_ref`（名称/id 两种写法）→ 引用清单与删除守卫同源，删除 409 | `console/services/secret_service.py` |
| S-3 | secret-ref MINOR-3 | 导入路径对 `bot_secret_ref` 降级 warning + 置空（与通道级 `secret_ref` 同口径），不再整包硬 400 | `console/services/export_service.py` |
| H-1 | http-catalog MINOR-1 | `http_tool_specs` / `build_channel_tool_payloads` 的 `write_tools_enabled` 默认 **`True` → `False`**（fail-closed，与 `/v1/execute` 同向） | `runtime/channel_tools.py` |
| H-2 | http-catalog MINOR-2 | docstring 自相矛盾修正：HTTP 同名条目由模块权威构造并覆盖调用方；其余内置工具注册表优先 | 同上 |
| H-3 | http-catalog MINOR-3 | 证据口径修正：基线 6 红含 2 条签名错，行为化基线为 7 红 | `docs/evidence/v131_http_channel_catalog/README.md` §3 |

## 7. 边界与交接

- **未 push、未动 main**：`v1.3.1/integrate` 停在本地，等 lead 核验后 FF 推送。
- **前端镜像源**：`tests/contract-snapshot/openapi.json` 已同步为同一字节，但**未在 FE 仓库提交**
  （FE 工作树当时有兄弟卡未提交改动：`docs/deployment/07_config_secrets.md` 等）；由 FE 侧
  随其提交落盘。项目级 `docs/deployment/07_config_secrets.md` 已同步本卡文字（`b70d57f5…`）。
- 宿主机临时 worktree/临时目录：仅 `scratch` 下的基线 worktree（已 `git worktree remove`）。
