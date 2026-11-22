# DEF-017 B-1 后端修复快审 R2（新库首访 `config:effective` 并发 500）

- **审查卡**：`t_e7857e34`（backend_reviewer）
- **修复卡**：`t_7bcf497a`（backend_dev）
- **审查对象**：后端仓库 `backend/flash-agent-backend`，`9cd3c83` 之后 2 个本地 commit
  - `08a5142` fix(config)：`console/db/base.py` +10、`console/services/config_service.py` +84/-9、探针 313 行、用例 232 行
  - `2405f2b` docs(DEF-017 B-1)：修复日志 + 证据 `docs/evidence/def017r2_first_hit/`
- **审查方式**：只读 + 独立亲跑（**不采信实现方自报**）；未改动仓库任何源码，未 push
- **环境**：Python 3.13.5 / SQLAlchemy 2.1.9 / FastAPI 0.165.0 / Alembic 1.20.1 / 16 vCPU / 本地盘 SQLite（WAL）
- **结论**：**approved = true** ｜ 0 BLOCKER / 0 MAJOR / **2 MINOR** / 4 INFO / security_issues = 0

---

## 1. 审查方法（全部自建探针、真实装配）

| 探针 | 装配 | 覆盖 |
| --- | --- | --- |
| A `probe_http_race.py` | 真 Alembic 迁移库（6 个迁移到 head）+ 真 `create_app` + 真 uvicorn（真 TCP）+ 真登录/CSRF/RBAC | 新库首访 `config:diff` + `config:effective` 并发（2 / 20 / 40 路） |
| B `probe_write_path.py` | 同上 + 真一次性注册令牌 | 写请求（已持写闸）路径：`POST /api/v1/enroll/runtime` → `ensure_runtime_desired` → 懒初始化 |
| C `probe_gate_semantics.py` | 真 engine + 真 `GatedSession` | 写闸语义 6 场景（只读会话 / 写会话 / Connection 绑定 / 反例 / 8 路并发 / 异常路径） |
| D `probe_cross_process.py` | 2 个**独立进程**各自 engine，同一 SQLite 文件 | 跨进程并发首访（8 轮） |
| F `probe_publish_chain.py` | 真 HTTP + 真 RBAC | 配置发布链路抽查（建模板 → 建版本 → 校验 → 发布 → 生效 → diff → apply） |
| H `probe_edges.py` | 真 HTTP + 真写闸 | H1 兜底掩蔽、H2 写闸被长期占用时的降级行为 |
| 变异 | `git archive 9cd3c83` 导出到 scratch（**不动仓库**） | 改前对照：自有探针 + 本卡新增用例在旧代码上的表现 |

探针脚本位置（审查方 scratch，未入库）：
`/opt/data/profiles/backend_reviewer/cache/scratch/def017r2/`；所有探针的临时库在 `finally` / `shutil.rmtree` 里删除，未留下进程与容器。

---

## 2. 卡面 / 修复日志声明 核销表

