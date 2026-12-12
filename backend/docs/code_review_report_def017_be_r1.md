# FlashAgent 后端 · DEF-017 配置模板 CRUD 快审 R1

- 审查人：backend_reviewer（独立会话，只读审查，未改动任何业务代码）
- 审查时间：2026-11-22（UTC）
- 审查对象：`backend/flash-agent-backend`，基线 `b752170` 之后 3 个 commit，HEAD `ee6520b`
  - `be5a063` feat(config): 补齐配置模板 CRUD（DEF-017：详情/编辑/删除 + 引用守卫）
  - `a32b342` docs(DEF-017): 修复日志 + 真实 uvicorn 探针/突变/全量证据归档（纯文档）
  - `ee6520b` fix(config): PATCH 切到 global 时归一 scope_id + 用例与证据刷新
- 变更面（`git diff --stat b752170..HEAD`）：业务代码 3 个文件（`console/api/routes/configs.py` +108/-19、
  `console/api/schemas.py` +13、`console/services/config_service.py` +181）、契约 1 个、测试 1 个（+483）、
  证据 6 个、修复日志 1 个
- 工作树状态：`git status --short` 空；本轮审查**只读 + 独立探针**，未 push

## 1. 结论

**approved = true**

| 级别 | 数量 | 说明 |
| --- | --- | --- |
| BLOCKER | 0 | — |
| MAJOR | 0 | — |
| MINOR | 2 | scope_type 变更时 scope_id 跨类型静默复用（可落成孤儿 scope，发布命中 0 台）；模板 PATCH 无 `If-Match` 乐观锁（需求 §7.2 的防丢失更新只在版本层落实） |
| INFO | 4 | `EMPTY_PATCH` 先于存在性校验；`delete_template` 返回值/重复查询死代码；scope_id 存在性不校验（与 MINOR-01 同源，POST 侧既有行为）；模板 body 无 schema 强校验（已文档化的刻意选择） |
| security_issues | 0 | 无越权读写、无 CSRF 缺口、无明文敏感信息落审计/日志 |

DEF-017 的三项缺口（详情/编辑/删除）**确认补齐且行为与修复日志一致**：详情按模板 scope 过滤、
编辑做「当前 scope + 目标 scope」双向校验并落审计、删除被引用时如实给清单、已发版模板 scope 锁定
只在改 scope 时生效。发布链路（`config-versions` → desired → 生效配置）未回归。

## 2. 验证方法：不采信实现方自报

实现方证据（`docs/evidence/def017/*`、`docs/fix_log_backend_def017_20261122.md`）只作线索阅读。
下表结论全部来自本轮自建实例与亲跑（脚本 `docs/evidence/def017-review-r1/probe_reviewer_def017.py`，
sha256 `2b2b3a22…`；结果 `probe_reviewer_def017.json`，sha256 `a356fda3…`）。

