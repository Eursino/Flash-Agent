# 修复日志：企微入站图片/附件支持（t_fd917460）

> 人类实测缺口：企微发图片/附件给 Runtime，**Runtime 完全没收到**。
> 工作目录：`backend/flash-agent-backend`；分支 `t_fd917460`（隔离 worktree，
> 原因见 §8「并行与集成」）。

## 1. 根因（代码锚点）

| 位置 | 旧行为 | 后果 |
| --- | --- | --- |
| `runtime/channels/wecom_protocol.py::extract_text` | `image` → `"[图片]"`、`file` → `"[文件: name]"` | 媒体**从未下载**，模型只看到占位符 |
| `runtime/channels/wecom.py::InboundMessage` | 只有 `text` 字段 | 附件没有任何承载结构 |
| `runtime/channels/wecom.py::WeComChannel.handle` | 只按 `text` 走 runner，未知 `msgtype` 无分支 | 无文本的消息直接空转/被丢弃，**静默丢失** |
| 日志 | 只有「收到一条消息」 | 无法按消息类型分类排查（WC-002 未满足） |

## 2. 协议依据（可复核）

官方组织 `WecomTeam` 的 `wecom-aibot-python-sdk==1.0.1` 示例（已存证据
`docs/evidence/def014/official_sdk_evidence.txt:142-162`）：

```python
@ws_client.on("message.image")
async def on_image_message(frame):
    body = frame.get("body", {})
    image_url = body.get("image", {}).get("url")
    aes_key = body.get("image", {}).get("aeskey")
    buffer, filename = await ws_client.download_file(image_url, aes_key)
```

结论：回调体给的是**临时下载地址 `url` + 媒体密钥 `aeskey`**（`file` 段同构，另有
`name`；`voice` 段自带企微转写文本）；媒体文件本体是 **AES-256-CBC** 密文 ——
密钥 = `aeskey` base64 解码（32B），IV = 密钥前 16 字节，明文 PKCS#7 填充。

## 3. 入站管线（批次 1）

```
aibot_msg_callback.body
  └─ wecom_protocol.extract_media_refs()   # image/file/voice/video + mixed.msg_item 逐项
       └─ InboundMessage.media_refs        # 同步解析，不碰网络/磁盘
            └─ WeComChannel.handle()       # 去重 → 白名单 → 才下载
                 └─ MediaIngestor.ingest() # 下载 → AES 解密 → 落盘 → Attachment
                      └─ 消息文本 = 原文本 + 「类型|名称|大小|工作区路径」说明
```

- 落盘路径：`$FA_RUNTIME_WORKSPACE/media/<session>/<msg_id>_<i>.<ext>`
  （compose 已挂 `runtime-workspace:/workspace`，见 `docs/deployment/05_runtime.md`）；
  无 `FA_RUNTIME_WORKSPACE` 时回落到状态目录同级 `workspace/`（本地/测试）。
- 文件名只由安全字符 + 白名单扩展名组成；**原文件名只作展示名**，不参与拼路径。
- 下载/解密/类型/超限/写盘失败**逐条记录并由用户可见回执**，绝不静默。

### 上限（自定，已文档化于模块头部，可环境变量覆盖）

| 项 | 默认值 | 环境变量 |
| --- | --- | --- |
| 单个媒体大小 | 20 MiB | `FA_MEDIA_MAX_BYTES` |
| 单条消息媒体个数 | 10 | `FA_MEDIA_MAX_FILES` |
| 单次下载超时 | 20s | `FA_MEDIA_TIMEOUT_SECONDS` |

图片按**魔数**嗅探白名单（png/jpeg/gif/webp/bmp）；可执行/脚本类扩展名（`.sh/.py/.exe/…`）
一律拒绝落盘；下载地址只允许 `http/https`（拒绝 `file://` 等）。

已知限制（如实记录）：下载地址来自受信的企微长连接回调（服务端下发），因此**未做**
内网地址黑名单；若部署环境需要更严的 SSRF 防护，应在 `HttpMediaFetcher` 增加允许主机
白名单（配置项），不要靠「信任回调」的隐含假设。

