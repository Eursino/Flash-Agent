# DEF-017 B-1 修复日志：新库首访 `config:effective` 并发懒初始化 500

- **任务**：`t_7bcf497a`（backend_dev）
- **缺陷**：前端 DEF-017 快审 BLOCKER —— 全新数据库首次打开 Runtime「配置」tab 时，
  前端 `RuntimeDetailView.onTabChange` **并发**发出 `GET config:diff` 与
  `GET config:effective`，其中一条 **100% 500「数据库错误」**（实测 diff 200 /
  effective 500；串行重试即 200）。生效配置核验首次不可用。
- **报告**：`docs/code_review_report_def017_fe_r1.md` §5 BLOCKER（证据 17 件在
  `frontend/flash-agent-frontend/docs/evidence/def017_fe_review_r1/`）
- **仓库**：`backend/flash-agent-backend`（本地 commit，**未 push**）
- **部署影响**：未改 compose / 镜像 / 容器；改动只在 Console 服务端进程内行为

---

## 1. 根因

两条 GET 都走三级继承解析，而解析里带着**写操作**的懒初始化：

```python
# console/services/config_service.py（修复前）
def runtime_layers(db, runtime_id, *, source="desired", ensure_defaults=True):
    ...
    buckets = runtime_scope_templates(db, runtime_id)
    if not buckets["global"] and ensure_defaults:
        ensure_company_default(db)          # ← 写：模板 + 版本 + 校验 + 发布 + assignment
        buckets = runtime_scope_templates(db, runtime_id)

def ensure_company_default(db):
    existing = db.scalar(select(ConfigTemplate).where(ConfigTemplate.scope_type == "global"))
    if existing is not None:
        return None                          # ← 「先查」
    template = create_template(db, name="company-default", ...)   # ← 「后插」，无临界区
    ...
```

「先查后插」之间没有临界区，而 GET 请求在 `get_db` 里**不取写闸**
（`WRITE_METHODS` 只含 POST/PUT/PATCH/DELETE，读请求保持 `BEGIN DEFERRED`）：

```
线程 A(effective)            线程 B(diff)
SELECT 无 global 模板  ─┐  ┌─ SELECT 无 global 模板
                        │  │
INSERT template  ← 成功  └──┘  INSERT template ← 撞
                                  UNIQUE uq_fa_config_templates_name_scope
                               → IntegrityError → 500「数据库错误」
```

- 唯一约束是 `uq_fa_config_templates_name_scope(name, scope_type, scope_id)`，
  两个请求都用同一个 `company-default / global / ""`，**必撞**（不是偶发）；
- 生产/浏览器侧还叠加了「GET 在自己的只读事务里补写 → 中途升级 DEFERRED 快照」
  的隐患（`find_assignment` 的注释早已记过这条：`database is locked`）；
- 实现方 DEF-017 日志里记录过同类错误但按「未复现」放过，因此**这次按并发根因修**，
  不靠前端串行化规避。

受控复现（本卡亲跑，20 轮 20 次失败，见 §4 证据 `probe_before.log`）：

```
round 1: statuses=[500, 200]  error=INTERNAL_ERROR「数据库错误」IntegrityError
round 2..20: 同上（每轮必有一条 500，赢家随机）
```

## 2. 修复内容

### 2.1 `console/db/base.py`：新增只读探针 `holds_write_gate(session)`

懒初始化这类「读路径顺带写库」的逻辑必须知道调用方**是否已在写事务里**：
写请求（`begin_immediate` 已取闸）是进程内唯一写者，就地写即可；只读请求则必须
另开短写事务串行化。为此把写闸状态做成公开谓词，而不是让业务层去摸 `session.info`
的私有 key。

### 2.2 `console/services/config_service.py`：`ensure_company_default` 幂等 + 串行化

拆成「读探测 / 就地创建 / 锁内创建」三段：

| 分支 | 条件 | 行为 |
| --- | --- | --- |
| 已存在 | `_global_template(db)` 命中 | 直接返回 `None`（不写） |
| 写请求 | `holds_write_gate(db)` | 就地 `_create_company_default`（本进程唯一写者） |
| 只读请求 | 绑定是 `Engine` | `_ensure_company_default_locked`：**独立 `GatedSession` + `BEGIN IMMEDIATE`**，拿到写锁后**复查**再创建 |
| 手工会话 | 绑定是 `Connection` | 就地写（脚本/测试专用，不承载并发首访） |

关键点：

- **独立会话**（`create_session_factory(engine)()`）而不是在 GET 的会话里补写：
  避免「只读请求写库」中途升级锁，也让 C-02 护栏（`read request performed write`
  告警）重新变干净；
- **锁内复查**：`BEGIN IMMEDIATE` 之后先 `_global_template(writer)`，第二个人拿到锁时
  第一份已提交 → 幂等空返回。不是「再查一次大概有了」，而是临界区判定；
- **兜底 `IntegrityError`**：跨进程（多实例同库）仍撞唯一约束时回滚 + WARN + 返回
  `None`，由胜者补齐 —— 并发首访永远不再变成 500；
- 创建链（模板 → 版本 → 校验 → 发布 → assignment）在**同一个写事务**里，要么全成、
  要么全回滚，不留半截配置链。

