# 工程日志 · v1.3.1 INTEGRATE（三分支集成 + 统一契约 + 清账 6 MINOR）

- **卡片**：`t_157414cf`（INTEGRATE-BE）
- **分支**：`v1.3.1/integrate`（从 `origin/main@79e1dcb`，独立 worktree；**未 push、未动 main**）
- **集成对象**：`v1.3.1/audit-fix@bc207d4`、`v1.3.1/wecom-secret-ref@603e6be`、`v1.3.1/http-channel-catalog@5aea579`
- **证据包**：`docs/evidence/v131_integrate/`
- **执行时间**：2026-11-30（UTC）

## 1. 决策与理由

### 1.1 三次 `--no-ff` 合入零冲突，契约以「合并后代码重导」为准

三条分支改不同模块（审计出口 / 密钥解析 / 工具目录），git 并集即语义并集。唯一潜在冲突
是 `docs/contracts/openapi.json`：git 的文本并集**恰好等于**重导结果（`sort_keys=True`，
三处增量键互不相邻），因此没有出现「保留哪一边」的取舍。仍按纪律**用合并后的代码重导**，
不信文本合并：`113 paths`，三副本 md5 `394b7223ab45934833013528900f40e2`。

**项目级副本漂移是本卡要消灭的东西**：集成前项目级副本是 `5ef05f3b…`（secret-ref 卡的
112 paths 版本，缺 audit-fix 的路径增量），全量矩阵里唯一的红就是这条漂移断言。统一后转绿。

### 1.2 交集用例只断言「组合语义」，不复述分支单点用例

三条线各自的单点用例已经存在且都通过。组合风险在三处交汇：

1. 凭据注入面（`CONFIG_FETCH` 的 `secrets` map）与目录面（`build_channel_tool_payloads`）
   吃的是**同一份 body** —— 如果任一侧改了 body 形态（例如为了注入把 settings 拍平/加明文），
   另一侧会静默降级；
2. fail-closed 有三条独立闸门（引用解析 / 写面 / 设备凭据审计），任一条被「为了联调方便」
   放松，另两条都发现不了；
3. 决策审计是**旁路**：工具目录在/不在、凭据来源是 ref 还是 env，都不该影响「谁批准了什么」。

因此组合用例把三面钉在同一个场景里：一份 `CONFIG_FETCH` body → 目录 → 长连接 → 卡片决策
→ Console 审计落库。变异证明它对三个特性**各自**敏感（MUT-A/B/C/D，见证据 §4）。

### 1.3 MINOR 的处理口径（6/6）

- **S-1 文档**：只写事实边界（`rotate` 不产生下发），不承诺「rotate 即生效」——后者要动
  `rotate_secret` 后的 desired 重推，涉及灰度/锁序，属独立立项。
- **S-2 删除守卫**：`secret_referrers()` 增扫**活通道行**的 `settings.bot_secret_ref`。
  **不扫已发布版本 body**：生效配置的 `channels` 段由 `channels_section()` 按 Runtime 归属
  从通道行现拼（模板/版本里的通道段被整体覆盖或剔除，见 `apply_runtime_sections` docstring），
  所以「删了会不会 409」的判定源就是通道行；扫版本 body 只会把历史版本变成永久删除障碍。
  引用类型沿用 `channel`（契约 `SecretReferrerOut.resource_type` 的枚举不变，不动前端）。
- **S-3 导入**：只在**导入**路径宽松（warning + 置空），写入侧仍硬 400 —— 宽松口径不能变成
  新写入的默认，否则「ref 写错」会在建通道时静默通过。
- **H-1 默认值**：`write_tools_enabled` 默认 `True → False`。产品路径 `_channel_runner` 一直
  显式传参，所以行为不变；改的是**未来新调用方**的安全默认。存量两条用例原先依赖旧默认
  （`test_module_catalog_write_tool_follows_allow_write`、`test_http_tools_respect_allowed_and_denied`、
  `test_module_level_no_registry_dependency`），已改为显式传参，并新增
  `test_write_tool_gate_default_is_fail_closed` 锁住新默认。
- **H-2/H-3**：纯文档修正（docstring / 证据口径），不改行为。

## 2. 改动清单（产品面）

| 文件 | 改动 |
|---|---|
| `console/services/secret_service.py` | `secret_referrers()` 增扫 `settings.bot_secret_ref`（名称/id）；新增 `_channel_settings_referrers()` 与 `_CHANNEL_SETTINGS_REF_KEYS` |
| `console/services/export_service.py` | 导入路径 `_resolve_channel_settings_secret_refs()`：缺密钥 → warning + 置空（S-3） |
| `runtime/channel_tools.py` | `write_tools_enabled` 默认 `False`（两处）+ docstring 同名去重口径修正（H-1/H-2） |
| `docs/deployment/07_config_secrets.md` | §4.1 增「轮换的传播面」；§5.4 增 rotate 边界；§5.5 增删除守卫覆盖 `bot_secret_ref`（S-1/S-2） |
| `docs/evidence/v131_http_channel_catalog/README.md` | §3 基线红数口径修正（含 2 条签名错 → 行为化基线 7 红）（H-3） |
| `docs/evidence/v131_wecom_secret_ref/README.md` | 「轮换重建」补传播面限定（S-1） |
| `docs/contracts/openapi.json` | 合并后重导（113 paths，`394b7223…`） |
| `tests/test_v131_integrate_combo.py` | 新增 3 例交集用例 |
| `tests/test_v131_integrate_minor.py` | 新增 5 例 MINOR 回归 |

## 3. 门禁

| 门禁 | 结果 |
|---|---|
| 交集证伪（基线 `26d4ebc` A/B） | 7 failed / 1 passed → **8 passed** |
| 单点变异 | MUT-A 1F（审计）/ MUT-B 1F（回落 env）/ MUT-C 7F（写面闸门）/ MUT-D 1F（默认值） |
| 定向回归 | **146 passed / 0 failed**（79.99s） |
| 全量 PG 矩阵 | **2600 collected / 2599 passed / 1 skipped / 0 failed / 0 errors**（1379.52s，`MATRIX_EXIT=0`） |
| 契约三副本 | md5 `394b7223ab45934833013528900f40e2` ×3（113 paths） |
| 凭据真实值 | 6 个真值 × 41 个文件 → **hits=0** |

## 4. 纪律与边界

- 检查点提交：`8c70eef` / `bb4ecf1` / `26d4ebc`（三次 merge）→ `719e38a`（6 MINOR）→
  `b01d261`（用例）→ 本提交（证据 + 工程日志）。只 `git add` 本卡路径，未 `add -A`。
- 除本卡 worktree 外只写了**两个共享面**：项目级 `docs/contracts/openapi.json`（契约统一）
  与项目级 `docs/deployment/07_config_secrets.md`（部署文档同步）；FE 仓库只同步了
  `tests/contract-snapshot/openapi.json` 的**字节**（未提交，FE 工作树另有兄弟卡未提交改动）。
- 基线 worktree（`scratch/base_minor`）跑完即 `git worktree remove`。
- **未 push、未动 main**（main 仍 `32d42f4`，本地落后 origin/main 55 个提交，符合「lead 核验后
  FF 推送」的约定）。