| # | 独立验证 | 方式 | 结果 |
| --- | --- | --- | --- |
| A | 独立端到端探针 | **真实 Alembic 迁移（0001→0006）新库 + 真实 `create_app` + 真实 RBAC（system_admin / viewer / config_editor@group / config_editor@runtime）+ 真实 HTTP（TestClient）**；全部造数走真实端点（模板/版本/发布），仅 Runtime/Group 直写 | **56/56 PASS，0 FAIL**（逐条见 §3/§4 证据列） |
| B | 全量单测一次 | `.venv/bin/python -m pytest -o addopts="" -q`（输出重定向，只读 tail） | **645 passed, 1 skipped, 1 warning in 218.63s，EXIT=0**；唯一 skip 为既有平台限制 `tests/test_fs_guard.py::test_f_type_read_is_unsigned` |
| C | 契约重导出核对 | 亲跑 `scripts/export_openapi.py`（输出到 scratch，不污染仓库），再比 sha256 | **83 paths**；仓库副本 / 项目级副本 / 两份重导出 **四份逐字节一致**，sha256 `633a2cc329f2985…`，均 323985 bytes |
| D | 409 清单如实（不信自报） | 探针对 `TEMPLATE_IN_USE` / `TEMPLATE_SCOPE_LOCKED` 的 `error.details` 与**同库真实行**逐字段比对（id/version_no/status/计数/current_scope/requested_scope） | 逐条一致（见 §3 第 6、7 行） |
| E | 审计落库如实 | 用 `audit_service.content_hash()` **独立重算** before/after 快照哈希再比对库里 `before_sha256/after_sha256`；并核 `changed_fields`、actor、outcome、无正文 | 完全相等（before `48545826…` / after `c1594c16…`），审计不含 body 明文 |
| F | 发布链路非回归 | 发布 → 查 `runtime.desired_version_id` / `GET /runtimes/{id}/config:effective`；再 PATCH 模板 body 后复查版本 body 与生效配置 | 发布命中范围正确；模板 body PATCH **不改变**已发布版本内容、desired 指针与生效配置 |
| G | 代码走查 | 逐行读 `routes/configs.py`（380 行）、`config_service.py`（1424 行）、`api/middleware.py`、`security/rbac.py`、`db/models.py` 相关段 | 见 §4 发现与 §5 正向观察 |
| H | 实现方测试质量抽查 | 读 `tests/test_def017_template_crud.py`（21 个测试函数 + 1 组参数化 = 22 用例），检查弱断言/跳过 | 无 `in (200, 403)` 类弱断言、无 skip/xfail；审计断言比较 `before != after` 哈希与 `changed_fields`，实质有效 |

## 3. 核销表 — 本卡重点（14 项）

