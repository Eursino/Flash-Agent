# R4 前端修复冒烟证据（t_448c0170 收尾卡）

日期：2026-11-22 · 代码 HEAD：`2dccf75`（本卡零代码改动，仅冒烟+归档）
修复来源：前序卡 t_2dbc30df 三 commit —— `ca48356`（BUG-R4-001 applied 全链路同源 + O-3 基线载入提示）/ `4c605b8`（BUG-R4-004 重建入口 + mock 镜像）/ `2dccf75`（17 用例，含 stateMachine 合计 39）。

## 冒烟方法

- 生产构建：`VITE_API_BASE_URL=http://127.0.0.1:18099 VITE_USE_MOCK=false npm run build`（进程级 env 覆盖，不改 .env 文件），`vite preview` 127.0.0.1:5173 伺服 dist。
- 真实后端：隔离 uvicorn 127.0.0.1:18099 + 一次性 SQLite 冒烟库（alembic upgrade head + bootstrap，`FA_DB_FS_GUARD_ENABLED=0` 因 scratch 在 NFS），CORS 显式放行 preview 源。
- 真实链路造数：HTTP API 建全局模板 company-default + 草稿 v1 + 注册 runtime；假 Runtime 以真实 WS 协议接入（HELLO→WELCOME→HEARTBEAT），发布后走 CONFIG_DESIRED→CONFIG_FETCH→CONFIG_PREPARED→CONFIG_APPLIED，applied 哈希取 Console 权威值（绝不本地伪造/改库）。
- 浏览器：真实 Chromium（CDP），API 登录 + cookie 注入，视口 1440x1700，截图经 vision 复核。

## 检查点结论（3/3 PASS）

| # | 检查点 | 结论 | 证据 |
|---|--------|------|------|
| ① | 发布 v1 → applied 后列表显示「已应用」+ 回滚入口可见 | PASS | `01_applied_status_rollback.png`（绿色「已应用」标签 + 对比/回滚按钮）；`wire_publish_netlog.txt`（POST :publish 200 status=published）；`ws_wire.log`（CONFIG_DESIRED/FETCH/PREPARED/APPLIED 全信封 + ACK ok）；`applied_marker.json`（sha256=0b51acf0…）；`wire_final_state.json`（版本 status=applied/apply_status=applied/applied_at；runtime desired==applied==18a1bbdd…，effective_config_sha256 与版本 body_sha256 逐字一致） |
| ② | Runtime 列表/详情「重建」入口 → 高风险对话框 + 必填原因 | PASS | `02a_runtime_list_recreate_entry.png`（操作列 详情/重启/重建/删除）；`02b_recreate_dialog_required_reason.png`（「确认执行：容器重建」+「高风险操作 · 不可逆影响」+ 排空/销毁/重建/保留数据卷/健康检查失败自动回滚说明 + 原因 0/200 空态确认按钮禁用）；`02c_runtime_detail_recreate_dialog.png`（详情页同规格对话框）。原因门控实测：空→disabled=true，填入 24 字→disabled=false。未实际执行重建（见限制） |
| ③ | 基于版本下拉「已载入 vN」提示（O-3） | PASS | `03_o3_base_loaded_v1.png`：选中 v1 后逐字显示「已载入 v1 的配置 body（仅本地预填，可继续编辑；提交将创建新草稿）」 |

## 三门禁（引用前序证据，本卡无代码改动不重跑）

前序卡对同一 HEAD（amend 经 `git diff 545e6a2 2dccf75` 证实纯 message 改动）全绿：
- `gate_build.log`：✓ built in 11.95s
- `gate_lint.log`：eslint 0 错
- `gate_tsc.log`：vue-tsc --noEmit 0 错
- `gate_vitest.log`：22 files / **441 passed (441)**
- `gate_vitest_new.log`：新增 2 files / **39 passed (39)**

本卡另跑一次跨源生产 build（13.40s，exit 0）用于冒烟伺服，非门禁重跑。

## 限制与如实说明

1. **BUG-R4-003（环境）**：宿主机 Node Docker API（TLS 2376）未启用，重建只能验证「入口 + 风险对话框如实 + 必填原因门控」，未实际执行容器重建，不声称容器真被重建。
2. **一次性瞬时 401**：冒烟中途出现过一次 `GET /config-versions` 401（前端跳 /login?expired=1）。排查：DB 两条会话均 revoked_at=null、expires_at 次日，后端无 idle 超时逻辑；重新登录注入 cookie 后 90s 轮询（10 次 /auth/me）全部 200，未复现。未定位为产品缺陷，按环境瞬时事件记录；后续发布/应用全链路在稳定会话下完成。
3. 冒烟凭据随机生成仅存 scratch，收尾已连同冒烟库/进程/浏览器会话全部清理，宿主机零残留。

## 文件清单（15）

截图 5：01 / 02a / 02b / 02c / 03
wire 5：wire_final_state.json / wire_publish_netlog.txt / ws_wire.log / applied_marker.json / fake_runtime.log
门禁 5：gate_build.log / gate_lint.log / gate_tsc.log / gate_vitest.log / gate_vitest_new.log