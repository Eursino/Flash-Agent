# Flash-Agent

FlashAgent 项目 monorepo —— 企业级 Agent 平台（Console 管理端 + Agent 执行内核）。

本仓库由内部两个开发仓库合并而成，**保留双方完整提交历史**：

| 子目录 | 原仓库 | 技术栈 |
| --- | --- | --- |
| `frontend/` | flash-agent-frontend | Vue 3 + TypeScript + Vite + Pinia + Element Plus（Console Web 前端） |
| `backend/` | flash-agent-backend | FastAPI + PostgreSQL 16 / pgvector（Console API）、Runtime（flash 执行内核）、Node Supervisor |

执行内核基于上游 [HKUDS/nanobot](https://github.com/HKUDS/nanobot)（MIT，基线 commit `607de63f`）扩展。

## 版本标签

- `v1.3.5` —— monorepo 统一版本快照（frontend v1.3.5 + backend v1.3.5，两端版本号对齐）
- `fe-v1.0.0` … `fe-v1.3.5` —— 前端历史版本（合并前原仓库 tag）
- `be-v1.0.0` … `be-v1.3.5` —— 后端历史版本（合并前原仓库 tag）

后续统一版本以 `vX.Y.Z` 递增发布。

## 说明

- 各端详细文档见 `frontend/README.md`、`backend/README.md` 及各自 `docs/`。
- 本仓库为对外发布镜像；日常开发在内部 GitLab 双仓库进行，发版后同步至此。
- 合并方式：git filter-repo 子目录重写 + `--allow-unrelated-histories` 合并，合并树与原仓库树哈希逐一核验相等。
