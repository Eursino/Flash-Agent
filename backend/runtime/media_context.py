"""入站附件 → 模型请求上下文的构造（t_fd917460：图片/文件不再静默丢弃）。

通道侧把附件落盘到工作区后，``ExecuteRequest.attachments`` 只带**工作区相对路径**；
本模块负责把它变成模型真正能消费的东西：

- **文件**（含语音/未知类型）：注入「类型 + 名称 + 工作区路径」说明行，模型可以
  据此调用工具读取 —— 附件永远可寻址，不会凭空消失；
- **图片 + vision=native**：主模型原生多模态，``content`` 构造
  ``[{"type":"text",...}, {"type":"image_url","image_url":{"url":"data:<mime>;base64,..."}}]``；
- **图片 + vision=delegated**（双 provider）：看图走视觉模型（预解析成文字描述），
  对话仍走主模型；视觉调用失败时如实降级成「已保存至工作区」的说明；
- **图片 + vision=disabled**：不猜测、不假装，生成**如实回执**
  「已收到图片，当前模型不支持视觉解析，已保存至工作区」，由通道发给用户。

安全：附件路径必须是工作区内的**相对路径**（``realpath`` 必须在工作区下），
防 ``../../etc/passwd`` 这类任意文件读取；图片大小/张数受 ``vision`` 配置上限约束。
"""

from __future__ import annotations

import base64
import hashlib
import logging
import math
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable

logger = logging.getLogger("flashagent.runtime.media_context")

#: 图片/文件类型白名单（与通道侧落盘策略同源；这里再挡一层防伪造 payload）。
ATTACHMENT_KINDS = frozenset({"image", "file", "voice", "video"})
IMAGE_MIMES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp"})
#: 视觉模型预解析的提示词（只描述内容，不代替主模型作答）。
VISION_PREPASS_PROMPT = (
    "请客观描述这些图片的内容，供另一个模型据此回答用户："
    "优先给出关键文字/数字、表格结构、界面元素与业务含义，不要编造未出现的信息。"
)
#: 单张图片注入多模态前的二次大小上限（防止 base64 撑爆请求体）。
MAX_INLINE_IMAGE_BYTES = 10 * 1024 * 1024
#: MAJOR-M3：**单请求**图片总字节独立硬上限（与 max_images/max_bytes 并列的第二道闸）。
#: 10 张 × 10 MiB 的旧口径会把请求顶到 130 MiB 级；这里给整体上限兜底。
MAX_TOTAL_IMAGE_BYTES = 8 * 1024 * 1024
#: 图片 token 估算：每 512 字节按 1 token 保守估算（含 base64 展开与视觉编码开销），
#: 下限 85 tokens（OpenAI low-detail 单图基线）。宁可少注入，不让请求超窗。
IMAGE_BYTES_PER_TOKEN = 512
MIN_IMAGE_TOKENS = 85
#: 视觉模型描述注入主模型上下文的字符上限。
MAX_CAPTION_CHARS = 8000


def estimate_image_tokens(size_bytes: int) -> int:
    """图片 → token 估算（确定性、保守；不解析图片尺寸，避免引入 PIL 依赖）。"""
    return max(MIN_IMAGE_TOKENS, int(math.ceil(max(0, int(size_bytes)) / IMAGE_BYTES_PER_TOKEN)))


def image_total_bytes_limit() -> int:
    """单请求图片总字节上限（``FA_VISION_MAX_TOTAL_BYTES`` 可覆盖）。"""
    raw = os.environ.get("FA_VISION_MAX_TOTAL_BYTES", "")
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            pass
    return MAX_TOTAL_IMAGE_BYTES


@dataclass(slots=True)
class ImagePlan:
    """图片注入计划：**在 fit_context 之前**就把张数/字节/token 定下来（MAJOR-M3）。"""

    usable: list[MediaAttachment] = field(default_factory=list)
    skipped: list[MediaAttachment] = field(default_factory=list)
    tokens: int = 0
    bytes_total: int = 0
    #: 被跳过的原因（写进如实回执，用户/审查都能看出为什么没解析）
    skip_reason: str = ""
    token_budget: int = 0

    @property
    def injected(self) -> int:
        return len(self.usable)

    def as_dict(self) -> dict[str, Any]:
        return {
            "injected_images": self.injected,
            "skipped_images": len(self.skipped),
            "tokens": self.tokens,
            "bytes_total": self.bytes_total,
            "token_budget": self.token_budget,
            "skip_reason": self.skip_reason,
            "skipped": [item.display for item in self.skipped],
        }


