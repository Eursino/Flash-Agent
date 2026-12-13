# FA-05 业务判定证据

- 分支：`v1.4/fa05-task-status`；实现检查点 `04c48bd`，负向/空场景 `8c30b88`，取消语义 `fc4f38c`。
- `before_new_feature_red.log`：同一组新验收在基线代码上的 RED（字段缺失）。
- `before_fa01_fa04.log`：main `2a370b5` 的 FA-01~04 聚焦回归 123P。
- `after_unit.log`：T06/T07/T08 + Console 映射 23P；`FA05_RECORD_EVIDENCE=1` 生成动态合同号证据。
- `t_fast_tool_assertion.json`：T06 逐字段；`t_complex_assertion.json`：T07 正确链；`t_fast_tool_unbound.json`：旧用例仅技术结论。
- `targeted_after.log`：定向六文件 + FA-01~04 + 新验收（PG）。
- `postgres_matrix.log` / `postgres_matrix.xml`：最终提交全量 PG 矩阵。
- OpenAPI **受管 4 副本**（backend 分支树 / 项目 docs / 前端 docs / 前端 contract-snapshot）MD5 均为 `724f75dd4151b79c39a462e064b8e5e0`；磁盘其余同哈希 JSON 由 `../v14_fa05_fix_r1/openapi_manifest.json` 逐份列明。本次改的是 Runtime 请求/结果与 Console 自由 JSON 投影，Console OpenAPI 结构无漂移；TS 镜像已同步校验。
- `secret_scan.json`：真实 PASSWORD 值只读扫描，0 命中。
- 所有模型/ERP 交互均为 FA-01 loopback HTTP 替身；PG 为测试服务器隔离 schema；宿主机项目容器 0，真实外部连接 0。
