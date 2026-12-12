# 开发日志 · 企微 Channel「创建期默认层」（新建表单预填官方长连接地址）

- 卡号：`t_65b923c2`（后端）
- 日期：2026-11-24
- 工作目录：`/opt/data/projects/flash-agent/backend/flash-agent-backend`
- 基线 HEAD：`c17a4ae`
- 本地 commit（**未 push**）：见本节下方「提交」小节

## 1. 人类要求

建企微 Channel 时要**默认填入官方长连接地址**，不要每次手填。

事实基线（lead 已核实）：官方长连接地址是 **`wss://openws.work.weixin.qq.com`**
（部署指南 07 章 §企微的专用 ws 网关，不是 `https://qyapi.weixin.qq.com/cgi-bin/websocket`）。

## 2. 设计：两层默认值，互不干扰

问题的本质是**同一对键上并存两种「默认」含义**：

| 层 | 字段 | 语义 | 谁消费 |
|---|---|---|---|
| 运行期 | `SettingSpec.default` → `defaults` | `""` 有**既定含义**：`long_connection_url` 留空=不做长连接（仅出站）；`outbound_url` 留空=走长连接回帧出站 | `apply_channel_defaults()` → `WeComConfig.from_settings()` → 适配器 |
| 创建期 | `SettingSpec.creation_default` → `creation_defaults` | 新建表单**预填**值 | Console 前端「新建 Channel」表单 |

因此**不修改**运行期层，只新增一层：

- `shared/protocols/channel_schema.py`
  - 新增常量 `WECOM_OFFICIAL_LONG_CONNECTION_URL = "wss://openws.work.weixin.qq.com"`
    作为**唯一事实源**（MINOR-05：默认值不得有第二套硬编码）；
  - `SettingSpec` 新增 `creation_default` 字段，默认值用哨兵 `CREATION_DEFAULT_UNSET`
    （未声明的键在预填时回落到运行期 `default`，语义显式）；
  - `long_connection_url` 声明 `creation_default=WECOM_OFFICIAL_LONG_CONNECTION_URL`；
    `outbound_url` 显式声明 `creation_default=""`（企微机器人标准出站=长连接回帧，无需 URL ——
    契约里写明「别让人误填 URL」）；
  - 新增 `channel_settings_creation_defaults(channel_type)`，`channel_settings_contract()`
    在每个通道类型下多输出一个 `creation_defaults`（**完整键集**，前端可整组回填）。
- `runtime/channels/wecom_protocol.py`：`DEFAULT_BOT_WS_URL` 改为引用同一常量
  （`OFFICIAL_GATEWAY_HOST` 由该 URL 派生），协议层不再有第二份字面量。
  依赖方向仍是 `runtime → shared`（`shared` 只依赖标准库）。
- `console/api/schemas.py`：`ChannelTypeSettingsOut` 增 `creation_defaults` 字段
  （否则响应模型会把新增字段**静默丢弃**）。导出响应结构见下。

### 明确不改的东西（运行期语义守护）

- `channel_settings_defaults()` / `apply_channel_defaults()` 逻辑一行未动；
- `runtime/channels/wecom.py` 的 `WeComConfig` 默认值未动（`long_connection_url=""`）；
- `POST /api/v1/channels` **不注入**创建期默认值 —— 用户不填就还是空，
  预填只发生在前端表单。

## 3. API 口径

`GET /api/v1/channels/settings-schema`（同时内联在 OpenAPI 的
`x-channel-settings-contract`）每个通道类型现在是：

```json
{
  "channel_types": {
    "wecom": {
      "keys": { "long_connection_url": {"type": "endpoint", "default": "", "...": "..."} },
      "defaults":         {"long_connection_url": "", "outbound_url": "", "heartbeat_seconds": 15, "...": "..."},
      "creation_defaults":{"long_connection_url": "wss://openws.work.weixin.qq.com", "outbound_url": "", "...": "..."}
    }
  },
  "unknown_key_behavior": {"status": 400, "code": "INVALID_CHANNEL_SETTING"}
}
```

前端建 Channel 时用 `creation_defaults` 预填；`defaults` 仍代表运行期语义（`""` 有含义），
契约里已写明「不要拿 `defaults` 预填新建表单」。

## 4. 测试与证据

新增 `tests/test_wecom_creation_defaults.py`（14 条，全绿）：

1. 官方地址核对 + 协议层/契约层同源（`DEFAULT_BOT_WS_URL`、`OFFICIAL_GATEWAY_HOST`）；
2. `creation_defaults` 预填官方地址、`outbound_url` 为空、键集与 `keys`/`defaults` 一致、
   且**只有** `long_connection_url` 一个键被创建期层改写；
3. 非 wecom 通道类型 `creation_defaults == defaults`（无覆盖）；
4. 哨兵语义：只有 `long_connection_url`/`outbound_url` 声明了创建期值；
5. 预填值能通过写入口径校验（`normalize_channel_settings`）——"默认填进去的表单"提交即 201；
6. 运行期不回归：`apply_channel_defaults`/`WeComConfig` 仍为 `""`；
7. API：`settings-schema` 返回 `creation_defaults` 且 `defaults` 未被污染；
8. OpenAPI `x-channel-settings-contract` 同样含 `creation_defaults`；
9. `POST /api/v1/channels` 不注入预填值；
10. 照预填值整组提交仍 201 且原样落库。

证据（`docs/evidence/wecom_creation_defaults/`）：

- `probe_creation_defaults.py` / `.log`：契约层 + 运行期层对照快照；
- `pytest_full.log`：全量 `pytest` 一次，**707 passed, 1 skipped, 0 failed（708 收集，218.58s）**。
  说明：本次全量跑在**共享工作目录**内进行，当时树上有另一张卡（profile 注入）尚未提交的
  改动，故 708 的收集数含该卡新增用例；本卡 14 条用例单独跑亦全绿
  （`tests/test_wecom_creation_defaults.py`）。

契约导出：`scripts/export_openapi.py` 重跑，仓库副本
`docs/contracts/openapi.json` 与项目级 `../../docs/contracts/openapi.json`
逐字节一致（86 paths）。`tests/test_openapi_contract_sync.py` 复核通过。

## 5. 提交

见 `git log`（本地 3 个 commit，**未 push**）。

## 6. 后续（不属于本卡）

前端 `src/utils/channelContract.ts` / `ChannelView.vue` 需要改成用
`creation_defaults` 预填新建表单（当前仍可能用 `defaults`，于是建企微 Channel 时
地址还是空）——建议由前端卡承接，后端契约已就绪。
