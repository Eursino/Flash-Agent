# 修复日志 — DEF-017 配置模板管理闭环（详情 / 编辑 / 删除）

- 日期：2026-11-22
- 缺陷来源：人类 Console 实测「**完全无法配置 runtime**」——配置发布必须先选模板，
  而模板只有 `GET /config-templates`（列表）与 `POST /config-templates`（创建）两个端点：
  看不到单个模板的 `body`/`scope`，不能改名/改内容/改作用域，也不能删除建错的模板。
- 工作目录：`/opt/data/projects/flash-agent/backend/flash-agent-backend`
- 契约：新增 1 个 path `GET|PATCH|DELETE /api/v1/config-templates/{template_id}`（**82 → 83 paths**）
- 未 push（按纪律只做本地 commit）

## 1. 补齐的三个端点

| 方法 | 路径 | 权限 | CSRF | 审计 | 主要错误码 |
|---|---|---|---|---|---|
| GET | `/api/v1/config-templates/{id}` | `configs:read` + 模板 scope 范围 | — | 不审计（只读） | `404 TEMPLATE_NOT_FOUND`、`403 FORBIDDEN` |
| PATCH | `/api/v1/config-templates/{id}` | `configs:write` + 当前 scope **且** 目标 scope 范围 | 需要 | `config.template.update`（before/after 摘要 + `changed_fields`） | `400 EMPTY_PATCH`、`400 INVALID_SCOPE`、`403 FORBIDDEN`、`403 CSRF_INVALID`、`404 TEMPLATE_NOT_FOUND`、`409 TEMPLATE_EXISTS`、`409 TEMPLATE_SCOPE_LOCKED` |
| DELETE | `/api/v1/config-templates/{id}` | `configs:write` + 模板 scope 范围 | 需要 | `config.template.delete`（before 摘要） | `403 FORBIDDEN`、`403 CSRF_INVALID`、`404 TEMPLATE_NOT_FOUND`、`409 TEMPLATE_IN_USE` |

实现位置：

| 位置 | 变更 |
|---|---|
| `console/api/schemas.py` | 新增 `ConfigTemplatePatch`（`name`/`scope_type`/`scope_id`/`body` 全可选） |
| `console/services/config_service.py` | 新增 `get_template()`、`template_versions()`、`template_snapshot()`、`update_template()`、`delete_template()`；抽出 `_assert_name_scope_free()`（创建/编辑共用 `(name, scope_type, scope_id)` 唯一校验） |
| `console/api/routes/configs.py` | 新增三个路由；抽出 `_require_scope_write()`（创建与编辑共用同一写作用域口径，防「挪进无权 scope」） |

**列表可见性 = 详情可见性**：详情复用列表已有的 `_require_template_scope()`，所以
「列表看不到的模板，详情必然 403」，不存在靠猜 id 绕过 scope 隔离的路径（探针
`editor_get_other_scope`、测试 `test_get_template_is_scope_filtered_like_list` 双向取证）。

## 2. scope 变更约束策略（本接口权威口径）

任务要求「被版本引用的模板改 scope 的约束策略自定并文档化」，定稿如下：

| 模板的版本状态 | 允许改 scope？ | 理由 |
|---|---|---|
| 存在 `status='published'` 的版本 | ❌ `409 TEMPLATE_SCOPE_LOCKED` | 已发布版本在 `publish_version()` 时已解析出具体 Runtime 集合并写 `desired_version_id` 下发。改模板 scope 会让「设备上已生效的内容」与「模板声明的归属」永久错位，回滚/对账口径也随之失真。正确做法：**新建目标 scope 的模板并发布新版本** |
| 只有 `draft` / `validated` | ✅ 200 | 草稿尚未下发，模板归属就是它们的归属；改 scope 不会让任何存量配置漂移（改后发布即落到新 scope，见探针 `publish_after_scope_move` 只影响新 runtime） |
| 只有 `draft`，改后再发布 | ✅ | 由 `publish_version()` 按新 scope 解析目标，无需额外迁移 |