def plan_image_injection(
    images: list[MediaAttachment],
    *,
    max_images: int,
    max_bytes: int,
    total_bytes: int,
    token_budget: int | None = None,
) -> ImagePlan:
    """按「张数 → 单张字节 → 单请求总字节 → 上下文 token 预算」四道闸筛选图片。

    逐张累加，任一道闸越界即停止注入该张（计入 ``skipped``），**绝不**为了「看起来
    支持」把超限图片塞进请求。``token_budget=None`` 表示调用方没有预算信息（例如
    直接调用本模块的测试），此时跳过 token 闸但仍然执行其余三道。
    """
    plan = ImagePlan(
        token_budget=max(0, int(token_budget)) if token_budget is not None else 0,
        bytes_total=0,
    )
    per_image_cap = max(1, min(int(max_bytes or MAX_INLINE_IMAGE_BYTES), MAX_INLINE_IMAGE_BYTES))
    total_cap = max(1, int(total_bytes or image_total_bytes_limit()))
    limit_count = max(0, int(max_images))
    for item in images:
        if len(plan.usable) >= limit_count:
            plan.skipped.append(item)
            plan.skip_reason = plan.skip_reason or "张数上限"
            continue
        if item.size > per_image_cap:
            plan.skipped.append(item)
            plan.skip_reason = plan.skip_reason or "单张大小上限"
            continue
        if plan.bytes_total + item.size > total_cap:
            plan.skipped.append(item)
            plan.skip_reason = plan.skip_reason or "单请求图片总字节上限"
            continue
        cost = estimate_image_tokens(item.size)
        if token_budget is not None and plan.tokens + cost > max(0, int(token_budget)):
            plan.skipped.append(item)
            plan.skip_reason = plan.skip_reason or "上下文预算不足"
            continue
        plan.usable.append(item)
        plan.tokens += cost
        plan.bytes_total += item.size
    return plan


@dataclass(slots=True)
class MediaAttachment:
    """已校验的附件（``path`` 是工作区相对路径）。"""

    kind: str
    path: str
    name: str = ""
    mime: str = ""
    size: int = 0
    sha256: str = ""

    @property
    def display(self) -> str:
        return self.name or Path(self.path).name


@dataclass(slots=True)
class MediaOutcome:
    """一次请求的媒体处理结果（回执 + 注入形态 + 错误）。"""

    messages: list[dict[str, Any]]
    #: 需要**如实发给用户**的说明（视觉不支持 / 部分图片超限 / 附件无效）
    receipt: str = ""
    mode: str = "disabled"
    injected_images: int = 0
    context_lines: list[str] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    caption: str = ""
    vision_model: str = ""
    #: MAJOR-M3：图片注入计划的实际取值（token/字节/跳过原因），随结果返回便于审查。
    plan_stats: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "injected_images": self.injected_images,
            "context_lines": list(self.context_lines),
            "errors": list(self.errors),
            "receipt": self.receipt,
            "vision_model": self.vision_model,
            "plan": dict(self.plan_stats),
        }


def resolve_workspace_root(state_dir: str | Path | None = None) -> Path:
    """工作区根：``FA_RUNTIME_WORKSPACE`` 优先（compose 挂 ``/workspace``）。"""
    explicit = (os.environ.get("FA_RUNTIME_WORKSPACE", "") or "").strip()
    if explicit:
        return Path(explicit)
    base = Path(state_dir) if state_dir else Path("var/runtime")
    return base.parent / "workspace"


def parse_attachments(
    raw: Iterable[Any], *, workspace: Path
) -> tuple[list[MediaAttachment], list[dict[str, Any]]]:
    """校验 ``ExecuteRequest.attachments``：路径必须落在工作区内。

    非法条目（绝对路径、路径穿越、未知 kind、文件不存在）逐条记录为错误，
    既不静默丢弃也不阻断整次请求 —— 用户会收到如实回执。
    """
    root = workspace.resolve()
    items: list[MediaAttachment] = []
    errors: list[dict[str, Any]] = []
    for entry in raw or []:
        if not isinstance(entry, dict):
            errors.append({"code": "INVALID_ATTACHMENT", "detail": "附件条目必须是对象"})
            continue
        kind = str(entry.get("kind") or "")
        relative = str(entry.get("path") or "").strip()
        name = str(entry.get("name") or "")
        if kind not in ATTACHMENT_KINDS:
            errors.append({"code": "UNSUPPORTED_KIND", "kind": kind, "name": name})
            continue
        if not relative:
            errors.append({"code": "MISSING_PATH", "kind": kind, "name": name})
            continue
        candidate = Path(relative)
        if candidate.is_absolute():
            errors.append({"code": "ABSOLUTE_PATH_REJECTED", "kind": kind, "name": name})
            continue
        target = (root / candidate).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            errors.append({"code": "PATH_ESCAPE_REJECTED", "kind": kind, "name": name})
            continue
        if not target.is_file():
            errors.append({"code": "ATTACHMENT_MISSING", "kind": kind, "name": name})
            continue
        mime = str(entry.get("mime") or "")
        if kind == "image" and mime and mime not in IMAGE_MIMES:
            errors.append({"code": "IMAGE_TYPE_REJECTED", "kind": kind, "name": name,
                           "detail": mime})
            continue
        items.append(
            MediaAttachment(
                kind=kind,
                path=target.relative_to(root).as_posix(),
                name=name or target.name,
                mime=mime,
                size=target.stat().st_size,
                sha256=str(entry.get("sha256") or ""),
            )
        )
    return items, errors


