# FIX-BE（t_d24c703d）修复记录 · v1.1.1 部署后缺陷 D1/D2/D3/D4

- **卡**：`[v1.1.1][FIX-BE] D1/D2 根因修复 + D3/D4 部署修复`
- **基线**：backend `main@b81a007`，分支 `v1.1.1/fix-be`（未 push、main 未动）
- **需求**：`docs/requirements_v1.1.1.md`（人类飞书反馈 2026-11-26）
- **结论速览**：4 条缺陷全部定位到**代码/部署仓根因**并修复；D2 报告的 secret id 在当前
  库里已不存在，但同类缺陷在库内/代码里可确凿复现（详见证据包）。
- **证据包**：`docs/evidence/v111_fix_be/`（原始输出 + A/B + 矩阵）

## 提交

| commit | 范围 |
|---|---|
| `0623fb1` | D3 `FA_ALLOWED_ORIGINS` 改 `.env` 驱动 + D4 全服务 `restart: unless-stopped` + `deploy/.env.example` + 02/03/08 章文档 + `tests/test_v111_d3_d4_compose.py` |
| `1d32ab3` | D1 `POST /runtimes/{id}:purge` + D2 SecretRef 名称/id 双口径与「不存在 vs 解密失败」分流 + 契约重导 + `tests/test_v111_d1_d2_fixes.py` |
| 本提交 | 证据包 + 本工程日志 |

## D1 新注册 Runtime 无法删除、恒显示「已注销」

- **根因**：`DELETE /runtimes/{id}` 一直只是**软注销**（`status='revoked'` + 撤销凭证/注册
  令牌），全系统没有物理删除端点；`revoked` 又是终态（前端 `stateMachine.ts: revoked: []`）。
  预登记机器一「删除」就变 revoked 且永远留在列表里。55 机库残留 2×revoked + 2×pending
  （`live_db_evidence.txt`），部署镜像 openapi 里 Runtime 相关只有 `DELETE | 注销 Runtime`。
- **修法**：新增 `POST /api/v1/runtimes/{runtime_id}:purge`（`console/api/routes/fleet.py`，
  回执 `RuntimePurgeOut`）：仅 `pending`/`revoked`；在途 Operation/TestRun → 409
  `RUNTIME_BUSY`；连带清理 11 类从属行并回执计数；审计 `runtime.purge` 保留（before/after
  显式快照，满足 SEC-005 门禁）。`DELETE` 语义不变（向后兼容）。
- **前端契约**：见 `docs/evidence/v111_fix_be/README.md` §D1（已同步给 FIX-FE 卡）。

## D2 配置模板 validate 报 api_key_ref「不存在或无法解密」

- **根因**：引用有名称与 id 两种写法；「从资源插入 Provider 预设」写的是 `secret_ref_id`
  （UUID，`ConfigBodyEditor.vue:116`），而后端只按 `Secret.name` 查 → 同一枚密钥被误报。
  库内实测：`rt-1-scope-r4` 的 `api_key_ref = a4e76b50-…`，按名称 0 行、按 id 1 行
  （`name=deepseek`），密文/`key_version` 均正常 —— **不是迁移丢密文，也不是解密 key 不一致**。
  报告里的 `e070cfbe-a803-49ec-b70c-cc0f770d00df` 在当前 55 机库中不存在（可能已被删除或
  来自反馈时点的另一实例）；错误指引缺失（合并「不存在/解密失败」）本身也是产品缺陷。
- **修法**：`secret_injection` 新增 `find_secret_by_ref` / `resolve_secret_refs_detailed`
  （名称优先、回落 id；runtime 自取密钥端点同源复用）；`config_service.secret_ref_issues`
  拆 `SECRET_REF_NOT_FOUND` / `SECRET_REF_DECRYPT_FAILED` 两个码与两套指引。

## D3 compose `FA_ALLOWED_ORIGINS` 写死 localhost

- **根因**：`deploy/docker-compose.yml@b81a007` 第 79 行是字面量 localhost:5173/8000；
  非 localhost 主机写操作 403 `ORIGIN_NOT_ALLOWED`（同源 POST 也带 Origin）。现场能写是
  因为 55 机用 `compose.servers.yml` + `compose.env` 手工绕过（`d3_d4_deploy_evidence.txt`），
  缺陷被掩盖而非修复。
- **修法**：`${FA_ALLOWED_ORIGINS:-http://localhost:5173,http://localhost:8000}`
  （`.env` 驱动）；`deploy/.env.example` 增部署主机示例与 403 后果说明；02/03 章文档同步。

## D4 compose 无重启策略

- **根因**：b81a007 的 compose 六个服务无一条 `restart:`；55 机靠运维覆盖文件补的。
- **修法**：六服务全部 `restart: unless-stopped`；`08_operations.md` 新增 §9（语义、与
  `always` 的差别、`docker inspect` 验证）。

## 验证（全部实跑）

- **A/B**：`tests/test_v111_d1_d2_fixes.py` + `tests/test_v111_d3_d4_compose.py`（17 例）
  在基线 `b81a007` 隔离 worktree 上 **14 failed / 3 passed**（`baseline_b81a007_ab.log`），
  修复后 **17 passed**。
- **定向回归**：11 个既有相关文件（fleet 筛选/标签、config 中心、secret referrers、
  PV001 密钥自取、vision secret ref、SEC-005 审计门禁、openapi 契约同步、governance、
  effective first-hit）+ 2 个新文件 = **81 passed / 1 skipped / 0 failed**（`targeted_after_fix.log`）。
- **PG 全量矩阵**：**1492 passed / 8 skipped / 0 failed**（905.92s；较 b81a007 的
  1475 passed +17 = 本卡新增用例数）= `pg_matrix_after_fix.log`。
- **契约**：`docs/contracts/openapi.json` 两份副本重导 **109 paths**，`test_openapi_contract_sync` 2 passed。
- **凭据**：0。未新增任何口令/密钥入仓；55 机操作只有只读 SQL / `docker inspect` /
  `printenv`（非敏感键）与一次虚构用户名的登录探测（401）。

## 遗留 / 交接

- 55 机运维覆盖（`compose.servers.yml` 里硬编码的 `FA_ALLOWED_ORIGINS` 与 `restart`）在本卡
  修复后成为**冗余**，建议部署卡按新 compose 重排时收敛到 `compose.env` 的 `.env` 变量。
- D1 的前端入口/状态展示属 `t_ba7b1e77`（FIX-FE）；本卡已把端点契约写到该卡评论。