409 明细（`error.details`）如实给出：`template_id`、`current_scope`、`requested_scope`、
`published_versions[{version_id,version_no,status}]`、`published_versions_count`，
前端可直接展示「哪些版本锁住了作用域」。

其余规则：`global` 模板 `scope_id` 恒为空（显式传非空 → `400 INVALID_SCOPE`）；
非 global 必须带 `scope_id`；改 name/scope 重新做唯一校验（`409 TEMPLATE_EXISTS`）。
scope 锁定只针对 scope——已被锁定作用域的模板仍可改名/改 body（探针
`patch_rename_after_publish_is_ok` = 200）。

**改 scope 需要目标 scope 的写权限**：仅校验「当前模板 scope 可写」不够，否则
group-scope 配置编辑者可以把模板挪进自己无权管理的分组/运行时，等于绕过 scope 隔离；
因此 `PATCH` 对**目标** scope 再做一次 `configs:write` 范围校验（探针
`editor_move_out_of_scope` = 403）。

## 3. 删除守卫

被 `fa_config_versions` 引用（任意状态）→ `409 TEMPLATE_IN_USE`，明细
`versions[{version_id,version_no,status}]` + `versions_count`，与守卫**同源**
（同一个 `template_versions()`），不会出现「UI 说可删、删除却 409」。

**为什么策略是「不可删」而不是「先删版本」**：`config_versions` 是配置审计链
（发布/回滚/对账都以它为真相），目前也没有删除版本的端点；所以文案与策略一致地
表达「版本不允许删除，模板因此保留，如需停用请改用其他模板并停止发布」。
未被引用的模板 → `204` + 审计 `config.template.delete`。

## 4. 幂等与边界语义（前端注意）

- 字段**未提交**（`null`/缺省）→ 保持原值；
- 字段提交但与现值相同 → `200` 空操作，**不写 `updated_at`、不写审计**
  （探针 `patch_noop`：before == after == `2026-11-22T11:30:40.261728Z`）；
- 四个字段全未提交 / 全为 `null` → `400 EMPTY_PATCH`；
- **切到 global 只传 `scope_type` 即可**（`scope_id` 自动归一为空）；
  反向改成 `runtime`/`runtime_group` 必须同时给出 `scope_id`，否则 `400 INVALID_SCOPE`；
- PATCH 响应体仍是 `ConfigTemplateOut`（与列表/创建同一 DTO，前端无需第二套类型）；
- **模板 `body` 不做 schema 强校验**：与 `POST /config-templates` 保持一致（创建时也不校验），
  格式校验发生在版本层 `POST /config-versions/{id}/validate`。模板 body 的定位是
  「建版本时的草稿起点」，不是下发给设备的最终内容；若在 PATCH 单侧加强校验，会出现
  「创建能存、编辑不能存」的不一致。

## 5. 测试与证据

`tests/test_def017_template_crud.py`（22 用例，全绿）：详情/404/范围 403/权限 401-403、
改名改体落库+审计、空操作幂等、`EMPTY_PATCH`、非法 scope、重名 409、仅 draft 改 scope 允许、
已发布改 scope 409（含清单）、切 global 自动归一 `scope_id`、CSRF、越权搬移 403、
删除引用 409（清单 + 模板仍在）/未引用 204（+ GET 404 + 审计）、OpenAPI 三个方法齐全。

- 全量：`.venv/bin/python -m pytest -o addopts=""` → **645 passed, 1 skipped**（junit: 646 tests / 0 failures / 1 skipped），
  日志 `docs/evidence/def017/pytest_full.log`、`pytest_full.xml`
  （唯一 skip 是既有平台限制：`tests/test_fs_guard.py::test_f_type_read_is_unsigned`
  「64 位平台上 c_long/c_ulong 读数一致，无法复现符号位问题」，与本卡无关）
- 突变验证（证明用例真的咬得住钩子）：
  `published:` → `False` 与删除守卫 `if versions:` → `False` 后跑本文件 →
  **2 failed / 20 passed**（正是 `test_patch_scope_locked_*` 与 `test_delete_template_in_use_*`），
  还原后 **22 passed**。日志 `docs/evidence/def017/mutation_guards_removed.log`、
  `tests_def017_restored.log`
