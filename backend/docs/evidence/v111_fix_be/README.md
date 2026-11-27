# v1.1.1 FIX-BE 证据包（t_d24c703d）

分支 `v1.1.1/fix-be`（基线 backend `main@b81a007`，未 push）。本目录只放**可复核的原始输出**，
凭据一律不入库（PG/SSH 口令走 `/opt/data/projects/flash-agent/secret/*.env`，证据文件里没有）。

| 文件 | 内容 |
|---|---|
| `live_db_evidence.txt` | 55 机 PG 只读取证：`fa_runtimes` 现状（含 pending/revoked 残留）、`fa_secrets`、`fa_provider_presets.secret_ref_id`、模板 `provider.api_key_ref` 与其按「名称/id」的匹配计数、部署镜像的 Runtime 路由表（无物理删除端点） |
| `d3_d4_deploy_evidence.txt` | 基仓 `b81a007` compose 的缺陷点（写死 localhost、无 `restart`）、55 机运维覆盖文件/compose.env 的现场绕过、现有容器 restart 策略、非 localhost Origin 探测 |
| `baseline_b81a007_ab.log` | 同一份新用例在**基线 b81a007** 上的结果：14 failed / 3 passed（A/B 的「基线红」） |
| `targeted_after_fix.log` | 修复后定向回归（11 个既有相关文件 + 2 个新文件）：81 passed / 1 skipped / 0 failed |
| `pg_matrix_after_fix.log` | 修复后 PG 全量矩阵：**1492 passed / 8 skipped / 0 failed**（905.92s，`-m 'not sqlite_only'`，每用例独立 schema） |

---

## D1 · 新注册 Runtime 无法删除、恒显示「已注销」

**根因（两层，均已取证）**

1. **接口层**：`DELETE /api/v1/runtimes/{id}` 的语义一直是**软注销** —— `fleet.revoke_runtime`
   只做 `status='revoked'` + 撤销该 Runtime 的全部 `DeviceCredential` 与未消费
   `EnrollmentToken`；系统里**没有**第二条物理删除路径。部署镜像的 openapi 里
   Runtime 相关端点只有 `DELETE … | 注销 Runtime`（见 `live_db_evidence.txt` 末段）。
2. **状态机层**：`revoked` 是终态（前端 `stateMachine.ts` 里 `revoked: []`）。于是
   「预登记（pending）→ 点删除（=注销）→ revoked」之后，这台机器**永远留在列表里**
   显示「已注销」，只能手工改库。55 机库里 `rt-pv001`、`v11r2-deploy-rt` 两条 revoked
   与两条 pending（`test`、`v11-journey-rt`）都是这种残留。

**修复**：新增 `POST /api/v1/runtimes/{runtime_id}:purge`。

- 只接受 `pending` / `revoked`；其余状态 `409 RUNTIME_NOT_PURGEABLE`（运行中的机器先注销）；
- 有在途 Operation/TestRun → `409 RUNTIME_BUSY`（先等工作收敛，避免删一半状态）；
- 连带清理从属行并回执计数：`operations` / `operation_events` / `test_runs` /
  `metric_samples` / `config_assignments` / `group_memberships` / `tags` /
  `credentials` / `enrollment_tokens` / `secret_bindings` / `control_messages`；
- **审计行不删**：写 `runtime.purge`，`before` 为删除前快照、`after` 为 `{deleted, released}`；
- `DELETE /runtimes/{id}` **保持软注销语义**（向后兼容，既有用例 `test_delete_keeps_soft_revoke_semantics` 钉死）。

**前端契约（FIX-FE 卡用）**：`POST /api/v1/runtimes/{id}:purge`，需要 `X-CSRF-Token` +
`Origin`；200 返回
`{data: {id, name, status_before, deleted: true, released: {operations: n, test_runs: n, …}}}`；
409 错误码见上。列表里对 `pending`/`revoked` 行提供「删除」入口即调本端点，成功后刷新列表。

## D2 · 配置模板新建版本 validate 报 `api_key_ref … 不存在或无法解密`

**根因**：SecretRef 有**两种合法写法**，而解析只认一种。

- Console 密钥管理返回 `{id, name}`；「从资源插入 Provider 预设」
  （`frontend/src/components/ConfigBodyEditor.vue:116`：`if (p.secret_ref_id) section.api_key_ref = p.secret_ref_id`）
  写入的是**密钥 id**（UUID）。
- 后端 `secret_injection.resolve_secret_refs` 只按 `Secret.name` 查 →
  同一枚密钥被误报「不存在或无法解密」。