## 3. 验证（全部亲跑，输出见 `docs/evidence/def017r2_first_hit/`）

| # | 验证 | 方式 | 结果 |
| --- | --- | --- | --- |
| A | 缺陷可复现（改前） | 真实 uvicorn + 全新 SQLite，20 轮「打回首访状态 + 并发 diff/effective」 | **20/20 轮各 1 条 500**（`IntegrityError`，`probe_before.json`） |
| B | 修复后并发首访 | 同上，**100 轮 × 2 请求 = 200 次** | **200/200 全 200**，`rounds_with_failure=0`；每轮 effective 均带 1 个 global 层（`layer_count=1`、body 四键）、diff 均 4 条 change（`probe_after.json`） |
| C | 幂等 | 上述 100 轮结束后计数 | `global_templates=1 / templates=1 / versions=1`（不多建） |
| D | 回归用例 | `tests/test_def017_effective_first_hit_race.py`（6 例：8 线程服务级并发、30 轮 4 并发 HTTP、二次幂等、只读会话不写库、写请求就地创建不死锁、body 内容不变） | 改前 **4 failed / 2 passed**（7/8 线程 `UNIQUE constraint failed: fa_config_templates...`，HTTP 首轮 `[500,500,500,200]`）→ 改后 **6 passed** |
| E | 变异（还原修复） | `git stash` 掉两个源码文件跑 D | 精确回到缺陷：`IntegrityError` + 500「数据库错误」（`pytest_race_before.log`） |
| F | 配置链路不回归 | `test_config_center` / `test_def017_template_crud` / `test_def013_fleet_config_status` / `test_def001_rollback_body` / `test_minor04_last_good_preflight` / `test_def005_writegate_lifetime` / `test_info05_read_after_write` / 契约对齐 2 例 | **55 passed** |
| G | 全量 pytest 一次 | `.venv/bin/python -m pytest -o addopts="" --junitxml=...`（输出重定向只读 tail） | **651 passed / 1 skipped / 0 failed**（198s；基线 645 + 本卡新增 6） |
| H | 契约 | 未新增/改端点，响应形状未变；`test_openapi_contract_sync` / `test_minor11_openapi_alignment` 全绿 | 无需重导出（`docs/contracts/openapi.json` 未变） |
| I | 脚本入口不变式 | `tests/test_script_entrypoints.py`（DEF-012 静态 AST 断言覆盖 `scripts/` 全目录） | 8 passed（探针脚本按约定补了仓库根引导） |

## 4. 证据清单（`backend/flash-agent-backend/docs/evidence/def017r2_first_hit/`）

| 文件 | 内容 |
| --- | --- |
| `probe_before.json` / `probe_before.log` | 改前：20 轮，`{"500":20,"200":20}`，`rounds_with_failure=20` |
| `probe_after.json` / `probe_after.log` | 改后：100 轮，`{"200":200}`，`rounds_with_failure=0`，`final_counts={global_templates:1,templates:1,versions:1}` |
| `pytest_race_before.log` | 改前跑新用例：4 failed（缺陷原样） |
| `pytest_race_after.log` / `junit_race.xml` | 改后跑新用例：6 passed |
| `pytest_full.log` / `junit_full.xml` | 全量：651 passed / 1 skipped |

复跑命令：

```bash
# 缺陷/修复对照（真 uvicorn + 真 SQLite，每轮打回首访状态）
.venv/bin/python scripts/probes/probe_def017r2_first_hit_race.py --rounds 100 --out /tmp/after.json
# 回归用例
.venv/bin/python -m pytest tests/test_def017_effective_first_hit_race.py -o addopts="" -q
# 全量
.venv/bin/python -m pytest -o addopts="" --junitxml=/tmp/junit.xml
```

> 说明：`--rounds` 的第 1 轮用**真·全新库**，其余轮次把配置链删回「无 global 模板」
> 状态（竞态的触发条件就是这个状态）。除首轮外不是真删库，故探针把「每轮前置状态」
> 与 `fresh_db` 标记写进了 JSON；真·新库路径由第 1 轮 + 全部 pytest 用例（每例独立
> 迁移库）覆盖。

## 5. 残留风险与说明

- **前端不需要为这个 BLOCKER 改代码**：并发两条 GET 现在都 200 且都带回内容；
  前端报告里建议的「`await loadDiff(); await loadEffective()`」不再必要（也保留
  也不会造成问题）。
- **跨进程**（多实例挂同一 SQLite）：生产是单写者 + 本地盘（`fsguard` 强制），
  即使放开，`BEGIN IMMEDIATE` + 唯一约束兜底也不会 500。
- **只读请求写库的护栏**：懒初始化改走独立短写事务后，`GET effective/diff` 在
  `get_db` 眼里恢复为纯读（不再触发 `read request performed write` 告警）。
- **性能**：仅**首访一次**多开一个连接 + 一个短写事务（毫秒级），后续命中
  「已存在」直接返回，无额外开销。
- 未改数据库 schema、未改契约、未改前端 mock。

## 6. 收尾

- 本卡共 2 个本地 commit（修复+用例+探针 / 证据+日志），**未 push**，工作树干净；
- 探针使用的临时库在 `finally` 里删除（`--keep` 才保留），无容器、无宿主机残留进程。