| # | 声明（卡面 / `fix_log_…20261122.md` §3） | 审查方独立结论 | 独立证据 |
| --- | --- | --- | --- |
| A | 改前 20/20 轮各 1 条 500（`IntegrityError`） | **核销：成立** | 自有探针在 `9cd3c83` 上跑 20 轮 ×2 并发：`{500:20, 200:20}`，20/20 轮有失败，错误码 `INTERNAL_ERROR`「数据库错误」；每轮末仍是 1 份公司默认（回滚干净） |
| B | 改后 100 轮 ×2 = 200/200 全 200 | **核销：成立（并独立加跑到 60 轮×2 / 20 路 / 40 路）** | 自有探针 A：60 轮×2 并发 + 12 次并发写 = 132 请求，**0 失败**；20 路×4 轮=80 请求 0 失败；40 路×3 轮=120 请求 0 失败 |
| C | 首访响应自带 1 个 global 层（不是「200 但空」） | **核销：成立** | 60 轮每轮 effective `layers=1, scopes=['global'], name=company-default`；diff 每轮 4 条 change |
| D | 幂等：只建 1 份公司默认 | **核销：成立** | 60 轮每轮 round 末计数 `{global_templates:1, templates:1, versions:1, published:1, assignments:1}`；`inplace` 创建 60 次（每轮恰 1 次赢家） |
| E | 改前新用例 4 failed / 2 passed | **核销：成立** | 把本卡新增用例拷到 `9cd3c83` 副本上跑：`4 failed, 2 passed in 3.12s`（与 `pytest_race_before.log` 一致） |
| F | 写请求路径仍就地创建、不死锁 | **核销：成立** | 探针 B：真 `POST /enroll/runtime` → 201（0.185s），懒初始化调用方 = `ensure_company_default`（就地），`_ensure_company_default_locked` 调用 0 次，新建 sessionmaker 0 次，`desired_version_id` 指向新建版本；探针 C-S2/C-S4 同结论 |
| G | 只读请求不再写库（C-02 护栏干净） | **核销：成立** | 60 轮 HTTP 全程 `read request performed write` 告警 **0 条**；探针 C-S1：`WRITE_SEEN_KEY=False`、`holds_write_gate=False`、懒初始化只多开 1 个会话 |
| H | 全量 pytest 651 passed / 1 skipped | **核销：成立** | 本机全量独立复跑：`652 tests collected`；同一仓库再跑一次（输出重定向只读 tail）：**`651 passed, 1 skipped, 1 warning in 219.63s`，`PYTEST_EXIT=0`**（与 `junit_full.xml` `tests=652 failures=0 errors=0 skipped=1` 一致） |
| I | 配置链路不回归 | **核销：成立（独立端到端）** | 探针 F：建模板 201 → 建版本 201 → 校验 200 `valid=true` → 发布 200 → 生效 `layers=['global','runtime']` 且覆盖值 `runner.max_model_calls=3` 生效 → diff 4 条 → `config:apply` 202；公司默认仍 1 份 |
| J | 证据文件与日志数字自洽 | **核销：成立** | 逐文件解析 `probe_after.json`(100 轮/200 请求/0 失败/层数=1/change=4/计数 1,1,1)、`probe_before.json`(20 轮/{500:20,200:20})、`junit_*.xml`、三份 pytest 日志：**全部与声明逐位一致（0 处不符）** |
| K | 跨进程（多实例同库）不会 500 | **核销：成立（补证）** | 探针 D：2 个独立进程 × 8 轮（每轮先打回 0 模板）→ **16/16 成功、每个都拿到 1 层、末态 1/1/1**，最长 62ms |
| L | 性能：首访多一次短写事务（毫秒级） | **核销：成立** | 懒初始化临界区实测 **p50 11.2ms / max 150.4ms**；同时并发的写请求（`POST /runtime-groups`）**31–47ms 全部 201**（未被饿死） |

> 结论：卡面与修复日志的**每一处数字都可核销**，无夸大、无伪造迹象；两个 commit 的改动面与描述一致（源码仅 2 个文件），工作树干净。

---

## 3. 重点项独立结论

### 3.1 新库首访并发（≥50 轮×2）零 500、公司默认恒 1 份 —— **通过**

- 60 轮 × 2 并发（diff+effective，与前端 `onTabChange` 同序）：**120/120 GET 均 200**，零 500、零 503、零传输错误。
- 每轮 `effective` 都自带 `layers=1`（scope=global，name=company-default），`diff` 都算出 4 条 change —— 「500 换成 200 但空」这种次生缺陷**不存在**。
- 每轮末公司默认**恰 1 份**（模板/版本/已发布/assignment 各 1），无重复、无半截链。
- 压到连接边界（uvicorn 同步线程池默认 40）：20 路 ×4 轮、40 路 ×3 轮**全部 200**，无 pool timeout。

### 3.2 写闸语义不被破坏 —— **通过**