- 库内实测（`live_db_evidence.txt`）：模板 `rt-1-scope-r4` 的
  `provider.api_key_ref = a4e76b50-a6d3-472b-986c-c7471777eacb`，按**名称**匹配 0 行、
  按 **id** 匹配 1 行（`name=deepseek`）；Provider 预设 `deepseek` 的
  `secret_ref_id` 正是这枚 id。即：**密文完整、解密 key 一致、只是引用口径不一致**。
- 报告里给出的 `e070cfbe-a803-49ec-b70c-cc0f770d00df` 在当前 55 机库里**查不到**
  （该密钥可能已被删除，或来自反馈时点的另一实例）——结论不依赖这个具体 id：同一缺陷
  在库内有确凿实例（`a4e76b50` / `rt-1-scope-r4`）且代码路径可复现。
- 第二处缺陷：错误码/文案把「不存在」与「解密失败」合并（`SECRET_REF_UNRESOLVED`），
  排障时会把主密钥问题误读成「忘了建密钥」。

**修复**

- `console/services/secret_injection.py`：新增 `find_secret_by_ref` /
  `resolve_secret_refs_detailed`，引用**先按名称、再按 id**解析（名称优先）；
  `runtime_self` 的自取密钥端点复用同一实现，配置里写 id 也能取到值（端到端一致）。
- `console/services/config_service.py::secret_ref_issues` 拆成两个码：
  `SECRET_REF_NOT_FOUND`（文案指向「先创建该密钥；引用可填名称或 id」）与
  `SECRET_REF_DECRYPT_FAILED`（文案指向「核对 FA_MASTER_KEY / FA_MASTER_KEY_VERSION」），
  带 `details.reason = not_found | decrypt_failed`。

## D3 · compose 的 `FA_ALLOWED_ORIGINS` 写死 localhost

**根因**：`deploy/docker-compose.yml` 的 console 环境是字面量
`http://localhost:5173,http://localhost:8000`（`git show b81a007:deploy/docker-compose.yml` 第 79 行）。
用 `http://192.168.112.55` 打开 Console 时，浏览器**同源 POST 也带 Origin**，不在白名单
即 403 `ORIGIN_NOT_ALLOWED`，所有写操作失败。现场之所以现在能写：运维覆盖文件
`compose.servers.yml` 与 `compose.env` 手工把值改成了部署主机
（`d3_d4_deploy_evidence.txt`）——**缺陷被绕过而不是被修复**，任何按仓库 compose 直接
部署的环境都会复现。

**修复**：`FA_ALLOWED_ORIGINS: ${FA_ALLOWED_ORIGINS:-http://localhost:5173,http://localhost:8000}`
（`deploy/.env` 驱动；默认值只覆盖本地开发）；`deploy/.env.example` 给出含部署主机的示例
（含 403 后果说明）；`docs/deployment/02_console.md`、`03_frontend.md` 同步说明。

## D4 · compose 无容器自动重启

**根因**：基仓 compose 六个服务（`postgres` / `console` / `mock-llm` / `mock-mcp` /
`runtime` / `node`）**一个 `restart:` 都没有**（`git show b81a007:…` 无匹配），宿主重启或
容器异常退出后不会自动拉起；55 机靠运维覆盖文件补的 `restart: unless-stopped`。

**修复**：六个服务全部显式 `restart: unless-stopped`；`docs/deployment/08_operations.md`
新增 §9（语义 + 「人工 stop 后不再拉起」与 `always` 的差别 + `docker inspect` 验证命令）。

---

## 证伪用例与数字

| 用例文件 | 基线 b81a007 | 修复后 |
|---|---|---|
| `tests/test_v111_d1_d2_fixes.py`（10 例：D1 6 + D2 4） | 8 failed / 2 passed（两条是「保持旧语义」的回归钉子） | 10 passed |
| `tests/test_v111_d3_d4_compose.py`（7 例：D3 5 + D4 2） | 6 failed / 1 passed（默认值回落用例） | 7 passed |
| 定向回归（11 个既有相关文件 + 2 个新文件） | — | 81 passed / 1 skipped / 0 failed |
| PG 全量矩阵 | 1475 passed / 8 skipped / 0 failed（b81a007 卡记录） | **1492 passed / 8 skipped / 0 failed**（+17 = 新增 17 例，905.92s） |

契约：`docs/contracts/openapi.json`（仓库副本 + 项目级副本）重新导出 = **109 paths**，
含 `POST /api/v1/runtimes/{runtime_id}:purge`；`test_openapi_contract_sync` 2 passed。

凭据：本次未新增任何凭据/口令入仓或入证据文件；对 55 机的操作只有只读 SQL、
`docker inspect`/`printenv`（非敏感键）与**一次使用虚构用户名**的登录探测（返回 401）。
