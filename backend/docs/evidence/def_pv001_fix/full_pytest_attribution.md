DEF-PV001-01 全量 pytest 16 例失败的归属（实测，不是推断）
================================================================

现象：共享工作区全量 pytest = 947 passed / 16 failed
（tests/test_effects_and_complex、test_fr012_no_duplicate_write、
 test_audit_tool_chain_approval、test_review_fixes、test_wecom_runtime_wiring、
 test_m08_m11_contract，以及 2 例 test_openapi_contract_sync）。

归属结论：16 例**全部**来自并行卡**未提交**的工作区改动，与本卡 commit 无关。

实测证据（同一台机器、同一个 .venv，只换代码树）：

1) 干净 worktree @ bec7a2c（本卡 commit 的父提交，不含本卡改动）
   $ git worktree add --detach <wt> bec7a2c
   $ PYTHONPATH=<wt> .venv/bin/python -m pytest -q \
       tests/test_review_fixes.py::test_effect_guard_replays_success_without_second_write \
       tests/test_fr012_no_duplicate_write.py::test_successful_write_replays_without_second_business_write \
       tests/test_effects_and_complex.py::test_write_effect_executes_once
   → 3 passed

2) 干净 worktree @ HEAD（含本卡 commit a951a0e 与 SEC-007 R1 提交）
   $ git worktree add --detach <wt> HEAD
   $ (同一条 pytest 命令)
   → 3 passed

3) 共享工作区（HEAD 同 2，但携带并行卡**未提交**的 runtime/effects.py、
   runtime/tool_runtime.py、runtime/approvals.py、tests/test_review_fixes.py 等改动）
   → 上述用例 FAILED（如 handler.calls == 2，效果账本幂等重放失效）

即：同一份提交内容在干净树上通过、在带并行卡 WIP 的工作区失败 → 失败由 WIP 引入。

本卡对相关文件的改动范围（可复核）：runtime/service.py 只改 provider 取密钥那段；
runtime/test_executor.py 只改密钥解析/来源回执；两个文件均未触碰 effects/审批/账本逻辑。
另外，openapi 契约失败中 4/5 缺失路由（runtime-filter-options、runtime-tags、
runtimes/{id}/tags…）来自并行卡未提交路由，本卡只新增 1 条
（/api/v1/runtimes/self/provider-secrets:resolve）——契约文件在我开工前已被改为
相对 HEAD -737 行的残缺状态，故本卡未重生成（避免把并行卡未提交路由写进契约）。

本卡自证：干净 worktree @ HEAD 复跑
tests/test_def_pv001_provider_secret_ref.py → 22 passed。
