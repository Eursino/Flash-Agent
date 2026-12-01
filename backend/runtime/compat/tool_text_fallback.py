"""文本工具调用兜底解析（DSML / ``<tool_call>`` / ``<local_exec>``）。

**缺陷背景**（诊断 ``docs/diag_deepseek_toolcall_20261201.md`` §7）：当工具 Schema
没有随请求下发时，DeepSeek 等模型仍会「想调工具」，只能把调用写成 ``content`` 里的
纯文本（``<｜DSML｜calls>`` / ``<tool_call>{json}</tool_call>`` / ``<local_exec>…``）。
旧实现只认结构化的 ``tool_calls``，于是这段文本被当成**最终答复**并以 ``COMPLETED``
返回 —— 工具未执行、无审批卡片、无任何告警。

本模块只负责**解析**，不执行、不审批、不做模糊匹配：

- 解析成功 → 返回 :class:`TextToolParseResult.calls`，由 ``FlashRunner`` 把它们送进
  **与结构化调用完全相同**的风险级审批链路（``ToolApprovalPolicy``）；
- 参数 JSON 解析失败 / 标签未闭合 / 缺 name → ``calls`` 为空且 ``error`` 非空，调用方
  必须返回「未解析工具意图」状态，**不得执行、不得猜参数**；
- 工具名原样返回（不做大小写/别名匹配），是否已知由调用方按权威风险注册表判定，
  未知即 fail-closed。

支持的三种已知形态：

1. DSML（DeepSeek 原生）::

    <｜DSML｜calls>
    <｜DSML｜invoke name="local_exec">
    <｜DSML｜parameter name="command" string="true">echo hi</｜DSML｜parameter>
    </｜DSML｜invoke>
    </｜DSML｜calls>

   半角竖线 ``|<DSML|`` 与全角 ``｜`` 都接受；``parameter`` 的 ``string="true"``
   表示按字面字符串取值，否则按 JSON 解析（对象/数组/数字/布尔）。

2. ``<tool_call>{"name": "…", "arguments": {…}}</tool_call>``（也接受 OpenAI 风格的
   ``{"function": {"name": …, "arguments": …}}``）。

3. ``<local_exec><command>…</command></local_exec>``（子标签即参数名）。
"""

from __future__ import annotations

import hashlib
import html
import json
import re
from dataclasses import dataclass, field
from typing import Any

from runtime.types import ToolCall

__all__ = ["TextToolParseResult", "contains_tool_text", "parse_text_tool_calls"]

#: 半角/全角竖线都视为 DSML 标记（DeepSeek 输出为全角 U+FF5C）。
_PIPE = r"[|｜]"
_DSML_TAG = r"<\s*" + _PIPE + r"\s*DSML\s*" + _PIPE + r"\s*"
_DSML_CALLS_RE = re.compile(
    _DSML_TAG + r"calls\s*>(.*?)<\s*/\s*" + _PIPE + r"\s*DSML\s*" + _PIPE + r"\s*calls\s*>",
    re.DOTALL | re.IGNORECASE,
)
_DSML_CALLS_OPEN_RE = re.compile(_DSML_TAG + r"calls\s*>", re.IGNORECASE)
_DSML_CALLS_CLOSE_RE = re.compile(
    r"<\s*/\s*" + _PIPE + r"\s*DSML\s*" + _PIPE + r"\s*calls\s*>", re.IGNORECASE
)
_DSML_INVOKE_RE = re.compile(
    _DSML_TAG
    + r"invoke\s+name\s*=\s*[\"']([^\"']*)[\"']\s*>(.*?)<\s*/\s*"
    + _PIPE
    + r"\s*DSML\s*"
    + _PIPE
    + r"\s*invoke\s*>",
    re.DOTALL | re.IGNORECASE,
)
_DSML_INVOKE_OPEN_RE = re.compile(
    _DSML_TAG + r"invoke\b[^>]*>", re.IGNORECASE
)
_DSML_INVOKE_CLOSE_RE = re.compile(
    r"<\s*/\s*" + _PIPE + r"\s*DSML\s*" + _PIPE + r"\s*invoke\s*>", re.IGNORECASE
)
_DSML_PARAM_RE = re.compile(
    _DSML_TAG
    + r"parameter\s+([^>]*?)>(.*?)<\s*/\s*"
    + _PIPE
    + r"\s*DSML\s*"
    + _PIPE
    + r"\s*parameter\s*>",
    re.DOTALL | re.IGNORECASE,
)
_DSML_PARAM_SELF_CLOSING_RE = re.compile(
    _DSML_TAG + r"parameter\s+([^>]*?)/>", re.IGNORECASE
)
_DSML_PARAM_OPEN_RE = re.compile(_DSML_TAG + r"parameter\b[^>]*>", re.IGNORECASE)