| # | 核验点 | 期望 | 本轮实测证据 | 判定 |
| --- | --- | --- | --- | --- |
| 1 | `GET /config-templates/{id}` 详情 | 200 且含 `body` + `scope_type/scope_id` | `get_detail_body_scope` PASS：回读 body 与创建体逐键相等，scope = (`runtime`, R1) | 核销 |
| 2 | 详情 404 / 范围外 403 | 未知 id → 404 `TEMPLATE_NOT_FOUND`；列表不可见 → 详情 403 | `get_unknown_404` PASS；`editor_group_get_other_scope_403` / `editor_group_get_global_tpl_403` 均 403（R3∈G2、global 模板） | 核销 |
| 3 | 未认证 401 | GET/PATCH/DELETE 无会话 → 401 `UNAUTHENTICATED` | `unauth_get_401` / `unauth_patch_401` / `unauth_delete_401` 三项 PASS | 核销 |
| 4 | viewer 403 | viewer（无 `configs:read`）三个方法全 403 | `viewer_get_detail_403` / `viewer_patch_403` / `viewer_delete_403` PASS | 核销 |
| 5 | CSRF 与 Origin | 无 `X-CSRF-Token` → 403 `CSRF_INVALID`；Origin 非白名单 → 403 `ORIGIN_NOT_ALLOWED` | `patch_without_csrf_403`、`delete_without_csrf_403`、`patch_bad_origin_403` PASS（新方法经中间件自动覆盖，无需逐路由接线） | 核销 |
| 6 | 编辑落库 + 审计 | 200、`updated_at` 变、重读一致；`config.template.update` 审计含 before/after 摘要 + `changed_fields` | `patch_name_body_200_persisted` / `patch_re_get_matches` / `patch_audit_persisted_with_before_after` PASS；`changed_fields=["name","body"]`，actor=admin，`audit_hashes_equal_snapshot_content_hash` 用 `content_hash()` 独立重算**逐位相等**；`audit_no_body_plaintext` PASS（detail 无 body 正文） | 核销 |
| 7 | 空操作幂等 | 同值 PATCH → 200、`updated_at` 不变、不写审计 | `patch_noop_no_audit_no_touch` PASS（审计条数前后相等） | 核销 |
| 8 | 入参边界 | `{}`/全 null → 400 `EMPTY_PATCH`；global 带 scope_id、非 global 空 scope_id → 400 `INVALID_SCOPE`；重名 → 409 `TEMPLATE_EXISTS`；自身同名 → 200 | `patch_empty_400`、`patch_all_null_400`、`patch_global_with_scope_id_400`、`patch_to_runtime_without_scope_id_400`、`patch_rename_conflict_409`、`patch_self_name_noop_200`、`patch_empty_scope_id_400` 全 PASS | 核销 |
| 9 | scope 越权防护（**双向**） | 需同时持有「当前 scope」与「目标 scope」的 `configs:write`；组内收窄允许、越界搬移拒绝 | `editor_group_move_out_of_scope_403`（G1→G2 403）、`editor_group_narrow_to_runtime_in_group_200_and_reject_outside_403`（G1→R1 200 / 仅传 scope_id=R3 403）、`editor_runtime_move_to_global_403` 均 PASS | 核销 |
| 10 | scoped 编辑者读写边界 | 本范围 GET/PATCH 200；范围外 GET/PATCH/DELETE 403 且模板保留 | `editor_group_get_own_200`、`editor_group_patch_own_200`、`editor_group_get_runtime_in_own_group_200`（R2∈G1，正向对照）、`editor_group_patch_other_scope_403`、`editor_group_delete_other_scope_403_kept`（403 且 GET 仍 200）、`editor_runtime_patch_own_200`、`editor_runtime_delete_other_runtime_403` 全 PASS | 核销 |
| 11 | 已发版 scope 锁定 | 改 scope → 409 `TEMPLATE_SCOPE_LOCKED`，details 含 current/requested/published 清单且**与库一致**；仅改 name/body 仍 200 | `patch_scope_locked_409_with_accurate_list` PASS：`published_versions_count=1`，清单 `(version_id, version_no=1, published)` 与库行完全相同；`patch_rename_after_publish_allowed`、`patch_body_after_publish_allowed` 均 200 | 核销 |
| 12 | 删除引用保护 | 409 `TEMPLATE_IN_USE` + 清单如实 + 模板仍在；仅 draft 版本也阻断；未引用 → 204（空 body）+ GET 404 + 审计；重复删 → 404 | `delete_in_use_409_accurate_and_template_kept`（清单与库行逐条相等，GET 仍 200）、`delete_with_draft_version_409`、`delete_unused_204_empty_body_get_404`（204 且 `content=""`）、`delete_audit_persisted`（`config.template.delete`，before 有哈希、after 为空）、`delete_again_404` 全 PASS | 核销 |
| 13 | 与 config-versions 发布链路不回归（抽查发布→生效） | 发布后 desired 指向该版本，生效配置取该版本 body；draft/validated 改 scope 后发布只命中新 scope | `published_version_affects_R1_only`（`affected=[R1]`）、`published_chain_unchanged_after_template_body_patch`（版本 body 与生效 provider 均未变、desired 指针未变）、`patch_scope_move_with_only_validated_200` + `publish_after_scope_move_hits_new_scope_only`（G1→G2 后 `affected=[R3]`，R1/R2 不再命中）均 PASS | 核销 |
| 14 | 契约 83 paths / 方法齐全 | `GET/PATCH/DELETE /api/v1/config-templates/{template_id}`；`delete` 204 | `openapi_three_methods`（83 paths，三方法齐全）、`openapi_delete_204`（204/400）、契约重导出四份 sha256 一致（§2-C） | 核销 |

补充核销：全量单测 645 passed / 1 skipped（§2-B）；实现方「22 用例 / 突变 2 红 / 还原 22 绿」经读代码 + 读日志核对方向一致，
未发现夸大（`docs/evidence/def017/mutation_guards_removed.log` 的 2 个红灯正是 scope 锁与删除守卫用例）。

## 4. 新发现问题分级

### MINOR-01 · `PATCH` 改 `scope_type` 时旧 `scope_id` 被跨类型静默复用（可落成孤儿 scope）

