# flash-agent-backend

FlashAgent 项目后端仓库 —— Console API（FastAPI + SQLite/WAL）+ FlashAgent Runtime + Node Supervisor。

## 项目上下文

- 需求基线：/opt/data/projects/flash-agent/docs/requirements.md（FA-PRD-SRS-001 v1.0）
- 开发计划：/opt/data/projects/flash-agent/docs/FlashAgent_DevelopmentPlan_v1.0.md
- SQLite DDL：/opt/data/projects/flash-agent/docs/FlashAgent_Console_SQLite_schema_v1.sql
- 上游基线：/opt/data/projects/flash-agent/upstream/UPSTREAM.md（nanobot Commit 607de63f，只读）
- 工程日志：/opt/data/projects/flash-agent/docs/project_engineering_log.md

## 开发约定

- 开发期使用 Mock LLM / Mock MCP / Mock 企微；真实端点在测试阶段由人类提供
- 敏感配置一律 .env / SecretRef，不提交仓库
- commit message 格式：[feat|fix|refactor|docs] 简要描述
