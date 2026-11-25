-- FlashAgent Console（v1.1）：PostgreSQL 16 初始化扩展
--
-- 只在**首次**创建数据卷时由 postgres 官方镜像的 entrypoint 执行
-- （/docker-entrypoint-initdb.d 语义：postgres-data 卷已初始化则跳过）。
-- 因此本文件只负责「新建库必需的东西」，改这里不会影响已有卷。
--
-- Console 启动预检（console/db/dialect/postgres.py: REQUIRED_EXTENSIONS=('vector',)）
-- 缺 vector 即 fail-closed 拒绝启动 —— 部署到外部 PG（RDS/自建）时也必须手工执行：
--   CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS vector;
