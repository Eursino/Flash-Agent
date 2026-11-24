# Vision UI 浏览器冒烟报告（t_1d7c7869 收尾归档）

- 日期：2026-11-24（UTC）
- 代码：分支 `t_70312917` @ `b78f551ec81039467d8d50fa6e10ec21d2bda049`（父 `798b05f`，未 push）
- 环境：vite dev server @ 127.0.0.1:5173（worktree `.worktrees/t_70312917`，`VITE_USE_MOCK=true`，MSW mock，env 经 `vite.loadEnv` 运行时注入，未复制 .env）
- 账号：admin（演示口令来自主树 .env，仅变量传递，不回显）
- 方法：SPA 侧边栏导航（mock sessions 为内存 Map，整页跳转会掉线）；截图用 CDP `Page.captureScreenshot`；对话框关闭需 `Page.bringToFront`（见工程日志「环境发现」）

## 检查点（8/8 PASS）

| # | 截图 | 检查点 | 结果 |
|---|------|--------|------|
| A | A_config_vision_dual_model.png | 配置发布中心「新建配置版本（草稿）」基于 `v1 研发组初始模板`：vision-enabled 勾选、具名 Provider 行 `vl / http://vl:8001/v1 / qwen-vl-max`、双 provider 路由预览 | PASS |
| A2 | A2_config_vision_disabled_warning.png | 关闭 vision 开关后的纯文本警告文案（随后复原 enabled 并取消） | PASS |
| B | B_runtime_vision_dual_model.png | Runtime 详情 rt-dev-01「配置」tab 视觉能力绿框三行 + diff 表 + 三级继承 SHA-256 `a5a6cbca29a1…` | PASS |
| C1 | C1_channel_text_only_warning.png | 企微 Channel 列表「图片输入」列：两条 wecom `不支持图片输入`（warning）、CLI `未知` | PASS |
| C2 | C2_channel_form_text_only.png | 编辑财务通道（归属 rt-fin-01 / finance-assistant-01）表单纯文本警告全文 | PASS |
| C3 | C3_channel_form_dual_model.png | 归属临时切到 dev-assistant-01（rt-dev-01）→ 双 provider 预览 + 上限 6 张 / 10.0 MiB | PASS |
| C4 | C4_channel_vision_enabled.png | 保存后列表绿色 tag `支持图片 · 双 provider 委托` + toast `Channel 已更新`（对话框已关闭，列表无遮挡） | PASS |
| D | D_provider_vision_hint.png | Provider 管理页 vision 提示全文 + 4 行预设（含 deepseek-chat 纯文本） | PASS |

C4 取证后已将财务通道归属还原 rt-fin-01（两条 tag 恢复 `不支持图片输入`）；mock 为内存态，dev server 终止后全部丢弃，无持久化副作用。

## 逐字文案实证（DOM 文本 + 截图双证）

- Runtime 绿框（B）：
  - `双 provider：看图走视觉模型 qwen-vl-max（http://vl:8001/v1），对话走主模型`
  - `视觉端点：vl → http://vl:8001/v1（qwen-vl-max）； 对话端点：主模型 mock-small。`
  - `上限：6 张 / 单张 10.0 MiB。`
- 通道表单双模型（C3）：同上首行 + `上限：6 张 / 单张 10.0 MiB（dev-assistant-01 生效配置）`
- 通道列表 tag（C1/C4）：`支持图片 · 双 provider 委托` / `不支持图片输入` / CLI `未知`
- 通道表单警告（C2）：`该模型不支持图片输入（finance-assistant-01）` + `发送的图片不会被模型解析：附件仅保存至工作区（/workspace/media/<会话>/），回复会如实说明未解析（企微回执原文：「已收到图片，当前模型不支持视觉解析，已保存至工作区」）。如需看图，请在 Runtime 生效配置声明 provider.vision：主模型原生多模态，或绑定视觉 provider（看图走视觉模型，对话走主模型）。`
- 编辑器警告（A2）：`该模型不支持图片输入（mock-small）`
- Provider 页（D）：`视觉能力（图片输入）不是预设字段：在 Runtime 生效配置的 provider.vision 声明（是否支持图片 / 单条消息最大图片数 / 单张大小上限），并可用顶层 providers 组合「主模型 + 视觉模型」（看图走视觉模型，对话走主模型）。` + `纯文本模型（如 deepseek）未声明 vision 时，通道会如实提示「该模型不支持图片输入」，图片仅保存至工作区、不会被解析。` + 链接 `去配置发布中心编辑 vision`
- Runtime 错误态（源码证实，未触发）：`视觉配置无效（运行期 fail-closed，按不支持图片输入处理）`

## 冒烟数据

rt-dev-01 / dev-assistant-01 / grp-dev / cv-dev-v1（desired=applied）；vision{enabled:true, max_images:6, max_bytes:10485760, provider:'vl'}；providers[vl → qwen-vl-max @ http://vl:8001/v1]；主模型 mock-small（纯文本）。通道：chan-wecom（财务, rt-fin-01, mock-bot-finance）、chan-wecom-offline（rt-sup-02）、chan-cli（未归属）。