- 位置：`console/services/config_service.py:216-226`（`new_scope_type/new_scope_id` 取默认值分支）、`:228-265`
- 现象与证据：模板 `scope_type=runtime, scope_id=rt-9ccba3` 时发
  `PATCH {"scope_type": "runtime_group"}`（**未传 scope_id**）→ **200**，模板变成
  `scope_type=runtime_group, scope_id=rt-9ccba3`（一个 runtime id 被当成 group id）。
  探针 `scope_type_change_reuses_scope_id(observed)` 记录该 200 响应；
  `orphan_scope_publish_affects_nothing(impact)` 进一步取证：对该模板建版本→校验→发布，
  `affected_runtime_ids = []`，即**发布静默命中 0 台**（`_template_applies` 找不到该 group 成员）。
- 影响：管理员/全局写者一次「只改类型不忘改 id」的编辑会把模板搬到不存在的 group，
  语义上等价于配置永久不生效，且 API 仍回 200（前端无从提示）。非越权（目标 scope 仍需写权限，
  实测 scoped 编辑者同请求 403），故非 MAJOR。
- 建议修复（最小改动）：`scope_type` 与当前不同时**强制要求显式 `scope_id`**（global 除外），
  例如 `if scope_type is not None and scope_type != template.scope_type and scope_type != "global" and scope_id is None: 400 INVALID_SCOPE`；
  或对目标 group/runtime 做存在性校验（与 INFO-03 一并解决）。

### MINOR-02 · 模板 `PATCH` 无 `If-Match`/ETag 乐观锁（版本层有，模板层没有）

- 位置：`console/api/routes/configs.py:148-190`（`patch_template` 未声明 `If-Match` 头）；
  对照 `:273-313`（`patch_version` 有 `If-Match` → 428/409 `ETAG_MISMATCH`）
- 现象：两个编辑者并发 PATCH 同一模板 body 时后写者静默覆盖前者，无冲突信号；
  只能事后在 `config.template.update` 审计（摘要哈希）里看出两次变更。
- 依据：需求 §7.2「配置并发编辑用 `If-Match`/版本字段防丢失更新」；M-08 复审仅在
  `config-versions` 层落实。模板 body 是「建版本的草稿起点」（本身不下发），影响面小于版本，
  故记 MINOR 而非 MAJOR。
- 建议：模板 PATCH 接受 `If-Match`（可为 `updated_at` 派生 etag 或新增 `body_sha256` 列），
  缺失按现状宽容、不匹配 409；或在修复日志中显式记录「模板层不做乐观锁」的风险接受决定。

### INFO-01 · `EMPTY_PATCH` 校验先于存在性校验

- 位置：`console/services/config_service.py:210-214`（`EMPTY_PATCH` 判断在 `get_template()` 之前）
- 现象：`PATCH /config-templates/<不存在的 id>` + `{}` → **400 EMPTY_PATCH** 而非 404；
  同端点传 `{"name": "x"}` 才 404。不影响安全，仅错误码优先级不一致。

### INFO-02 · 死代码与重复查询

- `config_service.delete_template()` 末尾 `snapshot = template_snapshot(template); ...; return snapshot`
  （`:302-305`）返回值被路由丢弃——路由自己在删除前另算了一份 `before`（`routes/configs.py:202`）。
- PATCH/DELETE 路由各调用一次 `config_service.get_template()`，service 内部再 `get_template()` 一次
  （`:157-161`），同一请求 2 次主键查询；REST 语义无影响，纯清洁度。

### INFO-03 · `scope_id` 存在性不校验（与 MINOR-01 同源）

- `create_template()`（`:115-119`）与 `update_template()` 只校验「非 global 必须有值」，
  不校验对应 runtime/group 是否存在；这是 POST 侧的既有行为，DEF-017 让 PATCH 沿用了同一口径。
  建议与 MINOR-01 一并处理（存在性校验可同时消掉孤儿 scope）。

### INFO-04 · 模板 `body` 不做 schema 强校验（刻意选择，已文档化）

- `update_template()` 直接 `canonical_json(body)` 落库，与 `POST /config-templates` 一致；
  修复日志 §4 明确「校验发生在 `POST /config-versions/{id}/validate`」。属**记录性**：
  模板可存非法结构，但发布链路必须先 validate，故不构成下发风险。

## 5. 正向观察