def attachment_context_lines(
    attachments: list[MediaAttachment], errors: list[dict[str, Any]] | None = None
) -> list[str]:
    """附件说明行（文件必须可寻址：类型 + 名称 + 工作区路径）。"""
    labels = {"image": "图片", "file": "文件", "voice": "语音", "video": "视频"}
    lines: list[str] = []
    for item in attachments:
        lines.append(
            f"[{labels.get(item.kind, item.kind)}: {item.display} | 类型 "
            f"{item.mime or '未知'} | 大小 {item.size} 字节 | 工作区路径 {item.path}]"
        )
    for error in errors or []:
        lines.append(
            f"[附件未能使用 | {error.get('code')} | "
            f"{error.get('name') or error.get('detail') or ''}]"
        )
    return lines


def image_data_url(path: Path, mime: str, *, chunk_size: int = 64 * 1024) -> str:
    """图片 → ``data:<mime>;base64,...``（**分片**读取与编码，不再整块再拷一份）。"""
    encoded = bytearray()
    remainder = b""
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            data = remainder + chunk
            cut = len(data) - (len(data) % 3)  # base64 按 3 字节对齐
            if cut:
                encoded += base64.b64encode(data[:cut])
                remainder = data[cut:]
            else:
                remainder = data
    if remainder:
        encoded += base64.b64encode(remainder)
    return f"data:{mime or 'image/png'};base64,{bytes(encoded).decode('ascii')}"


def _vision_unsupported_receipt(images: list[MediaAttachment], *, reason: str = "") -> str:
    paths = "、".join(item.path for item in images)
    base = (
        "已收到图片，当前模型不支持视觉解析，已保存至工作区"
        + (f"（{paths}）" if paths else "")
        + "。如需解析图片内容，请在 Provider 配置中启用视觉能力。"
    )
    return f"{base}{('（原因：' + reason + '）') if reason else ''}"


VisionDescriber = Callable[[list[MediaAttachment], str], Awaitable[str]]