## 4. 模型消费（批次 2）

`ExecuteRequest.attachments`（工作区**相对**路径 + kind/name/mime/size/sha256）→
`runtime/media_context.py`：

| provider 配置 | 行为 |
| --- | --- |
| 无 `vision` 或 `enabled=false` | 文件以「类型+名称+工作区路径」注入文本；图片**如实回执**「已收到图片，当前模型不支持视觉解析，已保存至工作区（路径）」 |
| `vision.enabled=true`（未绑定视觉 provider） | 主模型原生多模态：`content=[{"type":"text"},{"type":"image_url","image_url":{"url":"data:<mime>;base64,..."}}]` |
| `vision.enabled=true` + `vision.provider` 绑定 / 内联端点 | **双 provider**：图片先送视觉模型（`VISION_PREPASS_PROMPT`）→ 文字描述注入主模型，对话仍在主模型；视觉调用失败**降级**成如实回执，不让对话失败 |

- 附件路径必须是工作区内的相对路径：`realpath` 必须落在工作区下，绝对路径/`../`
  一律拒绝（`PATH_ESCAPE_REJECTED`/`ABSOLUTE_PATH_REJECTED`）—— 防任意文件读取。
- 张数/单张大小受 `vision.max_images`/`vision.max_bytes` 限制，超限部分**如实说明**
  只解析了前 N 张。
- 审批链路：附件随审批项持久化，**批准后的重放仍带附件**（写类操作照旧不绕审批）。

## 5. 未知 msgtype（WC-002）

- `SUPPORTED_MSG_TYPES = {text, voice, image, file, mixed, event}`；其余（`location`/
  `miniprogram` 等）→ 回执「暂不支持该消息类型（X）。目前支持：文本、图片、文件、语音。」
- 每条入站按 `msgtype` 分类计数 + 分类日志；`/v1/channels` 快照新增
  `inbound_types` / `media_ingested` / `media_failed` / `workspace`。
- 白名单 / 去重对媒体消息同样生效，且**校验在下载之前**（未授权发送者的附件不落盘）。

## 6. 契约变更（导出）

- `shared/protocols/config_schema.py`：`provider.vision`
  （`enabled/max_images/max_bytes/provider/base_url/model/api_key_ref`，未知键 400）+
  顶层 `providers`（具名 Provider，`api_key_ref` 只传引用，`additionalProperties=false`）。
- `shared/protocols/providers.py`：`parse_vision` / `resolve_vision_route` /
  `vision_contract()`（UI 提示联动的单一来源）+ `vision_contract()` 里三种模式说明。
- Runtime 内部 `POST /v1/execute`：新增 `attachments`（≤10 条）。
- 通道快照新增字段（见 §5）。Console OpenAPI 未变更（这些是 Runtime 内部/配置契约）。

## 7. 证据（全部亲跑）

| 项 | 命令 | 结果 |
| --- | --- | --- |
| 新增效果级用例 | `pytest tests/test_wecom_media_inbound.py -o addopts="" -q` | **12 passed** |
| 变异验证（跳过 AES 解密） | 同上（`decrypt_media` 直接返回密文） | **6 failed / 6 passed** —— 落盘字节、多模态 base64、双 provider 路由全部红灯，证明用例咬住真实行为 |
| 相关性回归 | `pytest tests/test_wecom_channel.py tests/test_wecom_protocol.py tests/test_def014_wecom_reply_protocol.py tests/test_profile_injection.py tests/test_mocks.py` | **69 passed** |
| 全量回归（含本卡全部提交） | `pytest -o addopts="" -q -p no:cacheprovider`（隔离 worktree `t_fd917460` @ `0c5d8b7`） | **741 passed / 1 skipped / 1 deselected / 0 failed（exit 0，382s）**（deselect 的那条见下方说明） |