| 检查 | 结果 |
| --- | --- |
| 只读首访不在调用方会话里写库 | `WRITE_SEEN_KEY=False`、`holds_write_gate=False`、`read request performed write` 告警 0 条 |
| 只读首访只多开 **1** 个短会话 | `create_session_factory` 调用 1 次（调用方 `_ensure_company_default_locked`），锁定分支只在首访赢家执行 |
| 短写事务确实是「短」 | 临界区 p50 **11.2ms**、max **150.4ms**（含创建模板/版本/校验/发布/assignment） |
| 不长期占闸、不饿死写请求 | 与首访同时发出的 12 个真实写请求 **全部 201，31–47ms** |
| 闸不泄漏 | 每轮末 `_WRITE_GATE.locked() is False`；探针 C-S1/S2/S5/S6 均确认 |
| 例外路径放闸 | 注入异常后闸**立即释放**、库无半截状态（计数回到 0），随后重试可建成 1 份 |
| 写请求（已持闸）就地创建 | `enroll` 真实写请求零死锁、零额外会话、`desired` 正确指向新版本 |
| 8 路并发只读首访 | 8/8 成功、层数全 1、只建 1 份、max 81ms |
| 写闸被占时的降级 | 首访 GET 返回 **503 `DB_BUSY`（retryable，0.47s）**，闸释放后重试 200 且带 1 层（**不是**挂死、**不是** 500） |

### 3.3 全量 pytest / 发布链路抽查 —— **通过**

- 全量一次（输出重定向只读 tail）：`652 collected`；独立复跑结果 **`651 passed, 1 skipped, 1 warning in 219.63s`，`PYTEST_EXIT=0`**（= 实现方证据 651 passed / 1 skipped，逐位一致）。
- 发布链路抽查（探针 F）：建模板 → 建版本 → 校验 → 发布 → 生效（2 层、覆盖值生效）→ diff → apply 202，全链路无回归；未新增/改端点，响应形状未变（`docs/contracts/openapi.json` 未在 diff 内）。

---

## 4. 新发现问题（分级）

### MINOR-01 `IntegrityError` 兜底会掩蔽「非竞态」的约束错误 → 首访可返回 200 但空 layers

**位置**：`console/services/config_service.py:666-674`（`_ensure_company_default_locked`）

```python
try:
    version = _create_company_default(writer)
except IntegrityError:
    writer.rollback()
    logger.warning("company-default lazy init lost the race; existing template reused")
    return None
```

**问题**：`except IntegrityError` 把**创建链里任何**唯一约束/外键冲突都当成「输了竞态」：回滚 + 返回 `None`，**不复查**是否真的已有公司默认模板。`runtime_layers` 随后重读 buckets，若确实没有（因为本次创建已被回滚）就返回**没有 global 层**的有效配置。

**独立取证**（探针 H1）：把 `publish_version` 打成抛 `IntegrityError`（模拟「版本/发布链的约束冲突」这类非竞态完整性错误）后调用 `effective_config_detail`：

```json
{"raised": false, "layer_count": 0, "counts_after": {"global_templates": 0, "versions": 0}}
```

即：**不抛错、返回 200、层数为 0**，库里也没有公司默认。这正是本卡用例显式禁止的「200 但空 layers」形态——只是换成由兜底分支制造。日志有 WARN 可查，但接口层看不出来。

**影响**：窄（当前 `BEGIN IMMEDIATE` 串行化下，真正的并发首访会在**锁内复查**命中，走不到这里；只有创建链出现真实的约束/数据问题时触发）。但届时会把「数据/代码 bug」伪装成「首访成功但没配置」，排障成本高，且与实现方自己声明的可用性契约冲突。

**建议修复**（最小改动，保持「并发不 500」的初衷）：

```python
except IntegrityError:
    writer.rollback()
    # 只有「确实有人先建好了」才允许吞掉；否则把真实错误抛给上层
    if _global_template(writer) is None:
        raise
    logger.warning("company-default lazy init lost the race; existing template reused")
    return None
```

（`writer.rollback()` 之后同一会话上做一次只读复查是安全的；复查用的是新快照。）

### MINOR-02 `ensure_company_default` 返回值契约不一致（一条分支返回 detached 实例）

**位置**：`console/services/config_service.py:675-676`（锁定分支 `return version`）与 `:699-704`（就地分支）

**问题**：锁定分支返回的 `ConfigVersion` 来自一个**已经 `close()` 的独立会话**（虽然 `expire_on_commit=False` 让当前属性可读，但它是 detached：任何惰性加载/刷新/关系访问都会 `DetachedInstanceError`）；就地分支返回的则是**挂在调用方会话上**的实例。同一函数两种所有权语义。

**影响**：当前唯一调用方 `runtime_layers`（`:760-777`）忽略返回值，因此**现在无 bug**；但签名声明 `-> ConfigVersion | None`，后来者很容易在 GET 路径上读它并在生产里踩 detached。