_TOOL_CALL_RE = re.compile(
    r"<tool_call\s*>(.*?)</tool_call\s*>", re.DOTALL | re.IGNORECASE
)
_TOOL_CALL_OPEN_RE = re.compile(r"<tool_call\b[^>]*>", re.IGNORECASE)
_TOOL_CALL_CLOSE_RE = re.compile(r"</tool_call\s*>", re.IGNORECASE)

_LOCAL_EXEC_RE = re.compile(
    r"<local_exec\s*>(.*?)</local_exec\s*>", re.DOTALL | re.IGNORECASE
)
_LOCAL_EXEC_OPEN_RE = re.compile(r"<local_exec\b[^>]*>", re.IGNORECASE)
_LOCAL_EXEC_CLOSE_RE = re.compile(r"</local_exec\s*>", re.IGNORECASE)

_CHILD_TAG_RE = re.compile(
    r"<([A-Za-z_][\w.-]*)\s*>(.*?)</\1\s*>", re.DOTALL
)
_ATTR_RE = re.compile(
    r"([A-Za-z_][\w-]*)\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s/>]+))"
)

#: 单个文本里最多接受的调用数（防御异常 payload；正常模型一轮远小于此值）。
MAX_TEXT_TOOL_CALLS = 16


@dataclass(slots=True)
class TextToolParseResult:
    """一次文本工具调用解析的结论（不可执行时 ``error`` 必非空）。"""

    detected: bool = False
    calls: list[ToolCall] = field(default_factory=list)
    #: 去掉工具调用文本后的可见内容（全为空 → ``None``）。
    residual_content: str | None = None
    #: 解析失败原因（``calls`` 为空时调用方必须按「未解析工具意图」处理）。
    error: str | None = None
    #: 命中的形态（诊断用）：``dsml`` / ``tool_call`` / ``local_exec``。
    forms: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.detected and self.error is None and bool(self.calls)


def contains_tool_text(content: str | None) -> bool:
    """``content`` 里是否出现任一已知工具调用文本标记（只做检测，不解析）。"""
    text = content or ""
    if not text:
        return False
    lowered = text.lower()
    return (
        "dsml" in lowered
        or "<tool_call" in lowered
        or "<local_exec" in lowered
    )


def parse_text_tool_calls(content: str | None) -> TextToolParseResult:
    """解析 ``content`` 里的文本工具调用；**绝不抛异常**，失败即结构化 ``error``。"""
    raw = content or ""
    result = TextToolParseResult()
    if not contains_tool_text(raw):
        return result
    result.detected = True

    calls: list[ToolCall] = []
    errors: list[str] = []
    spans: list[tuple[int, int]] = []

    if "dsml" in raw.lower():
        result.forms.append("dsml")
        _parse_dsml(raw, calls, errors, spans)
    if _TOOL_CALL_OPEN_RE.search(raw):
        result.forms.append("tool_call")
        _parse_tool_call_tags(raw, calls, errors, spans)
    if _LOCAL_EXEC_OPEN_RE.search(raw):
        result.forms.append("local_exec")
        _parse_local_exec_tags(raw, calls, errors, spans)

    if len(calls) > MAX_TEXT_TOOL_CALLS:
        errors.append(f"too_many_calls:{len(calls)}")
        calls = calls[:MAX_TEXT_TOOL_CALLS]
    if not calls and not errors:
        errors.append("no_parseable_call")
    # 任一形态解析失败 → 整段按「未解析」处理（不留半截调用：既执行又猜参数是红线）。
    if errors:
        calls = []

    result.calls = calls
    result.error = "; ".join(dict.fromkeys(errors)) or None
    result.residual_content = _residual(raw, spans)
    return result


