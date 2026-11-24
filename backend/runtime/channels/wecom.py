"""企业微信 Channel 适配器（WC-001~006，开发期使用 Mock 长连接）。

协议语义按需求实现，真实 SDK 验证留到测试阶段：

- 长连接：``WeComLongConnection`` 带心跳、指数退避重连、断线补发/去重；
- 消息去重/幂等：``msg_id`` 持久化去重（TTL），重复消息不重复响应/不重复业务写入；
- 白名单：allowed_users / allowed_groups；群聊 ``@`` 触发（require_mention）；
- Session 隔离：``runtime|wecom|user_id|conversation_id``，私聊 ``dm:<user>``、
  群聊 ``group:<chat_id>`` 互不串话；
- 即时确认：ack_message 单独发送，且不表示任务成功；
- 分段回复：按 ``max_segment_chars`` 切分，段间保留顺序与 trace 关联；
- 写任务审批：写类任务先挂起，审批通过后只执行一次（幂等）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Protocol

from runtime.config_store import RuntimeStateStore
from runtime.context_budget import SessionKey, is_reset_command
from runtime.channels.media import (
    Attachment,
    IngestResult,
    MediaIngestor,
    MediaLimits,
    MediaRef,
)
from runtime.channels.runner_result import ChannelRunResult, normalize_runner_result
from runtime.channels.wecom_protocol import (
    AuthenticationError,
    Callback,
    HeartbeatTimeout,
    MEDIA_MSG_TYPES,
    ProtocolError,
    RespondError,
    SUPPORTED_MSG_TYPES,
    extract_media_refs,
    extract_text,
    mentions_bot,
    message_type,
    stream_body,
)
from shared.protocols.channel_schema import apply_channel_defaults

logger = logging.getLogger("flashagent.runtime.channels.wecom")

WRITE_HINTS = ("创建", "新建", "提交", "修改", "删除", "写入", "create", "update", "delete",
               "submit", "insert", "patch", "write")

#: 断线重连退避的硬上限（需求 WC-002：≤30s）。契约层已拒绝 >30 的配置，
#: 这里再夹一次，保证历史库中已存的大值也不会让退避突破 30 秒。
RECONNECT_MAX_CAP_SECONDS: float = 30.0


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _atomic_write(path: Path, payload: dict[str, Any]) -> None:
    import tempfile

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


@dataclass(slots=True)
class WeComConfig:
    bot_id: str
    runtime_id: str
    name: str = ""
    allowed_users: list[str] = field(default_factory=list)
    allowed_groups: list[str] = field(default_factory=list)
    require_mention: bool = True
    ack_message: str = ""
    max_segment_chars: int = 1200
    write_approval_required: bool = True
    dedupe_ttl_seconds: int = 300
    reconnect_max_seconds: float = 30.0
    heartbeat_seconds: float = 15.0
    long_connection_url: str = ""
    #: 出站发送地址（http(s)）；空表示走长连接回帧
    outbound_url: str = ""
    #: BotSecret 所在环境变量名（SecretRef 注入点）；空表示不注入凭据（仅 Mock 允许）
    secret_env: str = ""
    #: SecretRef 名称（仅用于日志/可观测，绝不含明文）
    secret_ref_name: str = ""

    @classmethod
    def from_settings(
        cls, settings: dict[str, Any], *, runtime_id: str, name: str = ""
    ) -> "WeComConfig":
        # MINOR-05：默认值只从契约源 ``shared.protocols.channel_schema`` 取，
        # 适配器不再硬编码第二套默认值（避免「契约改了、Runtime 没改」的漂移）。
        settings = apply_channel_defaults("wecom", settings)
        return cls(
            bot_id=str(settings.get("bot_id") or ""),
            runtime_id=runtime_id,
            name=name,
            allowed_users=list(settings.get("allowed_users") or []),
            allowed_groups=list(settings.get("allowed_groups") or []),
            require_mention=bool(settings.get("require_mention", True)),
            ack_message=str(settings.get("ack_message") or ""),
            max_segment_chars=int(settings.get("max_segment_chars", 1200)),
            write_approval_required=bool(settings.get("write_approval_required", True)),
            dedupe_ttl_seconds=int(settings.get("dedupe_ttl_seconds", 300)),
            reconnect_max_seconds=float(settings.get("reconnect_max_seconds", 30)),
            heartbeat_seconds=float(settings.get("heartbeat_seconds", 15)),
            long_connection_url=str(settings.get("long_connection_url") or ""),
            outbound_url=str(settings.get("outbound_url") or ""),
            secret_env=str(settings.get("secret_env") or ""),
            secret_ref_name=str(settings.get("secret_ref_name") or ""),
        )


@dataclass(slots=True)
class InboundMessage:
    msg_id: str
    user_id: str
    chat_type: str  # single | group
    chat_id: str = ""
    text: str = ""
    mentions_bot: bool = False
    timestamp: str = ""
    #: 回调 ``msgtype``（text/image/file/voice/mixed/...）：WC-002 的分类日志与
    #: 「未知类型如实回执」都以此为准，不再靠「文本是否为空」猜测。
    msg_type: str = ""
    #: 待下载的媒体引用（协议解析结果，未落盘）；由通道异步下载后填进 attachments。
    media_refs: list[MediaRef] = field(default_factory=list)
    #: 已下载并落盘到工作区的附件（图片/文件/语音/视频）。
    attachments: list[Attachment] = field(default_factory=list)
    #: 媒体接收失败明细（``kind/name/code/detail``）：必须回执给用户，不许静默。
    media_errors: list[dict[str, Any]] = field(default_factory=list)
    #: 是否被强制转成可读回复的「不支持类型」消息（如 location/miniprogram）。
    unsupported_type: str = ""

    @property
    def conversation_id(self) -> str:
        return f"group:{self.chat_id}" if self.chat_type == "group" else f"dm:{self.user_id}"

    @property
    def supported_type(self) -> bool:
        return not self.msg_type or self.msg_type in SUPPORTED_MSG_TYPES

    def session_key(self, runtime_id: str) -> str:
        return SessionKey(
            runtime_id=runtime_id, channel="wecom", user_id=self.user_id,
            conversation_id=self.conversation_id,
        ).as_string()


def inbound_from_callback(callback: Callback) -> InboundMessage:
    """把真实协议回调（``aibot_msg_callback`` 的 ``body``）映射成 ``InboundMessage``。

    字段依据官方 SDK ``types/message.py`` / ``client.py``：``msgid``、``from.userid``、
    ``chattype``、``chatid``、``create_time``、``msgtype`` + 各类型内容对象。

    媒体消息（image/file/voice/video/mixed）的 ``url`` + ``aeskey`` 解析成
    :attr:`InboundMessage.media_refs`，由通道在**白名单/去重校验之后**下载并落盘
    （人类实测缺口 t_fd917460：旧实现只生成 ``[图片]`` 占位符，媒体从未下载）。
    """
    body = callback.body
    chat_type = str(body.get("chattype") or "single")
    from_info = body.get("from")
    user_id = ""
    if isinstance(from_info, dict):
        user_id = str(from_info.get("userid") or "")
    user_id = user_id or str(body.get("from_userid") or "unknown")
    chat_id = str(body.get("chatid") or (user_id if chat_type == "single" else ""))
    msg_id = str(body.get("msgid") or "")
    if not msg_id:
        msg_id = f"{chat_id}_{body.get('create_time') or ''}"
    msg_type = message_type(body)
    return InboundMessage(
        msg_id=msg_id,
        user_id=user_id,
        chat_type=chat_type,
        chat_id=chat_id,
        text=extract_text(body),
        mentions_bot=mentions_bot(body),
        timestamp=str(body.get("create_time") or ""),
        msg_type=msg_type,
        media_refs=[MediaRef(**item) for item in extract_media_refs(body)],
    )


class DedupeStore:
    """按 msg_id 的去重（TTL）；持久化保证断线重连/进程重启后仍有效。"""

    def __init__(self, path: str | Path | None, *, ttl_seconds: int = 300) -> None:
        self.path = Path(path) if path else None
        self.ttl_seconds = ttl_seconds
        self._seen: dict[str, float] = {}
        if self.path is not None:
            try:
                value = json.loads(self.path.read_text(encoding="utf-8"))
                self._seen = {str(k): float(v) for k, v in (value.get("seen") or {}).items()}
            except (OSError, ValueError, AttributeError):
                self._seen = {}

    def _prune(self, now: float) -> None:
        cutoff = now - self.ttl_seconds
        self._seen = {k: v for k, v in self._seen.items() if v >= cutoff}

    def seen(self, msg_id: str) -> bool:
        now = time.time()
        self._prune(now)
        return msg_id in self._seen

    def mark(self, msg_id: str) -> None:
        now = time.time()
        self._seen[msg_id] = now
        if self.path is not None:
            _atomic_write(self.path, {"seen": self._seen})


class ApprovalStore:
    """写任务审批（WC-006）：挂起 → 批准/拒绝 → 最多执行一次。"""

    def __init__(self, path: str | Path | None) -> None:
        self.path = Path(path) if path else None
        self._items: dict[str, dict[str, Any]] = {}
        if self.path is not None:
            try:
                self._items = json.loads(self.path.read_text(encoding="utf-8")).get("items", {})
            except (OSError, ValueError, AttributeError):
                self._items = {}

    def _persist(self) -> None:
        if self.path is not None:
            _atomic_write(self.path, {"items": self._items})

    def create(self, *, message: InboundMessage, session_key: str, text: str) -> dict[str, Any]:
        approval_id = str(uuid.uuid4())
        item = {
            "id": approval_id,
            "status": "pending",
            "msg_id": message.msg_id,
            "user_id": message.user_id,
            "chat_type": message.chat_type,
            "chat_id": message.chat_id,
            "session_key": session_key,
            "text": text,
            # 附件随审批项一起持久化：批准后的重放必须仍带附件上下文
            # （否则「带图写任务」批准后图片凭空消失，等于静默丢弃）。
            "attachments": [item.to_payload() for item in message.attachments],
            "created_at": utc_now(),
            "decided_at": None,
            "decided_by": None,
            "executed": False,
            # MINOR-03：执行前先原子 claim，避免两个并发 approve 在 await runner()
            # 期间都通过 ``executed=False`` 检查而重复执行业务写。
            "claimed": False,
            "claimed_at": None,
            # MAJOR-01：执行失败（runner 抛错/不可用）时释放领取权并标记 failed，
            # 让列表如实呈现「执行失败、可再次批准」，而不是报成 approved/in_progress。
            "failed": False,
            "failed_at": None,
            "failed_error": None,
            "result": None,
        }
        self._items[approval_id] = item
        self._persist()
        return item

    def get(self, approval_id: str) -> dict[str, Any] | None:
        return self._items.get(approval_id)

    def pending(self) -> list[dict[str, Any]]:
        """待审批列表（``status == "pending"``），供控制面/API 查询。"""
        return [dict(item) for item in self._items.values() if item.get("status") == "pending"]

    def snapshot(self) -> list[dict[str, Any]]:
        """全部审批项（按创建顺序），供控制面列表查询（DEF-015）。"""
        return [dict(item) for item in self._items.values()]

    def decide(self, approval_id: str, *, approved: bool, decided_by: str) -> dict[str, Any]:
        item = self._items.get(approval_id)
        if item is None:
            raise KeyError(approval_id)
        if item["status"] == "pending":
            item["status"] = "approved" if approved else "rejected"
            item["decided_at"] = utc_now()
            item["decided_by"] = decided_by
            self._persist()
        return item

    def mark_executed(self, approval_id: str, result: dict[str, Any]) -> None:
        item = self._items[approval_id]
        item["executed"] = True
        # 执行成功即清除失败标记：``failed`` 只描述「最近一次执行尝试失败」。
        item["failed"] = False
        item["failed_at"] = None
        item["failed_error"] = None
        item["result"] = result
        self._persist()

    def claim(self, approval_id: str) -> bool:
        """原子领取执行权（同步字典操作，不跨 await）；只有第一个调用者返回 True。"""
        item = self._items.get(approval_id)
        if item is None:
            raise KeyError(approval_id)
        if item.get("executed") or item.get("claimed"):
            return False
        if item.get("status") != "approved":
            return False
        item["claimed"] = True
        item["claimed_at"] = utc_now()
        self._persist()
        return True

    def release(self, approval_id: str, *, error: str = "") -> dict[str, Any]:
        """释放执行权并标记本次执行失败（MAJOR-01：失败路径不得永久占用 claim）。

        语义：``claimed=False`` 且 ``failed=True`` 落盘；``claimed_at`` 清空、失败原因
        记在 ``failed_error``（不对外暴露）。释放后该项在派生状态上为 ``failed``，
        可再次批准（``claim()`` 只拦 ``executed``/``claimed``，存储状态仍是 ``approved``）。
        """
        item = self._items.get(approval_id)
        if item is None:
            raise KeyError(approval_id)
        if item.get("executed"):
            # 已执行成功是终态，不允许被失败路径覆盖。
            return item
        item["claimed"] = False
        item["claimed_at"] = None
        item["failed"] = True
        item["failed_at"] = utc_now()
        item["failed_error"] = error or None
        self._persist()
        return item


#: 审批项对外的字段集（DEF-015：Runtime ``approvals`` 动作与 Console 列表/详情同源）。
#: ``failed`` 表示「最近一次执行尝试失败且已释放领取权」（可再次批准，成功后被
#: ``executed`` 覆盖）。
APPROVAL_STATES = ("pending", "approved", "rejected", "executed", "failed")


def approval_state(item: dict[str, Any]) -> str:
    """派生对外状态：已执行优先于失败，失败优先于存储状态。

    存储里已执行项仍记为 ``approved``，执行失败项也仍是 ``approved``（审批已通过），
    因此对外状态必须由 ``executed``/``failed`` 标记推导，不能直接回读存储状态。
    """
    if item.get("executed"):
        return "executed"
    if item.get("failed"):
        return "failed"
    status = str(item.get("status") or "pending")
    return status if status in APPROVAL_STATES else "pending"


def approval_payload(item: dict[str, Any]) -> dict[str, Any]:
    """审批项的对外结构（``GET /channels/{id}/approvals`` 与 ``approve`` 响应共用）。

    只暴露控制面需要的字段；``status`` 是派生状态
    （``pending|approved|rejected|executed|failed``），``executed`` 单独给出，保证 WC-006
    「明确最终执行状态」可判定。``failed`` 表示最近一次执行尝试失败且已释放领取权
    （可再次批准），成功执行后由 ``executed`` 覆盖。
    """
    return {
        "id": str(item.get("id") or ""),
        "status": approval_state(item),
        "executed": bool(item.get("executed")),
        "user_id": str(item.get("user_id") or ""),
        "chat_type": str(item.get("chat_type") or "single"),
        "chat_id": str(item.get("chat_id") or ""),
        "msg_id": str(item.get("msg_id") or ""),
        "text": str(item.get("text") or ""),
        "session_key": str(item.get("session_key") or ""),
        "created_at": item.get("created_at"),
        "decided_at": item.get("decided_at"),
        "decided_by": item.get("decided_by"),
        "result": item.get("result"),
    }


#: 拒绝回执里的任务摘要上限（字符）。全文已在审批项里，回执只需可辨识。
REJECTION_TASK_SUMMARY_CHARS = 300


def rejection_notice(item: dict[str, Any]) -> str:
    """拒绝回执文案（BUG-R4-002）：与批准回执对称，用户必须知道「被拒了、没执行」。

    批准路径把 runner 结果作为回执投递，拒绝路径此前**什么都不发**，用户被拒后
    收不到任何说明。这里给出「审批已拒绝」+ 任务摘要（让用户确认是哪条任务），
    长任务摘要截断，避免拒绝回执本身超长。
    """
    task = " ".join(str(item.get("text") or "").split())
    if len(task) > REJECTION_TASK_SUMMARY_CHARS:
        task = task[:REJECTION_TASK_SUMMARY_CHARS].rstrip() + "…"
    decided_by = str(item.get("decided_by") or "").strip()
    lines = [
        "审批已拒绝：本次写操作未执行，未产生任何业务变更。",
        f"任务摘要：{task or '（无内容）'}",
    ]
    if decided_by:
        lines.append(f"审批人：{decided_by}")
    approval_id = str(item.get("id") or "")
    if approval_id:
        lines.append(f"审批单号：{approval_id}")
    return "\n".join(lines)


def chunk_message(text: str, *, max_chars: int) -> list[str]:
    """按字符上限分段，尽量在换行处切分；保证顺序且不丢内容。"""
    limit = max(50, int(max_chars))
    if len(text) <= limit:
        return [text] if text else []
    segments: list[str] = []
    remaining = text
    while len(remaining) > limit:
        window = remaining[:limit]
        cut = window.rfind("\n")
        if cut < limit // 2:
            cut = limit
        segments.append(remaining[:cut])
        remaining = remaining[cut:]
    if remaining:
        segments.append(remaining)
    return segments


def is_write_task(text: str) -> bool:
    lowered = (text or "").lower()
    return any(hint in lowered for hint in WRITE_HINTS)


def _text_without_media_placeholders(message: InboundMessage) -> str:
    """去掉协议层的媒体占位符（``[图片]`` / ``[文件: x]``）。

    媒体消息的最终上下文是「附件说明（类型 + 名称 + 工作区路径）」，占位符只在
    没有媒体管线时才有意义；两者同时出现会让模型以为有第二份内容。
    """
    text = message.text or ""
    if message.msg_type in {"image", "file", "video"}:
        return ""
    if message.msg_type == "mixed":
        import re as _re

        text = text.replace("[图片]", "")
        text = _re.sub(r"\[文件:[^\]]*\]", "", text)
    return text


#: 通道 runner 回调：返回 :class:`ChannelRunResult`（推荐，可表达失败）或纯文本
#: （兼容旧的 ``Callable[..., str]`` 注入）。BUG-R3-001 之前只允许字符串，
#: Provider 故障无法表达「失败」，于是被通道记成「已执行」。
RunnerCallback = Callable[
    [str, str], Awaitable[ChannelRunResult | str] | ChannelRunResult | str
]


@dataclass(slots=True)
class HandleResult:
    status: str
    trace_id: str
    session_key: str
    segments: list[str] = field(default_factory=list)
    approval_id: str | None = None
    reply: str = ""
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "trace_id": self.trace_id,
            "session_key": self.session_key,
            "segments": self.segments,
            "approval_id": self.approval_id,
            "reply": self.reply,
            "reason": self.reason,
        }


class WeComChannel:
    def __init__(
        self,
        config: WeComConfig,
        *,
        store: RuntimeStateStore | None = None,
        runner: RunnerCallback | None = None,
        dedupe: DedupeStore | None = None,
        approvals: ApprovalStore | None = None,
        state_dir: str | Path | None = None,
        media: MediaIngestor | None = None,
        media_root: str | Path | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.runner = runner
        base = Path(state_dir) if state_dir else None
        self.dedupe = dedupe or DedupeStore(
            base / "wecom_dedupe.json" if base else None,
            ttl_seconds=config.dedupe_ttl_seconds,
        )
        self.approvals = approvals or ApprovalStore(
            base / "wecom_approvals.json" if base else None
        )
        # 入站媒体（图片/文件/语音/视频）：下载 → AES 解密 → 工作区落盘。
        # 未注入 media 且未给 media_root 时不做下载（只保留占位符 + 如实回执），
        # 绝不静默丢消息。
        if media is not None:
            self.media = media
        elif media_root is not None:
            self.media = MediaIngestor(root=media_root, limits=MediaLimits.from_env())
        else:
            self.media = None
        self.log: list[dict[str, Any]] = []
        #: WC-002 分类计数：按 ``msgtype`` 统计入站条数（可观测「到底收到了什么」）。
        self.type_counts: dict[str, int] = {}
        #: 入站媒体统计：成功落盘数 / 失败数（``/v1/channels`` 快照会带出去）。
        self.media_ingested = 0
        self.media_failed = 0

    # --- 校验 ---
    def _allowed(self, message: InboundMessage) -> tuple[bool, str]:
        if self.config.allowed_users and message.user_id not in self.config.allowed_users:
            return False, "USER_NOT_ALLOWED"
        if message.chat_type == "group":
            if self.config.allowed_groups and message.chat_id not in self.config.allowed_groups:
                return False, "GROUP_NOT_ALLOWED"
            if self.config.require_mention and not message.mentions_bot:
                return False, "MENTION_REQUIRED"
        return True, ""

    # --- 媒体 ---
    async def _ingest_media(self, message: InboundMessage) -> None:
        """下载 + 解密 + 落盘；把附件说明并入消息文本（占位符 → 工作区路径）。

        - 下载发生在**白名单/去重校验之后**（未授权发送者的附件绝不落地）；
        - 失败逐条记录在 ``message.media_errors``，由调用方如实回执；
        - 成功时消息文本里是「类型 + 名称 + 工作区路径」，不再只有 ``[图片]``。
        """
        if self.media is None:
            message.media_errors = [
                {
                    "kind": ref.kind,
                    "name": ref.name,
                    "code": "WRITE_FAILED",
                    "detail": "Runtime 未配置工作区（media_root），无法保存附件",
                }
                for ref in message.media_refs
            ]
            self.media_failed += len(message.media_errors)
            return
        result = await self.media.ingest(
            message.media_refs,
            session_id=message.conversation_id,
            msg_id=message.msg_id,
        )
        message.attachments = result.attachments
        message.media_errors = result.errors
        self.media_ingested += len(result.attachments)
        self.media_failed += len(result.errors)
        base = _text_without_media_placeholders(message)
        lines = [line for line in [base.strip(), *result.context_lines()] if line]
        message.text = "\n".join(lines)

    def _invoke_runner(
        self,
        runner: RunnerCallback,
        session_key: str,
        text: str,
        attachments: list[Attachment] | list[dict[str, Any]],
    ):
        """调用 runner：支持附件的回调走「三段式」，旧的二元回调保持兼容。

        Runtime 的 ``_channel_runner`` 标记 ``accepts_media = True``（它要把附件
        结构一路带到 Provider：视觉模型走多模态、不支持视觉时如实回执）。测试注入
        的二元 runner 不受影响。
        """
        if attachments and getattr(runner, "accepts_media", False):
            return runner(session_key, text, attachments)  # type: ignore[call-arg]
        return runner(session_key, text)

    # --- 入口 ---
    async def handle(self, message: InboundMessage) -> HandleResult:
        trace_id = f"wecom-{uuid.uuid4().hex[:12]}"
        session_key = message.session_key(self.config.runtime_id)
        msg_type = message.msg_type or ("text" if message.text else "")
        message.msg_type = msg_type
        # WC-002：按消息类型分类计数 + 分类日志（旧实现只有「收到一条消息」，
        # 媒体/未知类型到底收到了什么完全不可观测）。
        self.type_counts[msg_type or "unknown"] = self.type_counts.get(msg_type or "unknown", 0) + 1
        self.log.append({
            "msg_id": message.msg_id, "chat_type": message.chat_type,
            "user_id": message.user_id, "trace_id": trace_id, "at": utc_now(),
            "msg_type": msg_type, "media_refs": len(message.media_refs),
        })
        logger.info(
            "channel inbound msg_id=%s type=%s chat_type=%s media_refs=%d",
            message.msg_id, msg_type or "unknown", message.chat_type, len(message.media_refs),
        )
        if self.dedupe.seen(message.msg_id):
            return HandleResult(status="duplicate", trace_id=trace_id,
                                session_key=session_key, reason="DUPLICATE_MSG_ID")
        self.dedupe.mark(message.msg_id)

        allowed, reason = self._allowed(message)
        if not allowed:
            # 白名单/群 @ 校验在**媒体下载之前**：未授权发送者的附件绝不落地。
            logger.info(
                "channel inbound rejected msg_id=%s type=%s reason=%s",
                message.msg_id, msg_type or "unknown", reason,
            )
            return HandleResult(status="ignored", trace_id=trace_id,
                                session_key=session_key, reason=reason)

        # 未知/暂不支持的 msgtype：如实回执 + 分类日志，禁止静默丢弃（WC-002）。
        if not message.supported_type:
            message.unsupported_type = msg_type
            reply = (
                f"暂不支持该消息类型（{msg_type or 'unknown'}）。"
                "目前支持：文本、图片、文件、语音。"
            )
            logger.warning(
                "channel inbound unsupported msg_id=%s type=%s", message.msg_id, msg_type,
            )
            return HandleResult(
                status="unsupported", trace_id=trace_id, session_key=session_key,
                segments=chunk_message(reply, max_chars=self.config.max_segment_chars),
                reply=reply, reason=f"UNSUPPORTED_MSG_TYPE:{msg_type or 'unknown'}",
            )

        # 媒体：下载 → AES 解密 → 落盘工作区 → 把「类型 + 名称 + 工作区路径」写进上下文。
        if message.media_refs:
            await self._ingest_media(message)
            if not message.attachments and message.media_errors:
                # 全部媒体都失败了：如实回执（不再继续拿占位符去问模型）。
                lines = IngestResult(errors=message.media_errors).context_lines()
                reply = "\n".join(
                    ["收到媒体消息，但未能接收附件：", *lines, "请重新发送或改用文本描述。"]
                )
                return HandleResult(
                    status="media_failed", trace_id=trace_id, session_key=session_key,
                    segments=chunk_message(reply, max_chars=self.config.max_segment_chars),
                    reply=reply, reason="MEDIA_INGEST_FAILED",
                )

        text = (message.text or "").strip()
        if not text:
            # 既没有文本也没有成功附件（例如纯图片但未配置媒体管线）：不静默丢。
            reply = "收到空消息，未执行任何操作。"
            return HandleResult(
                status="empty", trace_id=trace_id, session_key=session_key,
                segments=chunk_message(reply, max_chars=self.config.max_segment_chars),
                reply=reply, reason="EMPTY_MESSAGE",
            )
        if is_reset_command(text):
            if self.store is not None:
                self.store.reset_session(session_key)
            reply = "会话已重置（/new）。"
            return HandleResult(
                status="reset", trace_id=trace_id, session_key=session_key,
                segments=chunk_message(reply, max_chars=self.config.max_segment_chars),
                reply=reply,
            )

        # 即时确认（WC-004）：确认不代表任务已成功
        ack = self.config.ack_message
        if self.config.write_approval_required and is_write_task(text):
            approval = self.approvals.create(
                message=message, session_key=session_key, text=text
            )
            reply = f"该任务涉及写操作，需人工审批（approval_id={approval['id']}）。"

            segments = ([ack] if ack else []) + chunk_message(
                reply, max_chars=self.config.max_segment_chars
            )
            return HandleResult(
                status="approval_required", trace_id=trace_id, session_key=session_key,
                segments=segments, approval_id=approval["id"], reply=reply,
            )

        if self.runner is None:
            reply = "Runner 未接入，无法处理该消息。"
            return HandleResult(status="no_runner", trace_id=trace_id,
                                session_key=session_key, reply=reply)

        result = self._invoke_runner(self.runner, session_key, text, message.attachments)
        if asyncio.iscoroutine(result):
            result = await result
        run = normalize_runner_result(result)
        if not run.succeeded:
            # BUG-R3-001：Provider/Runner 内部故障不是「已回复」。旧实现取
            # ``str(result or "")`` 得到空串仍报 ``replied``，用户收不到任何说明；
            # 现在如实标记 failed，并把 Runtime 的 user_message 作为故障提示发给用户。
            notice = run.notice
            logger.warning("channel inbound runner failed code=%s", run.failure_code)
            segments = ([ack] if ack else []) + chunk_message(
                notice, max_chars=self.config.max_segment_chars
            )
            return HandleResult(status="failed", trace_id=trace_id,
                                session_key=session_key, segments=segments,
                                reply=notice, reason=run.failure_code)
        reply = run.reply
        segments = ([ack] if ack else []) + chunk_message(
            reply, max_chars=self.config.max_segment_chars
        )
        return HandleResult(status="replied", trace_id=trace_id, session_key=session_key,
                            segments=segments, reply=reply)

    async def approve(
        self,
        approval_id: str,
        *,
        approved: bool,
        decided_by: str,
        runner: RunnerCallback | None = None,
    ) -> dict[str, Any]:
        try:
            current = self.approvals.get(approval_id)
            if current is None:
                raise KeyError(approval_id)
        except KeyError:
            return {"status": "not_found", "approval_id": approval_id}
        if not approved:
            # DEF-015：拒绝只对 pending 生效；对已批准/已拒绝/已执行项再拒绝必须如实
            # 返回 already_decided，不能把未发生的状态变更报成 rejected。
            if approval_state(current) != "pending":
                return {"status": "already_decided", "approval_id": approval_id,
                        "item": approval_payload(current), "replayed": True}
            item = self.approvals.decide(approval_id, approved=False, decided_by=decided_by)
            # BUG-R4-002：拒绝必须与批准对称地投递回执。旧实现直接 return，用户被
            # 拒绝后收不到任何说明；这里给出「审批已拒绝 + 任务摘要」并按同一
            # ``max_segment_chars`` 规则分段（由 manager.approve 投递）。
            notice = rejection_notice(item)
            return {"status": "rejected", "approval_id": approval_id,
                    "item": approval_payload(item), "reply": notice,
                    "segments": chunk_message(
                        notice, max_chars=self.config.max_segment_chars)}
        item = self.approvals.decide(approval_id, approved=True, decided_by=decided_by)
        # MINOR-03：执行权必须原子领取；领取失败说明另一个并发/先前调用已执行或正在执行。
        if not self.approvals.claim(approval_id):
            if item.get("status") != "approved":
                status = "already_decided"
            elif item.get("executed"):
                status = "already_executed"
            else:
                status = "in_progress"
            return {"status": status, "approval_id": approval_id,
                    "item": approval_payload(item), "replayed": True}
        callback = runner or self.runner
        if callback is None:
            # MAJOR-01：runner 不可用不是「执行中」。必须立即释放领取权并标 failed，
            # 否则重试永远命中 claim=False → in_progress（409），审批永久卡死。
            released = self.approvals.release(approval_id, error="runner_unavailable")
            return {"status": "no_runner", "approval_id": approval_id,
                    "item": approval_payload(released)}
        try:
            result = self._invoke_runner(
                callback, item["session_key"], item["text"], item.get("attachments") or []
            )
            if asyncio.iscoroutine(result):
                result = await result
        except BaseException as exc:  # noqa: BLE001 - 含超时/取消（CancelledError）
            # MAJOR-01：执行失败同样释放领取权并如实标 failed（列表可见、可再次批准）。
            # 重新抛出以保留 Runtime NACK（Console 502 COMMAND_REJECTED）与调用栈。
            self.approvals.release(approval_id, error=f"runner_{type(exc).__name__}")
            raise
        run = normalize_runner_result(result)
        if not run.succeeded:
            # BUG-R3-001：Runtime 内部失败（Provider 500/超时/空回复…）旧实现只取
            # ``final_content`` → 空串 → 记 executed、投递 MESSAGE_TEXT_REQUIRED、
            # 再批准 already_executed，业务未完成却无重试入口。现在走 MAJOR-01 的
            # 失败路径：释放领取权 + 派生状态 failed（可再次批准），并把 Runtime 的
            # ``user_message`` 如实作为故障提示回给用户。
            notice = run.notice
            released = self.approvals.release(approval_id, error=run.failure_code)
            logger.warning(
                "approval runner failed approval=%s code=%s", approval_id, run.failure_code,
            )
            return {
                "status": "failed",
                "approval_id": approval_id,
                "item": approval_payload(released),
                "reply": notice,
                "segments": chunk_message(notice, max_chars=self.config.max_segment_chars),
                "error": run.failure_code,
            }
        reply = run.reply
        segments = chunk_message(reply, max_chars=self.config.max_segment_chars)
        outcome = {"status": "executed", "reply": reply, "segments": segments}
        self.approvals.mark_executed(approval_id, outcome)
        return {"status": "executed", "approval_id": approval_id,
                "item": approval_payload(item), "segments": segments, "reply": reply}


# ---------------------------------------------------------------------------
# 长连接（WC-001/002）：真实企微智能机器人协议（复审 MAJOR-01）
# ---------------------------------------------------------------------------
class LongConnectionTransport(Protocol):
    """真实协议传输接口（实现见 ``runtime.channels.transports.WeComBotTransport``）。

    语义：``connect`` 内完成 ws 连接 + ``aibot_subscribe`` 鉴权；``recv`` 返回已解析
    回调（消息体在 ``body``）；``heartbeat`` 发 ``cmd=ping`` 并由实现关联 ack；
    ``respond`` 必须带原回调 req_id；``send_message`` 是主动发送（``aibot_send_msg``）。
    """

    connected: bool
    kicked: bool

    async def connect(self) -> None: ...

    async def recv(self) -> Callback: ...

    async def heartbeat(self) -> None: ...

    async def respond(self, req_id: str, body: dict[str, Any]) -> dict[str, Any]: ...

    async def send_message(self, chatid: str, body: dict[str, Any]) -> dict[str, Any]: ...

    async def close(self) -> None: ...


class WeComLongConnection:
    """长连接循环：订阅鉴权、心跳、指数退避重连、重复消息去重、按原 req_id 回包。"""

    def __init__(
        self,
        channel: WeComChannel,
        transport_factory: Callable[[], LongConnectionTransport],
        *,
        max_backoff_seconds: float | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        heartbeat_seconds: float | None = None,
    ) -> None:
        self.channel = channel
        self.transport_factory = transport_factory
        self.max_backoff_seconds = min(
            RECONNECT_MAX_CAP_SECONDS,
            float(max_backoff_seconds or channel.config.reconnect_max_seconds),
        )
        self.heartbeat_seconds = (
            heartbeat_seconds
            if heartbeat_seconds is not None
            else max(1.0, float(channel.config.heartbeat_seconds or 15.0))
        )
        self._sleep = sleep or asyncio.sleep
        self.connected = False
        self.kicked = False
        self.reconnects = 0
        self.processed = 0
        self.heartbeats = 0
        self.last_error: str | None = None
        #: 回包被网关拒收/超时的次数（DEF-014：不再因此断开长连接）
        self.respond_failures = 0
        self.last_respond_error: str | None = None
        self.last_result: HandleResult | None = None
        #: 当前存活传输（出站发送复用同一条长连接；断开时置空）
        self.transport: LongConnectionTransport | None = None

    async def run_once(self, *, max_frames: int | None = None) -> int:
        transport = self.transport_factory()
        self.kicked = False
        try:
            await transport.connect()
        except AuthenticationError as exc:
            # 鉴权失败不是网络抖动：上层退避重连也没用，last_error 要能一眼看出原因。
            self.last_error = f"{exc.code}: {str(exc)[:160]}"
            return 0
        except Exception as exc:  # 连接失败交由上层退避
            self.last_error = f"{type(exc).__name__}: {str(exc)[:160]}"
            return 0
        self.connected = True
        self.transport = transport
        # MINOR-07：连接（含订阅鉴权）成功即清除上一轮遗留错误，避免 /status 长期
        # 显示已经恢复的陈旧 last_error。
        self.last_error = None
        frames = 0
        try:
            while max_frames is None or frames < max_frames:
                try:
                    callback = await asyncio.wait_for(
                        transport.recv(), timeout=self.heartbeat_seconds
                    )
                except asyncio.TimeoutError:
                    # 心跳：空闲到间隔就发 cmd=ping；连续丢 ack 由传输层判死。
                    try:
                        await transport.heartbeat()
                        self.heartbeats += 1
                    except HeartbeatTimeout as exc:
                        self.last_error = f"{exc.code}: {exc}"
                        break
                    continue
                except ConnectionError as exc:
                    self.last_error = str(exc)
                    if getattr(transport, "kicked", False):
                        self.kicked = True
                    break
                if callback is None:
                    continue
                if callback.is_event:
                    if callback.event_type == "disconnected_event":
                        # 同 bot 新连接上线：绝不重连，否则两个实例会互踢成风暴。
                        self.kicked = True
                        self.last_error = "disconnected_by_new_connection"
                        break
                    continue
                message = inbound_from_callback(callback)
                result = await self.channel.handle(message)
                self.last_result = result
                # DEF-014：回包被拒（40008 等 ack 层错误）只记错误 + 计数，**不断开**
                # 长连接；只有发送通道本身不可用（link_down）才结束本轮去重连。
                outcome = await self._respond(transport, callback.req_id, result.segments)
                if outcome == "link_down":
                    break
                self.processed += 1
                frames += 1
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 单次链路异常不吞掉，交由上层退避
            self.last_error = f"{type(exc).__name__}: {str(exc)[:160]}"
        finally:
            self.connected = False
            self.transport = None
            await transport.close()
        return frames

    async def _respond(
        self, transport: LongConnectionTransport, req_id: str, segments: list[str]
    ) -> str:
        """按真实协议逐段回包：每段都是 ``aibot_respond_msg`` + 原回调 req_id。

        返回回包结果分类（DEF-014）：

        - ``"ok"``：所有段都被网关接受；
        - ``"rejected"``：网关拒收/ack 超时（如 errcode=40008 类型非法）。**这是这一条
          回复的失败，不是链路失败** —— 记录错误 + 计数后继续收发，绝不因此断开长连接
          （旧实现把 CONFIG/回复失败当断链，实测「人类发一条消息 → 通道断开」）；
        - ``"link_down"``：发送通道本身已不可用（非 ack 层的异常，如连接被关），
          交由调用方结束本轮 run_once 并重连。
        """
        for segment in segments:
            if not segment:
                continue
            try:
                body = stream_body(segment)
            except ProtocolError as exc:
                # 本地构造就非法（如单帧超 20480 字节）：同样是「这一条回复」的失败，
                # 不是链路失败，绝不断开长连接。
                self._record_respond_failure(exc)
                return "rejected"
            try:
                await transport.respond(req_id, body)
            except RespondError as exc:
                # ack 层失败：网关明确拒收或超时 → 本条回复放弃，连接保持。
                self._record_respond_failure(exc)
                return "rejected"
            except Exception as exc:  # noqa: BLE001 - 发送通道故障等价于链路不可用
                self.last_error = f"{type(exc).__name__}: {str(exc)[:160]}"
                return "link_down"
        return "ok"

    def _record_respond_failure(self, exc: BaseException) -> None:
        code = getattr(exc, "code", "RESPOND_FAILED")
        self.respond_failures += 1
        self.last_respond_error = f"{code}: {str(exc)[:160]}"
        self.last_error = self.last_respond_error
        logger.warning(
            "wecom respond rejected failures=%d error=%s (长连接保持，不断开)",
            self.respond_failures, self.last_respond_error,
        )

    async def run_forever(self) -> None:
        backoff = 1.0
        while True:
            processed = await self.run_once()
            if self.kicked:
                # 被新连接踢下线：不再重连（否则两个实例互踢 → 无限重连风暴）。
                return
            if processed:
                backoff = 1.0
            self.reconnects += 1
            await self._sleep(min(self.max_backoff_seconds, backoff))
            backoff = min(self.max_backoff_seconds, backoff * 2)