**建议**：锁定分支显式 `return None`（并把 docstring 改成「仅就地分支返回本会话内的版本」），或返回 `version.id` 这样的标量。

---

## 5. INFO（非阻塞，供后续整理）

1. **INFO-01 新的降级路径未在文档中说明**：只读首访现在依赖写闸，闸被长期占用时首个 `config:effective` 会得到 **503 `DB_BUSY`（retryable，实测 0.47s）**，而修复日志只写了「毫秒级短写事务」。建议在 §5 残留风险里补一句（原缺陷是 500，现在是可重试 503，行为更好，但属新增可见状态）。
2. **INFO-02 兜底 rollback 可能掩盖原始异常**：`:677-679` 的 `except BaseException: writer.rollback(); raise`，若 `rollback()` 自身抛错会顶掉原始异常。可 `with contextlib.suppress(Exception): writer.rollback()`。
3. **INFO-03 每次懒初始化都新建 sessionmaker**：`:658` `create_session_factory(db.get_bind())()`。仅首访一次，开销可忽略；如在意可按 engine 缓存一次性 sessionmaker。
4. **INFO-04 跨进程兜底分支几近不可达、且无边距用例**：`BEGIN IMMEDIATE` 串行化后真正的并发首访由锁内复查命中，`IntegrityError` 只在「非竞态完整性问题」时冒出来（见 MINOR-01）。当前 pytest 没有任何用例覆盖该分支语义（本次用探针 D/H 覆盖）。另：非 `Engine` 绑定的退化分支（`:702-704`）也是「静默就地写」，若未来出现第三种 bind 形态，建议改为正向判定。

**回归价值补充（正面）**：
- `GatedSession` 在 `execute()/flush()` 里对任何写语句自动取闸（`console/db/base.py:572-600`），因此 `holds_write_gate()` 不只是约定，而是**由会话类强制**的不变量——这解释了为什么探针 C-S4（「先无闸写库再懒初始化」）不会自锁：此时会话已持闸，走就地分支。这条设计是本次分级幂等能安全成立的关键前提，值得在注释里点明。

---

## 6. 测试缺口

1. `IntegrityError` 兜底分支无语义用例（当前行为见 MINOR-01：掩盖真实错误 + 200 空层）。
2. 「写闸被占用时首访 GET 的 503 降级」无用例（探针 H2 覆盖，建议补一条 `FA_WRITE_GATE_TIMEOUT_MS` 调小 + 占闸线程的用例）。
3. 跨进程首访（多实例同库）不在 pytest 内（探针 D 覆盖；若长期不放开多写者，可作为已知缺口记录）。

---

## 7. 安全审查（权重 35%）

- 无 SQL 拼接：本次改动全部走 ORM `select()`/模型写入，无字符串 SQL（唯一 `text()` 是既有的 `BEGIN IMMEDIATE`）。
- 无新增输入面：`ensure_company_default` 不接受任何请求参数，创建内容固定为 `default_runtime_config()`；未新增/放宽端点与权限。
- 无敏感信息：WARN 日志不含 body/凭据；新会话复用同一 engine 与同一 SQLite 文件（未改连接串、未绕过 fsguard）。
- 事务边界正确：模板 → 版本 → 校验 → 发布 → assignment 在**同一事务**，异常路径整体回滚（探针 C-S6 实测无半截状态）。
- 结论：**security_issues = 0**。

---

## 8. 最终结论

- **approved = true**
- **0 BLOCKER / 0 MAJOR / 2 MINOR / 4 INFO**
- 缺陷（新库首访并发 500）**已被根治**且可被独立复现/反证：改前 20/20 轮必现 500，改后 60 轮×2（含 20 路、40 路加压）与跨进程 8 轮全绿，公司默认恒 1 份，首访响应自带 global 层。
- 写闸语义**未被破坏**：只读短写事务不长期占闸（p50 11ms / max 150ms）、不饿死写请求、例外路径放闸、写请求路径就地创建不死锁。
- 两个 MINOR 均为**兜底分支的健壮性/返回值契约**问题，不影响本 BLOCKER 的修复正确性与可交付性；建议随下一个小改动一并收敛。
