# W4-3b 证据包：迁移入口 `pg_advisory_lock`（会话级单迁移者）

- 卡：`t_1dbcf6b4`（backend_dev）｜裁决：`t_950891c8` **选项 1「补实现」**
- 分支：`v1.1/w4-3b`｜基线：`main@371c471`（未 push、未改 `main`）
- 文档改动与设计依据：`docs/fix_log_backend_v11_w4_3b_20261125.md`
- 环境：真实 PostgreSQL（`secret/pg.env`，测试服务器 `192.168.112.55:5432`，PG 16.16 + `vector`），
  每个用例/探针一个**独立 schema**（`t_w43b<hex>`，结束 `DROP SCHEMA … CASCADE`）
- 方法：全部**子进程级**（`subprocess.Popen` 跑 `python scripts/migrate_and_bootstrap.py`），
  不采信 in-process 调用；A/B 用「去掉锁的变异版」证伪，不是自报

---

## 1. 并发 A/B（同一探针：两子进程、同 fresh schema、同时启动）

探针：`scripts/w4_3b_probe_concurrent.py`（原始输出 `probe_*.json`）

| 版本 | exit codes | `执行 alembic upgrade` | `跳过 upgrade` | 重复迁移/未知错误签名 | `fa_` 表 | `fa_roles` | 原始证据 |
|---|---|---|---|---|---|---|---|
| 基线 `main@371c471` | **1, 1** | 0 | 0 | `invalid interpolation syntax` ×2（configparser 报错把原始 URL+口令打进 stderr） | 0 | — | `probe_baseline_main.json` |
| 变异：修复版**去掉 advisory lock** | **1, 0** | **2** | 0 | `already exists` ×2、`UniqueViolation(pg_type_typname_nsp_index)` ×1、`Traceback` ×2 | 36 | 6 | `probe_mutation.json` |
| **修复版** | **0, 0** | **1** | **1** | **0** | 36 | 6 | `probe_after.json` |

结论：不变量是「**恰一个进程执行 DDL 迁移 + 另一个等锁后在 head 上幂等收尾 + 两进程 exit 0**」。
基线红（且暴露第二个缺陷，见 §3），去锁变异红（真实 DDL 竞态），修复版绿。

变异脚本：`scripts/w4_3b_make_mutation.py`（把取锁 `SELECT pg_advisory_lock(...)` 换成 `SELECT 1`），
A/B 执行：`scripts/w4_3b_mutation_ab.sh` → `mutation_ab.log`（变异版 `2 failed`；修复版 `7 passed`）。

## 2. 锁语义探针（`pg_locks` 解码）

`scripts/w4_3b_probe_pglocks.py` → `pg_locks_probe.log`：

```
{'classid': 1178684745, 'objid': 1196573012, 'objsubid': 1, 'granted': True,
 'decoded': 5062412433265672532}
second try got lock?: False
```

即 `(classid::bigint << 32) | objid::bigint` 精确等于固定 key `5062412433265672532`
（ASCII `FAMIGRAT`），且同库第二个会话拿不到同一把锁 —— 会话级单 key 语义成立。
用例 `test_waiter_blocks_on_same_key_then_proceeds` 把这条探针固化进矩阵：持锁期间迁移子进程在
**同一 key** 上 `granted=false` 排队，释放后 `exit 0` 并执行了 upgrade。

## 3. 证据脱敏与一个真实安全发现

基线脚本 `alembic_config()` 用 `cfg.set_main_option("sqlalchemy.url", url)`（configparser 插值）：
URL 含 `%`（口令百分号编码、`options=-csearch_path%3D…`）时抛
`ValueError: invalid interpolation syntax in 'postgresql+psycopg://user:<明文口令>@host…'` ——
**异常消息里带原始 URL（含口令）**，基线并发探针把它收进了 `probe_baseline_main.json`，
被本卡凭据扫描（`scripts/leak_scan.py`）当场抓到（`HIT: …/probe_baseline_main.json`）。

处置（两层，均在本卡内）：
1. **产品侧**：`alembic_config()` 先 `%`→`%%` 转义再 `set_main_option`（真实连接 URL 由
   `-x db_url` 原样传 `env.py`，语义不变）——该异常路径不再存在；
2. **证据侧**：并发探针对 `scheme://user:pass@` 统一脱敏为 `***` 后重新生成三份 JSON。

修复后凭据扫描结果见 §5，产品代码/文档 0 处真实口令。

## 4. 用例结果

| 用例/命令 | 结果 | 日志 |
|---|---|---|
| `tests/test_migrate_bootstrap_lock.py`（7 条，含子进程并发 + 锁语义 + 3 条预检 fail-closed） | **7 passed**（12.30s） | `lock_tests.log` / `lock_tests.xml` |
| `tests/test_script_entrypoints.py`（DEF-012 引导 AST 断言、`--help` 冒烟、OpenAPI 真实导出） | **5 passed**（6.18s） | `entrypoints_tests.log` |
| PG 全量矩阵 `scripts/test_matrix.sh postgres`（唯一发布基线，`-m "not sqlite_only"`） | **1420 passed / 8 skipped / 0 failed / 1428 collected（848.21s）** | `pg_matrix.log` / `postgres_matrix.xml` |

预检的三条 fail-closed 用例（矩阵内固化）：缺必需扩展 → `exit 2`「缺少必需扩展」；版本下限被
`FA_PG_MIN_SERVER_VERSION=9999` 抬高 → `exit 2`「版本过低」；库不可达 → `exit 2`「无法连通数据库」，
且输出里既无口令也无 `host:port`（`test_preflight_unreachable_database_does_not_echo_url`）。

## 5. 凭据扫描

`scripts/leak_scan.py 371c471` → `credentials_scan.log`：用 `secret/pg.env` 的
`PG_OWNER_PASSWORD / PG_APP_PASSWORD / PG_BACKUP_PASSWORD` 三个真实值，逐字节扫描「本卡全部改动文件
（`git diff --name-only 371c471`）+ 本证据包全部文件」，只打印命中文件名：

```
files_scanned=26 bytes=527175 secrets=3
verdict=NONE
```

## 6. 限制

1. 未在本机跑 `docker compose`（无 compose 子命令、无法 pull 镜像）——本卡不涉及编排改动，编排证据见
   `docs/evidence/v11_w4_3/`（W4-3）。
2. 迁移锁是**每数据库一把**（advisory lock 作用域 = database）；多 schema 会串行，属预期语义。
3. 矩阵里 `test_def017_effective_first_hit_race.py` 是 W4-3 已记录的 flaky（全量负载下测试自身
   `DELETE` 与请求事务交错）；若本次矩阵出现，按单文件复跑口径判定，与迁移锁无关。