效果级用例覆盖（**真实 WebSocket 协议 Mock + 真实 Runtime app + 真实 HTTP mock-llm**）：

1. `image` 帧（含加密 `aeskey`）→ 工作区文件**逐字节等于明文** + mock-llm 实收
   `data:image/png;base64,...` 多模态（vision=true）；
2. 同一帧 vision=false → mock-llm 实收文字摘要（含工作区路径），用户收到如实回执；
3. `file` 帧 → 落盘 `.pdf` + 上下文含原始文件名/路径/MIME；
4. 双 provider → 视觉端点实收图片、主模型实收文字描述（路由可判定）；
5. 白名单外用户发图 → 被拒、**零下载**、不进模型；
6. `location` 未知类型 → 如实回执 + 分类计数；
7. 错误 `aeskey` → 回执「解密失败」，密文不落盘、不进模型；
8. 模块级：解密往返、非图片魔数拒绝、路径穿越/绝对路径/图片 MIME 拒绝、超限拒绝、
   配置 schema 接受 `vision` 且拒绝未知键。

### 7.1 全量回归与唯一 deselect 的说明

本卡代码在自己的隔离 worktree 上跑全量：**741 passed / 1 skipped / 1 deselected（exit 0，382s）**。

被 deselect 的唯一用例：
`tests/test_openapi_contract_sync.py::test_contract_matches_live_app_spec[/opt/data/projects/flash-agent/docs/contracts/openapi.json]`
—— 它拿**共享的** `/opt/data/projects/flash-agent/docs/contracts/openapi.json` 与 live app spec
比对。该共享副本此刻被并行卡（AUD-004/005，主仓 `shared/protocols/channel_schema.py`
未提交改动）重新导出过，深比对后**全部 6 处差异**都只是 `allowed_users` 的说明文案
（`允许触发的企微 userid 白名单；**留空 = 未配置（fail-closed）**…`），**与本卡媒体改动无关**
（本卡未改任何 console 路由，worktree 内 `docs/contracts/openapi.json` 未变更）。
仓库内副本那一份 variant 在全量里照常通过（未被 deselect）。

复现证据（均为实跑）：

```bash
# 差异仅 6 处 description（probe：openapi_deep_diff）
total diffs: 6   # 全为 .../x-channel-settings-contract/channel_types/*/keys/allowed_users/description
# md5：worktree ce1ec9534ed9833b64c23515a83295f6 vs 共享副本 3d7c5b4b160bce2178839428f2124fd1（paths 均 86 条，无路由差异）
```

## 8. 并行与集成（必须读）

本卡执行期间，共享主仓（`backend/flash-agent-backend`）同时有 3 张 `backend_dev` 卡在改
**同一批文件**（`runtime/service.py`、`runtime/channels/wecom.py`、`runtime/channels/manager.py`、
`runtime/types.py`、`shared/protocols/channel_schema.py`，属 AUD-001/002/003、AUD-004/005、
AUD-006/007）。为避免覆盖他人未提交改动，本卡在**独立 worktree**
`/opt/data/projects/flash-agent/.worktrees/t_fd917460`（分支 `t_fd917460`，基于 `cea4d88`）
完成并提交，**未**在他人的脏工作区里改文件、也**未 push**。

合入方式（AUD 卡提交后由集成卡执行）：

```bash
cd /opt/data/projects/flash-agent/backend/flash-agent-backend
git merge --no-ff t_fd917460     # 预期仅 service.py / wecom.py / manager.py 需三方合并
```

`hotspot:` `runtime/service.py`、`runtime/channels/wecom.py`、`runtime/channels/manager.py`
—— 多卡并行改同一文件的冲突热点，建议编排侧后续串行化这三个文件。

### 8.1 合入结果（集成卡 t_a137363c）

- 合并提交：`89e0465`（`--no-ff`；first parent `20bcf04`＝合入时的 main tip，
  second parent `58e10e4`＝本分支证据定稿）。