- **真实 uvicorn 探针**（真实 TCP + Alembic 迁移库，非 in-process TestClient）：
  `scripts/probes/probe_def017_template_crud.py`，结果 `docs/evidence/def017/probe_def017.json`：

| 用例 | 结果 |
|---|---|
| `create_global` / `get_detail`（body+scope 回读） | 201 / 200 |
| `get_unknown` | 404 `TEMPLATE_NOT_FOUND` |
| `patch_name_body` → `get_after_patch` | 200 / 200（新名、新 body） |
| `patch_noop` | 200，`updated_at` 前后一致 |
| `patch_empty` | 400 `EMPTY_PATCH` |
| `patch_without_csrf` | 403 `CSRF_INVALID` |
| `patch_unknown` | 404 `TEMPLATE_NOT_FOUND` |
| `patch_invalid_scope`（runtime + 空 scope_id） | 400 `INVALID_SCOPE` |
| `patch_scope_with_draft_only`（有 draft 版本） | 200 |
| `publish_after_scope_move` | 200，`affected_runtime_ids == ["rt-probe-new"]`（旧 scope 不再命中） |
| `patch_scope_locked`（有已发布版本） | 409 `TEMPLATE_SCOPE_LOCKED` + 已发布版本清单 |
| `patch_rename_after_publish_is_ok` | 200 |
| `delete_in_use` | 409 `TEMPLATE_IN_USE` + 版本清单 |
| `delete_unused` → `get_after_delete` | 204 / 404 |
| `delete_unknown` | 404 `TEMPLATE_NOT_FOUND` |
| `editor_patch_own_scope` | 200（group-scope 编辑者，本范围） |
| `editor_move_out_of_scope` | 403（目标 scope 无写权限） |
| `editor_patch_other_scope` / `editor_delete_other_scope` / `editor_get_other_scope` | 403 / 403 / 403 |
| OpenAPI | 83 paths；`/config-templates/{template_id}` = `delete/get/patch`；`delete` 响应 204/400 |

探针临时库落 `TMPDIR`（scratch）并在收尾 `shutil.rmtree` 自清，未留残留目录。

## 6. 契约同步

```
.venv/bin/python scripts/export_openapi.py \
    --output ../../docs/contracts/openapi.json \
    --repo-output docs/contracts/openapi.json
# wrote ../../docs/contracts/openapi.json (83 paths)
# wrote .../docs/contracts/openapi.json (83 paths)
cmp 两副本 → 逐字节一致（323985 bytes）
```

注：项目级副本 `docs/contracts/openapi.json` 在项目根（非 git 仓库内），只有仓库副本
`backend/flash-agent-backend/docs/contracts/openapi.json` 进版本控制；
`tests/test_openapi_contract_sync.py` 同时校验两副本与 live spec 一致（全量跑通过）。

## 7. 前端对接要点（供 `t_41cbb023`）

1. **列表 → 详情**：`GET /api/v1/config-templates?page=&page_size=` 拿 `id`，
   详情 `GET /api/v1/config-templates/{id}` 回填表单（`name`/`scope_type`/`scope_id`/`body`）。
2. **编辑**：`PATCH` 只提交要改的字段（`{"name": "...", "body": {...}}`），
   必须带 `X-CSRF-Token` + `Origin`。`409 TEMPLATE_SCOPE_LOCKED` → 提示「模板已有已发布版本，
   请新建目标作用域模板」，不要重试；`409 TEMPLATE_EXISTS` → 名称冲突改文案。
3. **作用域选择器**：`global` 时 `scope_id` 必须为空；`runtime_group`/`runtime` 必须选具体对象
   （前端可从 `GET /api/v1/runtime-groups`、`GET /api/v1/runtimes` 取候选）。
4. **删除**：先展开行可调详情判断，`DELETE` 被引用会 409 —— 直接用
   `error.details.versions[]` 展示「引用中的版本」，并说明「版本是审计链，不能删除」。
5. **body 引导**：模板 body 只是「建版本的起点」，无强校验；真正的 schema 校验在
   `POST /config-versions/{template_id}/validate`，前端的内联错误引导应绑到版本校验结果。