async def prepare_model_input(
    *,
    messages: list[dict[str, Any]],
    attachments: list[MediaAttachment],
    errors: list[dict[str, Any]],
    vision: dict[str, Any],
    workspace: Path,
    describe_images: VisionDescriber | None = None,
    plan: ImagePlan | None = None,
) -> MediaOutcome:
    """把附件注入 ``messages``（原生多模态 / 视觉预解析 / 如实回执）。

    ``plan`` 由调用方（Runtime ``_prepare``）在 **fit_context 之前**算好：图片的
    token 估算已经进 ``ContextBudget.media_tokens``，这里只按计划执行注入（MAJOR-M3）。
    """
    outcome = MediaOutcome(messages=[dict(message) for message in messages],
                           mode=str(vision.get("mode") or "disabled"))
    outcome.errors = list(errors)
    outcome.context_lines = attachment_context_lines(attachments, errors)
    images = [item for item in attachments if item.kind == "image"]
    # 文件/语音：始终以「工作区路径」说明行注入（模型可据此调用工具读取）。
    if attachments or errors:
        _append_text(outcome.messages, "\n".join(outcome.context_lines))
    if not images:
        return outcome

    enabled = bool(vision.get("enabled"))
    mode = str(vision.get("mode") or "disabled")
    if not enabled:
        outcome.receipt = _vision_unsupported_receipt(
            images, reason=str(vision.get("error") or "")
        )
        return outcome

    if plan is None:
        # 兼容直接调用本模块的路径（无预算信息）：仍然执行张数/单张/总字节三道闸。
        plan = plan_image_injection(
            images,
            max_images=int(vision.get("max_images") or 0) or len(images),
            max_bytes=int(vision.get("max_bytes") or MAX_INLINE_IMAGE_BYTES),
            total_bytes=image_total_bytes_limit(),
        )
    outcome.plan_stats = plan.as_dict()
    usable, skipped = plan.usable, plan.skipped
    if not usable:
        reason = (
            "图片超出上下文预算，已降级为只保存不解析"
            if plan.skip_reason == "上下文预算不足"
            else "图片超过视觉输入上限（张数或大小）"
        )
        outcome.receipt = _vision_unsupported_receipt(images, reason=reason)
        return outcome
    if skipped:
        outcome.receipt = (
            f"本次仅解析前 {len(usable)} 张图片（{('、'.join(item.display for item in skipped))}"
            f" 超过{plan.skip_reason or '视觉输入上限'}），全部图片已保存至工作区。"
        )

    if mode == "native":
        parts: list[dict[str, Any]] = []
        for item in usable:
            try:
                url = image_data_url(workspace / item.path, item.mime)
            except OSError:
                outcome.errors.append(
                    {"code": "ATTACHMENT_UNREADABLE", "name": item.display}
                )
                continue
            parts.append({"type": "image_url", "image_url": {"url": url}})
        if not parts:
            outcome.receipt = _vision_unsupported_receipt(images, reason="图片读取失败")
            return outcome
        _inject_multimodal(outcome.messages, parts)
        outcome.injected_images = len(parts)
        return outcome

    # delegated：看图走视觉 provider，描述注入主模型上下文（对话仍在主模型）。
    if describe_images is None:
        detail = str(vision.get("error") or "").strip()
        outcome.receipt = _vision_unsupported_receipt(
            images, reason=detail or "视觉服务不可用"
        )
        return outcome
    try:
        caption = await describe_images(usable, VISION_PREPASS_PROMPT)
    except Exception as exc:  # noqa: BLE001 - 视觉旁路失败必须降级而不是让对话失败
        logger.warning("vision prepass failed error=%s", type(exc).__name__)
        outcome.errors.append({"code": "VISION_DELEGATE_FAILED",
                               "detail": type(exc).__name__})
        outcome.receipt = _vision_unsupported_receipt(
            images, reason="视觉模型调用失败"
        )
        return outcome
    caption = (caption or "").strip()[:MAX_CAPTION_CHARS]
    outcome.caption = caption
    outcome.vision_model = str(vision.get("model") or "")
    outcome.injected_images = len(usable)
    if caption:
        _append_text(
            outcome.messages,
            f"[视觉模型（{outcome.vision_model or 'vision'}）对附件的解析]\n{caption}",
        )
    else:
        outcome.receipt = _vision_unsupported_receipt(images, reason="视觉模型返回空描述")
    return outcome


def _append_text(messages: list[dict[str, Any]], extra: str) -> None:
    """把说明追加到最后一条 user 消息（没有则新增一条）。

    通道侧已经把附件说明写进消息文本（用户可见/审批记录需要），这里幂等去重：
    同一段说明已经在上下文里就不再重复注入，避免模型看到两份附件清单。
    """
    if not extra.strip():
        return
    for message in reversed(messages):
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            if extra.strip() in content:
                return
            message["content"] = f"{content}\n\n{extra}" if content.strip() else extra
        elif isinstance(content, list):
            existing = "\n".join(
                str(part.get("text") or "") for part in content if isinstance(part, dict)
            )
            if extra.strip() in existing:
                return
            content.append({"type": "text", "text": extra})
        else:
            message["content"] = extra
        return
    messages.append({"role": "user", "content": extra})


def _inject_multimodal(messages: list[dict[str, Any]], parts: list[dict[str, Any]]) -> None:
    """把图片部件并入最后一条 user 消息的 content（OpenAI 多模态形态）。"""
    target = None
    for message in reversed(messages):
        if message.get("role") == "user":
            target = message
            break
    if target is None:
        messages.append({"role": "user", "content": list(parts)})
        return
    content = target.get("content")
    if isinstance(content, list):
        target["content"] = [*content, *parts]
        return
    text = str(content or "")
    blocks: list[dict[str, Any]] = []
    if text.strip():
        blocks.append({"type": "text", "text": text})
    blocks.extend(parts)
    target["content"] = blocks


def file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


__all__ = [
    "ATTACHMENT_KINDS",
    "IMAGE_MIMES",
    "MAX_CAPTION_CHARS",
    "MAX_INLINE_IMAGE_BYTES",
    "MAX_TOTAL_IMAGE_BYTES",
    "ImagePlan",
    "MediaAttachment",
    "MediaOutcome",
    "VISION_PREPASS_PROMPT",
    "attachment_context_lines",
    "estimate_image_tokens",
    "file_digest",
    "image_total_bytes_limit",
    "parse_attachments",
    "plan_image_injection",
    "prepare_model_input",
    "resolve_workspace_root",
]