- 冲突文件与处理口径（**双方改动全保留**，未整文件取一侧）：
  - `runtime/service.py`：`ExecuteRequest` 同时保留审批字段
    （`approved_tool_calls`/`write_enabled`/`write_authorized`/`dry_run`）与 `attachments`；
    `_prepare()` 里的媒体块接到 FR-013 抽出的 `_ExecutionEnv`（新增 `media` 字段，
    `RunRequest.messages=media.messages`，`_execute` 写 `metadata["media"]=media.as_dict()`）；
    `_channel_runner` 同时接受 `ChannelRunContext`（审批 runner）与附件列表
    （`accepts_media` 旧三参约定），附件按 `(kind,path,sha256)` 幂等去重后进
    `ExecuteRequest.attachments`，同时保留 `tools`/审批字段与关键词兜底闸门。
  - `runtime/channels/wecom.py`：导入取并集；`ApprovalStore.create` 同一审批项同时落
    `approval_reason`/`pending_tool_calls`/`risk_level` 与 `attachments`（批准后重放仍带
    附件上下文）；白名单处 AUD-004 空白名单 fail-closed 如实回执与本报「校验在下载之前」
    的拒绝日志同处生效；合并后**同名的两个** `_invoke_runner` 收敛为一个（审批 runner 走
    `context.attachments`，旧 runner 走两参 / `accepts_media` 三参）；挂起回执统一用
    `approval_notice`（含待执行工具与风险级）；`approve` 重放路径同时支持
    `resume_context`（AUD-001 真实重放）与附件回填。
  - `runtime/channels/manager.py`：建通道同时注入 `approval_runner`（AUD）与
    `media=MediaIngestor`（媒体）。
  - `runtime/channels/runner_result.py`（非冲突，为承接附件新增字段）：
    `ChannelRunContext.attachments`。
- 合入后验证（隔离 worktree，内容＝`89e0465` 树）：
  - `tests/test_wecom_media_inbound.py` → **12 passed**；
  - 定向（wecom channel/wiring + audit tool chain + aud006/007 + aud004/005）→ **101 passed**；
  - 全量 `pytest -o addopts="" -q` → **848 passed / 2 skipped / 1 failed**。
  - 唯一失败 `tests/test_bug_r3_001_provider_failure.py::test_end_to_end_provider_500_approval_failed_then_retry`
    （「失败尝试不落 user 轮」断言）在**未合并的 main `7150494` 上同样失败**
    （基线全量：833 passed / 2 skipped / 3 failed，另 2 条 FR-013 用例已被并行提交
    `aade374` 修好）→ 属既有失败，与本卡无关；合入本身使通过数 833 → 848（+15）。
- openapi 副本：仓库内 `backend/flash-agent-backend/docs/contracts/openapi.json` 与 app
  spec 一致（`tests/test_openapi_contract_sync.py` 仓库副本 1 passed）；「三副本」中的
  `frontend/.../docs/contracts/openapi.json` **不存在**（前端无该副本）；项目级
  `/opt/data/projects/flash-agent/docs/contracts/openapi.json` 当时**领先于 main**
  （多出并行卡 SEC-007 的 `/api/v1/confirmations*` 3 条路由 + 6 处 secrets 相关差异），
  属并行卡在途导出，本卡未覆写。
- worktree：合入并验证后 `git worktree remove /opt/data/projects/flash-agent/.worktrees/t_fd917460`
  （分支 `t_fd917460` 保留）。

## 9. 未完成项（已在看板建卡，不在本卡范围）

**出站媒体工具**（lead 规格第 4 点：「把 /workspace 下文件/图片发回企微」）**未实现**：
需要企微 aibot 的**媒体上传**协议（`upload_media` → `media_id`）与 runner 本地工具注册面，
且必须与 AUD-001/002/003 正在落地的审批/工具链（`runtime/approvals.py`、
`runtime/channel_tools.py`）合并设计 —— 否则会出现「看起来能发、实际绕审批」的假能力。
另建卡跟进，本卡不伪造该能力。
