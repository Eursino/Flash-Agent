# MAJOR-2 同源自查

对 `runtime/equivalent_l4.py` 与 `runtime/service.py` 的目录构造调用点对照如下：

- 等价 L4：`runtime/equivalent_l4.py:340-355`
  - `build_local_tools(config, runtime_store=executor.store)`
  - `extra_specs=local_specs`
  - `write_tools_enabled = write_tools_allowed() or write_approval_required`
- 企微：`runtime/service.py:1890-1906`
  - `_local_tools(config, audit_context=...)`
  - `extra_specs=[tool.to_spec() for tool in _local_tools(...)]`
  - `write_tools_enabled=write_tools_allowed() or write_approval_required`
- 两者最终都调用 `build_channel_tool_payloads(...)`；差异仅为等价 L4 的 `mcp_url=executor.mcp_url or None` 与企微运行入口自身的上下文参数，不属于工具面构造参数分叉。
- `pinned_tool_names` 仍在目录构建后按 Schema 预算保留 privileged local tool；`c4af608` 的 pinned 用例修前 1 failed、修后所属文件 28 passed。

结论：local specs 与写工具开关已同源，没有发现第三处工具面参数分叉。