# ---------------------------------------------------------------------------
# DSML
# ---------------------------------------------------------------------------
def _parse_dsml(
    raw: str,
    calls: list[ToolCall],
    errors: list[str],
    spans: list[tuple[int, int]],
) -> None:
    open_count = len(_DSML_CALLS_OPEN_RE.findall(raw))
    close_count = len(_DSML_CALLS_CLOSE_RE.findall(raw))
    blocks = list(_DSML_CALLS_RE.finditer(raw))
    if open_count != close_count or open_count != len(blocks):
        errors.append("dsml_unclosed_calls")
    # 有闭合块但外面还漂着孤立 invoke：同样是畸形输出
    if not blocks and open_count == 0:
        errors.append("dsml_missing_calls_block")
    for block in blocks:
        spans.append(block.span())
        inner = block.group(1)
        invoke_opens = len(_DSML_INVOKE_OPEN_RE.findall(inner))
        invoke_closes = len(_DSML_INVOKE_CLOSE_RE.findall(inner))
        invokes = list(_DSML_INVOKE_RE.finditer(inner))
        if invoke_opens != invoke_closes or invoke_opens != len(invokes):
            errors.append("dsml_unclosed_invoke")
        if not invokes:
            errors.append("dsml_missing_invoke")
        for invoke in invokes:
            name = (invoke.group(1) or "").strip()
            body = invoke.group(2)
            if not name:
                errors.append("dsml_invoke_without_name")
                continue
            arguments: dict[str, Any] = {}
            param_ok = True
            param_opens = len(_DSML_PARAM_OPEN_RE.findall(body))
            params = list(_DSML_PARAM_RE.finditer(body))
            self_closing = list(_DSML_PARAM_SELF_CLOSING_RE.finditer(body))
            if param_opens != len(params) + len(self_closing):
                errors.append("dsml_unclosed_parameter")
                param_ok = False
            for param in params:
                parsed = _dsml_parameter(param.group(1), param.group(2))
                if parsed is None:
                    errors.append(f"dsml_parameter_invalid:{_attr(param.group(1), 'name')}")
                    param_ok = False
                    continue
                key, value = parsed
                arguments[key] = value
            for param in self_closing:
                parsed = _dsml_parameter(param.group(1), "")
                if parsed is None:
                    errors.append(f"dsml_parameter_invalid:{_attr(param.group(1), 'name')}")
                    param_ok = False
                    continue
                key, value = parsed
                arguments[key] = value
            if param_ok:
                calls.append(_make_call(name, arguments, calls))


def _dsml_parameter(attribute_text: str, body: str) -> tuple[str, Any] | None:
    name = (_attr(attribute_text, "name") or "").strip()
    if not name:
        return None
    raw_value = html.unescape(body or "")
    is_string = (_attr(attribute_text, "string") or "").strip().lower() in {
        "true", "1", "yes",
    }
    if is_string:
        return name, raw_value
    try:
        return name, json.loads(raw_value)
    except (ValueError, TypeError):
        return None


def _attr(attribute_text: str, wanted: str) -> str | None:
    for match in _ATTR_RE.finditer(attribute_text or ""):
        if match.group(1).lower() != wanted.lower():
            continue
        return next((group for group in match.groups()[1:] if group is not None), "")
    return None


