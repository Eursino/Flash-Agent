## 静态耦合盘点（`scripts/audit/audit_sqlite_coupling.py`）

- 扫描 Python 文件：**296** 个（跳过注释/docstring 12239 行，只统计可执行耦合）
- 命中总数：**405**（产品代码 220 / 测试代码 185）
- 产品代码 **blocking**：**157** / adapter：50 / review：13
- 业务层 adapter（`console/api/`/`console/services/`/`console/control/`/`runtime/`）：**0** 处（门禁：`--max-business-adapter 0`）
- 有产品代码命中的文件：**37** 个

| 规则 | 语义 | 严重度 | 命中 | 文件数 |
|---|---|---|---:|---:|
| `sqlite3_import` | import sqlite3（Python sqlite3 模块直依赖） | blocking | 15 | 15 |
| `sqlite3_api` | sqlite3.* 驱动 API（connect/异常类型/backup API） | blocking | 56 | 15 |
| `pragma` | PRAGMA 语句（journal_mode/synchronous/foreign_keys/busy_timeout…） | blocking | 64 | 20 |
| `begin_immediate` | BEGIN IMMEDIATE（SQLite 写锁语义） | blocking | 6 | 3 |
| `user_version` | PRAGMA user_version（SQLite 版本号旁路） | blocking | 48 | 20 |
| `json_valid_sql` | json_valid() CHECK 约束（SQLite JSON1） | blocking | 40 | 9 |
| `json_extract_sql` | json_extract()/func.json_extract（SQLite JSON1，PG 为 jsonb 运算符） | blocking | 3 | 2 |
| `sqlite_dialect` | 显式 sqlite 方言对象/插入构造 | blocking | 2 | 1 |
| `sqlite_url` | sqlite:// URL 分支（配置/校验/文档） | adapter | 65 | 25 |
| `sqlite_file_binding` | SQLite 文件级假设（file: URI / 数据库文件路径 / 同卷备份） | adapter | 42 | 9 |
| `wal_sync` | WAL / synchronous 假设 | adapter | 21 | 11 |
| `backup_api` | sqlite3 在线备份/完整性检查 API | blocking | 8 | 2 |
| `connection_kwargs` | pysqlite 连接参数（check_same_thread / timeout） | adapter | 3 | 3 |
| `rowid_autoincrement` | rowid / AUTOINCREMENT / WITHOUT ROWID 等 SQLite 表特性 | blocking | 2 | 2 |
| `fs_guard` | 热库文件系统守卫（statfs 魔数 / 网络盘拒绝） | review | 30 | 3 |

命中文件 TOP（产品代码）：

| 文件 | 命中 |
|---|---:|
| `console/db/dialect/sqlite.py` | 39 |
| `console/db/backup.py` | 28 |
| `console/migrations/versions/0001_initial.py` | 19 |
| `console/db/models.py` | 17 |
| `console/db/fsguard.py` | 14 |
| `scripts/backup_restore_drill.py` | 11 |
| `console/migrations/env.py` | 7 |
| `console/db/storage.py` | 6 |
| `console/migrations/versions/0004_m3_resources.py` | 6 |
| `scripts/probes/probe_write_gate_hol.py` | 6 |
| `console/migrations/versions/0012_skill_model.py` | 5 |
| `console/migrations/versions/0002_user_sessions.py` | 4 |
| `console/migrations/versions/0003_control_plane.py` | 4 |
| `console/migrations/versions/0005_artifact_status.py` | 4 |
| `console/migrations/versions/0006_channel_runtime_scope.py` | 4 |
