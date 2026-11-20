# 第 3 轮实机复验证据索引（reviewer 自建）

审查对象：`frontend/flash-agent-frontend` @ `34059ee`（最终树，工作树仅 `?? scratch/`）
证据采集时间：2026-11-20 00:23–00:35 UTC

## 1. 独立复跑三门禁 + 类型检查

| 文件 | 内容 | 结果 |
|---|---|---|
| `build.txt` | `npm run build`（vue-tsc --noEmit && vite build） | `BUILD_EXIT=0`，✓ built in 11.45s |
| `vitest.txt` | `npx vitest run` | 9 文件 / **180 用例** 全过，`TEST_EXIT=0` |
| `lint.txt` | `npm run lint` | `LINT_EXIT=0`（零输出，零告警） |
| `typecheck.txt` | `npx vue-tsc --noEmit` | `TYPECHECK_EXIT=0` |

生产产物（同一次 build）：
```
$ ls dist           ->  assets  index.html          # N-m1：mockServiceWorker.js 已剔除
$ grep -ril -e mockServiceWorker -e setupWorker -e msw dist/assets | wc -l   ->  0
$ grep -iE "circular|dynamic import will not" build.txt   ->  无命中（N-m5）
```

## 2. 真实后端实机契约探针（reviewer 自建脚本，不复用开发方脚本）

环境：后端 `.venv` + `scripts/migrate_and_bootstrap.py` 新建**临时库** `scratch/r3/probe3.db`（0001→0005 全迁移），
`uvicorn console.main:app @127.0.0.1:8199`，未修改后端/前端任何代码。

- 脚本：`scratch/r3/probe_r3.py`（stdlib urllib + CookieJar + X-CSRF-Token + Idempotency-Key）
- 结果：`probe_r3.log` / `probe_results.json` — **42/42 PASS，all_pass=true**
- 覆盖：
  - A 登录/CSRF（2）
  - B 全部 **18 个**契约 page_size 端点 × {100 接受, 101 拒绝 400}（18 项，36 次请求）
  - C Artifact 草稿→发布→状态→过滤→幂等 + 旧路径 405 + PATCH 405（8）
  - D `TestCreate.timeout_seconds` 300 接受 / 301、600 拒绝（3）
  - E runtime-groups members add / already_member / missing / 空数组 400 / 非数组 400 / 404 / remove / DELETE 空数组 400（9）

## 3. 浏览器 UI 实机巡检（真实后端，生产构建产物）

- 生产构建 `dist/` 由 `scratch/r3/serve_preview.py` 静态托管（:5199），`/api/*` 反代到真实后端 :8199（同源，避免 CORS）。
- 登录 admin → **18 条路由逐页巡检**：`/overview /runtimes /runtimes/register /runtime-groups /nodes /providers /profiles /mcp /channels /memory-session /runner-policy /config-publish /tests /operations /metrics-logs /users /secrets /audit-backup`
- 结果：**59 次 /api/v1 调用，0 个 ≥400（401 除外）响应，0 个 JS 未捕获错误**。
- UI-08 全链路：`编辑 → 保存为新草稿（POST …/artifacts 201）→ 发布（POST …/artifacts/{id}:publish 200）→ 表格「v2 已发布」`，页面提示「已创建草稿 v2（不影响线上）」「v2 已发布」。
- 备注：首次写操作曾返回 403 `ORIGIN_NOT_ALLOWED`——系探针环境 Origin（127.0.0.1:5199）不在后端 `FA_ALLOWED_ORIGINS` 默认白名单内，重启探针后端加入该 Origin 后复测通过；**非前端缺陷**（前端正确展示了后端错误文案）。

## 4. 护栏有效性与盲区（变异测试，全部在仓库副本内进行，未改原仓库）

`scratch/r3/mutation_test.py` → `mutation_results.txt`：

| 变异 | 期望 | 实测 |
|---|---|---|
| views 注入 `page_size: 200` | 静态扫描用例失败 | ✅ 1 failed |
| `publishArtifact` 改回 `/profile-artifacts/{aid}:publish` | B-11 用例失败 | ✅ 1 failed |
| 表单 `:max="600"` | N-M1 用例失败 | ✅ 1 failed |
| 删除 mock members POST 注册 | N-M2 用例失败 | ✅ 1 failed |
| `page_size` 经 `ref(250)` 间接传入（无字面量） | 静态扫描看不到 | ⚠️ 14/14 仍全绿（**盲区**，但 apiList 运行期 `Math.min(100)` 已兜底） |

## 5. Mock 层镜像（reviewer 自建 jsdom 行为测试）

`scratch/r3/mut1/tests/mock_probe_r3.test.ts` — 直连真实 `src/mocks/handlers`：**12/12 通过**
（members add/already_member/missing/空数组 400/非数组 400/404/remove，paginate 100 接受、101/0 拒绝 400，publish 走契约路径 200）。

同批测试暴露 **R3-M1**：
```
浏览器 Mock 模式实测  GET /api/v1/runtimes?page_size=100
  body keys = ["data","request_id"]      # 顶层无 items
  data.items.length = 8                  # 数据在 data.items 里
经 apiList() 读取 → items = 0, total = 0  # 列表页在 Mock 模式下全空
真实后端同端点 → {items,total,page,page_size,request_id}（平铺，B-01 契约）
```

## 6. 静态比对

| 文件 | 内容 |
|---|---|
| `mock_cov.txt` | 契约 95 method 端点 vs Mock 86：缺 14 项（health/ready、maintenance、runtime-groups/{id}、runtimes/{id}/state、upgrade-readiness、operations/{id}/reconcile、runtime-groups/{id}/publish 等，均非当前视图调用） |
| `fe_vs_mock.txt` | 前端 `src/api/modules` 实际调用 80 个 (method,path) 去重：**0 个不在契约**；Mock 缺 handler 的仅 3 个且均为视图零调用的死方法 |

## 7. 复现脚本位置（未跟踪，不入库）

`frontend/flash-agent-frontend/scratch/r3/`：`probe_r3.py`、`serve_preview.py`、`mutation_test.py`、`mock_cov.py`、`fe_vs_mock.py`、`inspect_contract.py`、`mut1/tests/mock_probe_r3.test.ts`

> 探针实例（uvicorn :8199、预览 :5199、vite dev :5198）审查结束后已全部停止；临时库 `scratch/r3/probe3.db` 为一次性产物，未触碰项目正式库。