- **权限双向校验**：`_require_scope_write()` 与 `_require_template_scope()` 分离且创建/编辑共用口径
  （`routes/configs.py:68-83, 164-172`），堵住了「把模板挪进自己无权 scope」的越权路径——这是
  本次最有价值的实现细节，且已被 3 条独立探针（含正向对照）证实。
- **引用清单与守卫同源**：删除与 scope 锁共用 `template_versions()`，UI 不会出现
  「列表说可删、删除却 409」的分歧；`error.details` 字段命名自解释（`versions/versions_count`、
  `published_versions/current_scope/requested_scope`）。
- **审计只存摘要**：`template_snapshot()` 用 body 的 sha256 而非明文，实测审计 detail 无 body 正文，
  与 `audit_service.mask_value` 的脱敏口径一致。
- **CSRF/Origin 由中间件统一兜底**（`api/middleware.py:95-109` 对 PATCH/DELETE 生效），新端点没有
  自行实现令牌校验，走的是既有唯一实现，降低漏接线风险。
- **404 语义正确**：`db.get()` 未命中不抛 `NoResultFound`，`get_template()` 统一 404；
  删除时 FK `RESTRICT`（`db/models.py:140-142`）在守卫之外还有第二道保险。
- **契约可从代码复现**：四份 323985 bytes 逐字节一致，不存在手改契约。

## 6. 证据与复现

| 文件（仓库内） | 内容 | sha256 |
| --- | --- | --- |
| `docs/evidence/def017-review-r1/probe_reviewer_def017.py` | 本轮独立探针（56 用例，真实迁移库 + 真实 app + 真实 RBAC） | `2b2b3a22913f9b720dceadc4d925069a3bf65e47c8c491e52eb5444501e0b324` |
| `docs/evidence/def017-review-r1/probe_reviewer_def017.json` | 56 条 PASS 结果与逐条证据（含 409 details 与库行比对） | `a356fda3532980b9e608275a2cf8f09c175a6c6e96c38844d4a62fa67e087853` |
| `docs/evidence/def017-review-r1/probe_rv_stdout.log` | 探针完整 stdout（可见 56/56、failed=[]） | — |
| `docs/evidence/def017-review-r1/pytest_full_rv.log` | 全量 645 passed / 1 skipped / 218.63s / EXIT=0 | `85e4d03b7e43f1adc8a9384d255f1aa0ef1951ce1b5ddb321d2b83984bbd6be5` |
| `docs/evidence/def017-review-r1/contract_regen_sha256.txt` | 契约四份 sha256 与重导出命令 | — |

复现（在 `backend/flash-agent-backend` 下）：

```bash
.venv/bin/python docs/evidence/def017-review-r1/probe_reviewer_def017.py   # 期望 EXIT=0，56/56 PASS
.venv/bin/python -m pytest -o addopts="" -q                                 # 期望 645 passed, 1 skipped
.venv/bin/python scripts/export_openapi.py --output /tmp/o1.json --repo-output /tmp/o2.json
sha256sum docs/contracts/openapi.json /tmp/o1.json /tmp/o2.json            # 期望同为 633a2cc3…
```

## 7. 审查边界（未覆盖项与说明）

- **未做真实浏览器/真实 TCP uvicorn 复验**：本卡是后端快审；探针走 `TestClient` 的完整 ASGI 中间件栈
  （认证/CSRF/Origin/RBAC/事务提交均真实执行），与实现方的真实 uvicorn 探针互为独立第二来源。
- **未做多进程并发压测**：SQLite 写闸（`BEGIN IMMEDIATE`）使写事务串行化，「先查唯一再插入」的
  竞态在单进程/写闸模型下不可达；若未来换 Postgres，需复核 `TEMPLATE_EXISTS` 的 `IntegrityError` 映射。
- **前端对接面**未审（属 `t_41cbb023`）。
- 环境工件：一次早期探针运行在 reviewer scratch 留下 `<scratch>/rv-def017-lx33vcb5`（仅临时 sqlite，
  无敏感数据）；本会话为无人值守模式，删除命令被安全策略拦截，交由平台 24h 空闲清理。
  成功运行的探针一律自清临时库，仓库与项目目录无残留。
