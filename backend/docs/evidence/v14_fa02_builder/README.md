# FA-02 统一会话请求构建器证据

- 分支：`v1.4/fa02-builder`，基线 `e4c0fa6`，实现 commit `20eb553`。
- 环境：宿主机 pytest（Python 3.13.5），PostgreSQL 测试主机 `192.168.112.55` 可达，使用 `secret/pg.env` 的 owner 连接串注入子进程；零项目容器、零真实外部模型/企微/ERP 连接。应用账号无 CREATE SCHEMA 权限，首次定向尝试 11 个 setup error，改用 owner 后通过；该失败不是代码回归。
- `before.json` / `after.json`：企微 fast_tool、企微 complex、直接 API 零预算三组，共 6 个模型请求。只保留角色、工具名、tool_choice、生成参数和归一化请求 SHA-256；不保留消息正文、随机 call_id、端口、合同号或测试标记。
- `equivalence.json`：3 组 / 6 请求逐字段一致，结果技术字段一致；归一化仅处理动态合同号、loopback 端口、随机调用/审批 ID。
- `builder_and_fa01.log`：构建器 12 项 + FA-01 特征化全套件 19 项 = **31 passed**。预算 `or` 回退、截断/EOF 等当时现状断言未翻转（FA-04 后续已翻转）。
- `targeted_regression.log`：spec §8.1 六文件 **81 passed**。
- `regression_and_baseline.log`：构建器 + FA-01 + 定向回归合并 **112 passed**。
- `postgres_matrix.log` / `postgres_matrix.xml`：`scripts/test_matrix.sh postgres -q` 全量 **2758 passed / 8 skipped / 0 failed**（1318.04s）。跳过原因以 XML 为准；未重复跑全量矩阵。
- `scan_fa02_evidence.py`：只读扫描真实 PASSWORD 值；`secret_scan.json` 为最终报告（含报告自身），要求 0 命中。
- 静态验证：`py_compile` 三个改动 Python 文件 + `git diff --check` 通过。

## 五项设计落点

1. 配置快照：构建时捕获同源版本、解析后的 Provider/模型、引擎、生成参数、超时、思考参数；运行结束后补实际引擎与回退原因，快照标识为脱敏 JSON SHA-256 前 16 位。
2. 上下文：`merge_session_messages` / `context_budget_with_prompt` / `fit_conversation_context` 为企微与直接 API 共用；`build_conversation` 接受独立合成历史，不读会话存储，只输出模板摘要/消息数/裁剪统计。
3. 工具目录：记录发现/内置、Schema 预算、写策略、白黑名单、可见数量各阶段候选数；执行器与审批 guard 未修改。
4. 按轮记录：`RecordingProvider` 委托真实 Provider，在适配后观察最终工具名、tool_choice、角色、调用引用、有效预算和生成参数；不存正文或随机 ID；透传 `adapter` 以保留 DeepSeek reasoning 回传语义。
5. 入口差异：企微经 `_execute(..., entrypoint="wecom")`，直接 API 默认 `execute`；身份、会话持久化与通道副作用仍由原入口管理；`/v1/execute` 请求/结果技术字段保持兼容，仅新增 `metadata.conversation` 观测字段。
