# 工程日志 · v1.1 W3-5c：PG/SQLite 双矩阵验证收尾

- 日期：2026-11-25
- 分支：`v1.1/w3`（基线 `fc4ed8b`，W3-5b 4 类修复已入库）
- 工作树：`/opt/data/projects/flash-agent/.worktrees/t_d3a1286d`（该分支唯一 checkout）
- 任务：`[v1.1][W3-5c] PG/SQLite双矩阵验证收尾`（只跑矩阵 + 证据，禁重做 W3-5b 修复）
- 证据：`docs/evidence/v11_w3_5b/README.md`

## 1. 做了什么

1. **跑两条矩阵**（`scripts/test_matrix.sh` 语义，脚本封装在证据目录）：
   - SQLite 过渡期回归：1422 passed / 1 skipped / 0 failed（535.65s）
   - PostgreSQL 16.16 全量（发布基线，每用例独立 schema）：见证据 README §1
   - `FA_PG_DUMP_BIN/FA_PG_RESTORE_BIN` 指向 W3-4 的 ssh→`docker exec` 转发 shim，
     备份链路用例真实执行（不 skip）；PG 凭据只走 `secret/pg.env`，零泄漏自检 `hits=0`。
2. **补全 C1_PRECHECK_TX 证据**：W3-5b 的「引擎 listener 延迟 + 采样 active 行」测法失效
   （`0/0` 样本）。改用**正控 + 断言**：旧行为（autobegin 会话 + 一次写）→
   `idle in transaction=1`、并发 DDL `LockNotAvailable`；新实现 `verify_startup`（AUTOCOMMIT）
   返回后 → `idle in transaction=0`、池 `checkedout=0`、同一张表 DDL `ok`。
3. **清 3 个 PG 残留红**（首跑 1276 passed / 3 failed）：
   - R1/R2 `test_def017_effective_first_hit_race`（2 例）：`can_write_in_place()` 在 PG 恒 True，
     只读 GET 直接就地 INSERT → 8 并发撞 `fa_config_templates` 唯一约束 → 500。
     修：就地写前先 `lock_critical_section(key="config:company-default:init")`
     （PG `pg_advisory_xact_lock`，SQLite 已持写闸时 no-op）+ **锁内复查**。
   - R3 `test_def017_template_crud::test_patch_same_value_is_idempotent_noop`：
     PG `jsonb` 读回是 `json.dumps` 默认分隔符、`canonical_json` 是紧凑形 → 同值 PATCH 被判有变更。
     修：新增 `canonical_stored()` 只在**比较**时规范化（存储口径不变，SQLite 逐字节不动）。
   - 定点复跑：27 passed / 1 deselected。

## 2. 为什么

- 「0 failed」是 v1.1 发布基线（PG 全量为准）的硬门禁；W3-5b 因预算耗尽只留下
  逐类 before/after，未做全量矩阵。
- R1/R2 与 W3-5b 类 3（channel 上限）是同一类缺陷：**check/count-then-insert 在多写者方言
  下必须落在事务级临界区**——SQLite 有进程内写闸，PG 必须显式 advisory lock。
- R3 是 `JSONText` 双方言「读回口径」的通用坑：PG jsonb 规范化了键序与分隔符，
  **任何「字符串相等」语义的 JSON 比较都必须先规范化**，不能拿存储字节比。

## 3. 边界与遗留

- 未改 SQLite 分支语义：`begin_immediate()` 幂等（已持闸返回 False），SQLite 矩阵全绿即回归证明。
- 未改 W3-5b 已入库的 4 类修复；未 push、未改 `main`。
- 遗留 INFO（不阻断，留给 W3-6 独立审查确认口径）：
  `body_sha256` 在所有读取面都基于「读回的 JSON 文本」计算，PG 与 SQLite 的分隔符口径
  不同（PG 默认分隔符 / SQLite 存量文本），跨方言**对比同一份 body 的 sha** 时会不同；
  本卡只修了「是否变更」的判定，未统一 sha 口径（改它会影响审计摘要口径，需单独评估）。
