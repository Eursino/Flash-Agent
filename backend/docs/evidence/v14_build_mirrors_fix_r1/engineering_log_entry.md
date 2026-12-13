## [2026-12-13] v1.4.0 构建加速 R1：3 MINOR + INFO 卫生清零（t_dd5ded8d）
### 动作：审查微修 / trusted-host 参数化 / 证据归档
### 对象：backend_dev / fix/v14-build-mirrors（基线 fb75352）
### 内容：
- 实现提交 **b7f4f6e**：README 与 `deploy/.env.example` 的 PG 默认统一为 `dockerproxy.net/pgvector/pgvector:pg16`；`.env.example` 新增 7 个构建源覆盖入口；三个 Dockerfile 新增 `PIP_TRUSTED_HOST` ARG 并参数化 pip `--trusted-host`；compose 新增同源 `FA_PIP_TRUSTED_HOST` 插值；01_prerequisites 的 dockerproxy 路径与 trusted-host 说明同步；DaoCloud 过期预签名 query 脱敏。
- 验证：`verify_fix_r1.py` PASS；trusted-host 国内/国际/自建 HTTP 三场景 **9/9 exit 0**；compose 默认与三场景插值逐值一致；三个 Dockerfile 的 USER/HEALTHCHECK/EXPOSE/CMD/PG_MAJOR/entrypoint 快照与 fb75352 完全相同；一致性 grep 通过；凭据真实值 0 命中。
- 证据：`docs/evidence/v14_build_mirrors_fix_r1/`（复跑脚本、9 场景干跑、grep 一致性、凭据扫描、README）。未重做六源参数化/国内默认/可达性/回退闭环；未改业务/契约/测试；宿主机项目容器 0，完整构建仍由测试服务器运维执行。