# ---------------------------------------------------------------------------
# <tool_call>{json}</tool_call>
# ---------------------------------------------------------------------------
def _parse_tool_call_tags(
    raw: str,
    calls: list[ToolCall],
    errors: list[str],
    spans: list[tuple[int, int]],
) -> None:
    opens = len(_TOOL_CALL_OPEN_RE.findall(raw))
    closes = len(_TOOL_CALL_CLOSE_RE.findall(raw))
    blocks = list(_TOOL_CALL_RE.finditer(raw))
    if opens != closes or opens != len(blocks):
        errors.append("tool_call_unclosed")
    for block in blocks:
        spans.append(block.span())
        try:
            payload = json.loads(block.group(1).strip())
        except (ValueError, TypeError):
            errors.append("tool_call_json_invalid")
            continue
        if not isinstance(payload, dict):
            errors.append("tool_call_not_object")
            continue
        function = payload.get("function")
        if isinstance(function, dict):
            name = str(function.get("name") or "").strip()
            arguments: Any = function.get("arguments")
        else:
            name = str(
                payload.get("name") or payload.get("tool") or payload.get("tool_name") or ""
            ).strip()
            arguments = payload.get("arguments")
            if arguments is None:
                arguments = payload.get("parameters")
            if arguments is None:
                arguments = payload.get("args")
        if not name:
            errors.append("tool_call_without_name")
            continue
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments) if arguments.strip() else {}
            except (ValueError, TypeError):
                errors.append(f"tool_call_arguments_invalid:{name}")
                continue
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            errors.append(f"tool_call_arguments_not_object:{name}")
            continue
        calls.append(_make_call(name, dict(arguments), calls))


# ---------------------------------------------------------------------------
# <local_exec><command>…</command></local_exec>
# ---------------------------------------------------------------------------
def _parse_local_exec_tags(
    raw: str,
    calls: list[ToolCall],
    errors: list[str],
    spans: list[tuple[int, int]],
) -> None:
    opens = len(_LOCAL_EXEC_OPEN_RE.findall(raw))
    closes = len(_LOCAL_EXEC_CLOSE_RE.findall(raw))
    blocks = list(_LOCAL_EXEC_RE.finditer(raw))
    if opens != closes or opens != len(blocks):
        errors.append("local_exec_unclosed")
    for block in blocks:
        spans.append(block.span())
        inner = block.group(1)
        arguments: dict[str, Any] = {}
        for key, value in _CHILD_TAG_RE.findall(inner):
            text = html.unescape(value or "").strip()
            arguments[key] = _coerce_scalar(text)
        if not arguments:
            # 没有子标签就没有「明确的参数」——不猜命令，按无法安全解析处理。
            errors.append("local_exec_missing_arguments")
            continue
        calls.append(_make_call("local_exec", arguments, calls))


def _coerce_scalar(text: str) -> Any:
    """子标签文本 → 标量（``60`` → 60、``true`` → True，其余保持字符串）。"""
    try:
        value = json.loads(text)
    except (ValueError, TypeError):
        return text
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return text


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _make_call(name: str, arguments: dict[str, Any], existing: list[ToolCall]) -> ToolCall:
    """生成**确定性** call id（同一文本重复解析得到同一 id，审批重放可精确认领）。"""
    material = json.dumps(
        {"name": name, "arguments": arguments, "index": len(existing)},
        ensure_ascii=False, sort_keys=True, default=str,
    )
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]
    return ToolCall(id=f"call_text_{digest}", name=name, arguments=arguments)


def _residual(raw: str, spans: list[tuple[int, int]]) -> str | None:
    if not spans:
        return raw.strip() or None
    parts: list[str] = []
    cursor = 0
    for start, end in sorted(spans):
        parts.append(raw[cursor:start])
        cursor = max(cursor, end)
    parts.append(raw[cursor:])
    text = "".join(parts).strip()
    return text or None
