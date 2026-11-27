-- ==========================================================================
-- revision     : 0016_node_docker_tls
-- down_revision: 0015_audit_runtime_id
-- provenance   : SQLite 退役后 alembic 只产出 PG DDL；本 revision 只加一个可空列
--                （PG 侧 JSONB + jsonb_typeof CHECK），按 SQLite 等价语句追加
--                （v1.2 OBS N1，与 console/migrations/versions/0016_* 对应）
-- 注意         : SQLite 的 ALTER TABLE 只能 ADD COLUMN，无法给存量表追加表级 CHECK，
--                冻结链只保证列存在（形状 CHECK 只在 PG 上生效）
-- 用途         : scripts/migrate_sqlite_to_pg.py --upgrade-source 升级源库副本
-- statements   : 2
-- ==========================================================================

ALTER TABLE fa_nodes ADD COLUMN docker_tls_json TEXT
-- @@stmt
PRAGMA user_version = 16
