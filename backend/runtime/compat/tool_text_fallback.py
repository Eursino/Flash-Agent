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

**性能不变量（R2 / MAJOR-1）**：本模块的全部匹配都是**线性**的，绝不允许出现
``(.*?)+re.DOTALL`` 这类「每个起始位置向后扫到结尾」的回溯模式。旧实现在 N 个未闭合
开标签上是 O(N²)（22KB → 410ms、88KB → >5s），而本函数是**同步**调用，会把整个
Runtime 事件循环卡死并绕过 ``asyncio.timeout``。实现方式：

- 开/闭标签各自用**有界**正则一次扫出（属性窗口 ``_MAX_ATTR_CHARS``），再用单调指针
  ``_pair_matches()`` 复现「非贪婪、左到右、不重叠」的配对语义（O(N)）；
- 加上输入规模硬上限 ``MAX_PARSE_BYTES``：**闸位在示例屏蔽/配对解析之前**（P2-1 v1.3.4），
  超限即 ``content_too_large_for_parse`` fail-closed（不屏蔽、不解析、不执行、走
  「未解析工具意图」）；只保留一次线性结构检测，避免把超长纯文本答复误判成工具意图。

**识别收紧（R2 / MINOR-1）**：裸字样（正文里出现 ``DSML`` 这个词、``<local_exec.log>``、
``<tool_call> 标签`` 之类的说明）**不再**算工具调用意图，必须出现**完整调用结构**
（DSML 标记 + ``calls>``/``invoke name=``/``parameter name=``；``<tool_call>`` 后接 JSON
或闭标签；``<local_exec>`` 后接子标签或闭标签）。

**示例豁免（R2 / MINOR-2）**：被明确标注为文档示例的区域（行内反引号引用、
``示例/例子/e.g./example`` 等**明确**标记所在行、带标记的围栏代码块）不触发审批/执行，
解析结果置 ``examples_only``。没有标注的标记仍按**真实调用**处理（保守 fail-closed）。

**弱结构（R3 / MINOR-R1）**：R2 的收紧把``<dsml_tool_call>{json}``、``<tool-call>{json}``、
``DSML 调用：{json}`` 这类**非规范拼写**的真调用也判成了普通答复（静默 COMPLETED）。
现在多一档「弱结构」：非规范拼写标记 + 其后 512 字符内出现 ``"name"``/``name:``/JSON 花括号
→ ``noncanonical_tool_markup``，归入「未解析工具意图」（保留原文、零执行）。裸字样（MINOR-1）
没有负载特征，仍判普通答复 —— **不回退** MINOR-1。

**口语化举例不吞调用（R3 / MINOR-R2）**：``比如``/``例如`` 只作为围栏代码块的语境标记，
**不再**把该行及后 1~2 行整段抹掉（``"比如可以运行：\\n<local_exec>…"`` 是真调用 → 走审批）。
明确标注的示例（``示例``/``不是真的``/``example`` + 行内反引号/围栏）才豁免。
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

#: 标签属性允许的最大长度窗口（有界量词：无界量词在病态输入上会退化成 O(N²)）。
_MAX_ATTR_CHARS = 300
#: 「开标签之后必须存在的结构」的检测窗口（裸字样不算调用意图）。
_MAX_OPEN_WINDOW = 512
#: 示例判定的前文窗口（``示例：`` 之类标记出现在调用前多少字符内仍算示例）。
_EXAMPLE_CONTEXT_CHARS = 200

#: 单个文本里最多接受的调用数（防御异常 payload；正常模型一轮远小于此值）。
MAX_TEXT_TOOL_CALLS = 16
#: content 超过该字节数且**确实含调用结构**时不解析（fail-closed → 未解析工具意图）。
#: 正常响应远小于此值（16 次调用 + 说明文本）；``max_tokens=131072`` 时模型复读标记串
#: 才可能超限 —— 这种病态输入快速拒绝，绝不进入解析器（MAJOR-1 第二道闸）。
MAX_PARSE_BYTES = 256 * 1024

# --- DSML：开闭标签（全部有界，线性） --------------------------------------
_DSML_CALLS_OPEN_RE = re.compile(_DSML_TAG + r"calls\s*>", re.IGNORECASE)
_DSML_CALLS_CLOSE_RE = re.compile(
    r"<\s*/\s*" + _PIPE + r"\s*DSML\s*" + _PIPE + r"\s*calls\s*>", re.IGNORECASE
)
_DSML_INVOKE_OPEN_RE = re.compile(
    _DSML_TAG + r"invoke\s+name\s*=\s*[\"']([^\"']{0,200})[\"']\s*>", re.IGNORECASE
)
_DSML_INVOKE_OPEN_LOOSE_RE = re.compile(
    _DSML_TAG + r"invoke\b[^>]{0," + str(_MAX_ATTR_CHARS) + r"}>", re.IGNORECASE
)
_DSML_INVOKE_CLOSE_RE = re.compile(
    r"<\s*/\s*" + _PIPE + r"\s*DSML\s*" + _PIPE + r"\s*invoke\s*>", re.IGNORECASE
)
_DSML_PARAM_TAG_RE = re.compile(
    _DSML_TAG + r"parameter\b([^>]{0," + str(_MAX_ATTR_CHARS) + r"})>", re.IGNORECASE
)
_DSML_PARAM_CLOSE_RE = re.compile(
    r"<\s*/\s*" + _PIPE + r"\s*DSML\s*" + _PIPE + r"\s*parameter\s*>", re.IGNORECASE
)

# --- <tool_call> / <local_exec> --------------------------------------------
_TOOL_CALL_OPEN_RE = re.compile(r"<tool_call\s*>", re.IGNORECASE)
_TOOL_CALL_CLOSE_RE = re.compile(r"</tool_call\s*>", re.IGNORECASE)
_LOCAL_EXEC_OPEN_RE = re.compile(r"<local_exec\s*>", re.IGNORECASE)
_LOCAL_EXEC_CLOSE_RE = re.compile(r"</local_exec\s*>", re.IGNORECASE)

#: ``<local_exec>`` 的子标签（开/闭）—— 线性扫描，不用 ``(.*?)</\1>`` 反向引用。
_CHILD_OPEN_RE = re.compile(r"<([A-Za-z_][\w.-]*)\s*>")
_CHILD_CLOSE_RE = re.compile(r"</([A-Za-z_][\w.-]*)\s*>")
_ATTR_RE = re.compile(
    r"([A-Za-z_][\w-]*)\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s/>]+))"
)

# --- 检测（MINOR-1：必须是结构，不是裸字样） -------------------------------
_DSML_MARK_RE = re.compile(_DSML_TAG + r"(?:calls|invoke|parameter)\b", re.IGNORECASE)
_JSON_START_RE = re.compile(r"\s*[\[{]")
_CHILD_START_RE = re.compile(r"\s*<[A-Za-z_][\w.-]*\s*>")

# --- 弱结构（R3 / MINOR-R1：非规范 DSML 拼写 + 紧随的调用负载） -------------
#: 非规范拼写形态：``<dsml_tool_call>`` / ``<dsml_call>`` / ``<tool-call>`` /
#: ``<local_exec.call>`` ……。标签名含 ``dsml`` 或 ``tool[._-]?call`` 变体即算
#: **弱结构**，属性窗口与 :data:`_MAX_ATTR_CHARS` 同界（线性）。
_LOOSE_TAG_RE = re.compile(
    r"<\s*/?\s*(?:\w*dsml\w*|tool[._-]?call\w*|local_exec[._-]?call\w*)[^>]{0,"
    + str(_MAX_ATTR_CHARS)
    + r"}>",
    re.IGNORECASE,
)
#: 无标签的裸标记（``DSML 调用：{...}``）：词边界 ``dsml``。
_LOOSE_DSML_TOKEN_RE = re.compile(r"\bdsml\b", re.IGNORECASE)
#: 弱结构之后 :data:`_MAX_OPEN_WINDOW` 字符内必须出现的**调用负载**特征
#: （``"name"`` 键 / ``name:`` / JSON 花括号）。裸字样没有这些才算普通答复。
_LOOSE_STRUCTURE_RE = re.compile(r"\{|\"name\"|'name'|\bname\s*[:=]", re.IGNORECASE)

# --- 示例判定（MINOR-2 / R3-MINOR-R2） -------------------------------------
_FENCE_RE = re.compile(r"```")
#: **明确**标注的示例标记（文档示例/不是真的要执行）——可以豁免整行及引出的示例体。
_EXAMPLE_STRONG_MARKER_RE = re.compile(
    r"(示例|例子|举例|示例格式|不是真的|不要真的|别真的|"
    r"example|e\.g\.|for example|sample)",
    re.IGNORECASE,
)
#: 口语化举例词（``比如`` / ``例如``）：**不**单独豁免上下文 —— 「比如可以运行：
#: <local_exec>…」是真调用（R3 / MINOR-R2 残留：旧实现把该行与后 2 行整段抹掉 →
#: 静默 COMPLETED）。它们只出现在 :data:`_EXAMPLE_MARKER_RE`（围栏代码块语境）里。
#: 围栏代码块语境判定用（弱标记 + 围栏 = 展示块，仍按示例处理）。
_EXAMPLE_MARKER_RE = re.compile(
    r"(示例|例子|举例|例如|比如|不是真的|不要真的|别真的|示例格式|"
    r"example|e\.g\.|for example|sample)",
    re.IGNORECASE,
)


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
    #: 命中的标记**全部**位于「文档示例/代码引用」区域（MINOR-2）：不审批、不执行。
    examples_only: bool = False

    @property
    def ok(self) -> bool:
        return self.detected and self.error is None and bool(self.calls)


def contains_tool_text(content: str | None) -> bool:
    """``content`` 里是否出现**完整调用结构**（只做检测，不解析）。

    MINOR-1：裸字样（``DSML`` 这个词、``<local_exec.log>``、``<tool_call> 标签``
    这类正文说明）不算 —— 必须存在开标签**之后的**调用结构。
    R3 / MINOR-R1：非规范拼写 + 紧随的调用负载（弱结构）**算**（见
    :func:`_detect_loose_forms`）。
    """
    text = content or ""
    return bool(_detect_forms(text) or _detect_loose_forms(text))


def parse_text_tool_calls(content: str | None) -> TextToolParseResult:
    """解析 ``content`` 里的文本工具调用；**绝不抛异常**，失败即结构化 ``error``。"""
    raw = content or ""
    result = TextToolParseResult()
    if not raw:
        return result
    # P2-1（v1.3.4）：**规模闸前置**。超 ``MAX_PARSE_BYTES`` 的 content 一律 fail-closed，
    # 绝不进入示例屏蔽 / 配对解析 —— 旧实现的闸位在示例屏蔽之后，病态「示例围栏洪水」
    # （1.15MB）可在闸前阻塞 10s+（同步调用会卡死 Runtime worker）。
    # 这里只做一次**线性**结构检测，避免把「超长纯文本答复」误判成工具意图（否则长答复
    # 会被 fail-closed 拦下）；检测本身 O(N)，不建配对、不抹示例。
    if len(raw.encode("utf-8")) > MAX_PARSE_BYTES:
        oversized_forms = _detect_forms(raw) or _detect_loose_forms(raw)
        if oversized_forms:
            result.detected = True
            result.forms = oversized_forms
            result.error = "content_too_large_for_parse"
        return result
    forms = _detect_forms(raw)
    if not forms:
        # R3 / MINOR-R1：非规范 DSML / tool_call 拼写 + 调用负载 → 弱结构。
        # 归入「未解析工具意图」（保留原文、零执行），**不回退 MINOR-1**：裸字样仍不算。
        loose = _detect_loose_forms(raw)
        if not loose:
            return result
        result.detected = True
        result.forms = loose
        if not _detect_loose_forms(_mask_examples(raw)):
            # 弱结构整段落在明确标注的示例区域（MINOR-2）—— 不是调用意向。
            result.examples_only = True
            return result
        result.error = "noncanonical_tool_markup"
        result.residual_content = raw.strip() or None
        return result
    result.detected = True
    result.forms = forms

    # MINOR-2：先把「明确标注的文档示例」区域抹成等长空白（偏移不变），再看真实结构。
    masked = _mask_examples(raw)
    real_forms = _detect_forms(masked)
    if not real_forms:
        result.examples_only = True
        return result
    result.forms = real_forms

    # MAJOR-1 第二道闸已在函数入口前置（P2-1 v1.3.4）：超 MAX_PARSE_BYTES 的病态
    # content 在示例屏蔽之前就 fail-closed，不会走到这里。

    calls: list[ToolCall] = []
    errors: list[str] = []
    spans: list[tuple[int, int]] = []

    if "dsml" in real_forms:
        _parse_dsml(masked, calls, errors, spans)
    if "tool_call" in real_forms:
        _parse_tool_call_tags(masked, calls, errors, spans)
    if "local_exec" in real_forms:
        _parse_local_exec_tags(masked, calls, errors, spans)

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
# 检测 / 示例屏蔽（线性）
# ---------------------------------------------------------------------------
def _detect_forms(text: str) -> list[str]:
    """识别**完整调用结构**所在的形态（无结构即空列表）。"""
    if not text:
        return []
    forms: list[str] = []
    if _DSML_MARK_RE.search(text):
        forms.append("dsml")
    if _open_has_structure(_TOOL_CALL_OPEN_RE, text, _TOOL_CALL_CLOSE_RE, _JSON_START_RE):
        forms.append("tool_call")
    if _open_has_structure(_LOCAL_EXEC_OPEN_RE, text, _LOCAL_EXEC_CLOSE_RE, _CHILD_START_RE):
        forms.append("local_exec")
    return forms


def _detect_loose_forms(text: str) -> list[str]:
    """弱结构：**非规范拼写**的调用标记 + 紧随的调用负载（R3 / MINOR-R1）。

    基线（R1）把出现 ``dsml`` 字样的文本一律判未解析意图（过宽，MINOR-1 收紧）；
    R2 收紧后``<dsml_tool_call>{json}`` 这种**真调用**又退化成普通答复（静默成功）。
    这里放一档中间态：标记必须**同时**满足

    - 形态：``<\\w*dsml\\w* …>`` / ``tool[._-]?call`` / ``local_exec[._-]?call`` 变体标签，
      或裸 ``dsml`` 词（``DSML 调用：{…}``）；
    - 负载：标记之后 :data:`_MAX_OPEN_WINDOW` 字符内出现 ``"name"`` / ``name:`` /
      JSON 花括号 —— 裸字样、纯散文说明没有负载，仍按普通答复（MINOR-1 不回退）。

    命中即 ``["dsml_loose"]``，由调用方归入「未解析工具意图」（保留原文、零执行）。

    **线性**（MAJOR-1 性能不变量）：调用负载特征的位置只扫一遍，标记位置排序后单调
    推进双指针 —— 不做「每个标记各扫一个 512 字符窗口」（40k 标记 × 512 字符 ≈ 秒级）。
    """
    if not text:
        return []
    loads = [match.start() for match in _LOOSE_STRUCTURE_RE.finditer(text)]
    if not loads:
        return []  # 连调用负载特征都没有（纯散文/病态复读）——一次线性扫描即返回
    marker_ends = [match.end() for match in _LOOSE_TAG_RE.finditer(text)]
    marker_ends += [match.end() for match in _LOOSE_DSML_TOKEN_RE.finditer(text)]
    marker_ends.sort()
    cursor = 0
    for end in marker_ends:
        while cursor < len(loads) and loads[cursor] < end:
            cursor += 1
        if cursor >= len(loads):
            break
        if loads[cursor] - end <= _MAX_OPEN_WINDOW:
            return ["dsml_loose"]
    return []


def _open_has_structure(
    open_re: re.Pattern[str],
    text: str,
    close_re: re.Pattern[str],
    body_re: re.Pattern[str] | None = None,
) -> bool:
    """开标签之后（有限窗口内）是否真的跟着闭标签 / 结构体（JSON、子标签）。"""
    for match in open_re.finditer(text):
        window = text[match.end(): match.end() + _MAX_OPEN_WINDOW]
        if close_re.search(window):
            return True
        if body_re is not None and body_re.match(window):
            return True
    return False


def _blank(chars: list[str], start: int, end: int) -> None:
    """把 ``[start, end)`` 抹成空格（保留换行，长度与偏移不变）。"""
    limit = min(end, len(chars))
    for index in range(max(0, start), limit):
        if chars[index] != "\n":
            chars[index] = " "


def _mask_examples(raw: str) -> str:
    """抹掉**明确标注的**文档示例/代码引用区域（MINOR-2），返回等长文本。

    只抹三类「有明确标注」的片段，其余标记仍按真实调用处理（保守 fail-closed）：

    1. 行内反引号引用（``系统支持 `<tool_call>…`` 这类文档说明）；
    2. 含**明确**示例标记的行（``示例/例子/举例/不是真的/e.g./example`` …）——以及该行
       以 ``：`` 引出时紧跟的 1~2 行示例体。**口语化举例词**（``比如`` / ``例如``）不豁免
       其所在行/后续行：``"比如可以运行：\\n<local_exec>…"`` 是**真实调用**，必须走审批
       （R3 / MINOR-R2 残留：旧实现把它整段抹掉 → 静默 COMPLETED）；
    3. 由示例标记引出的围栏代码块（``示例：`` / ``例如`` + ```` ``` ````）：围栏是「展示块」
       的强结构标注，仍按示例处理。
    """
    if "`" not in raw and not _EXAMPLE_MARKER_RE.search(raw):
        return raw
    chars = list(raw)

    # 1) 行内反引号 + 2) 含**明确**示例标记的整行（"示例：" 行还会带上下面的示例体）
    lines: list[tuple[int, str]] = []
    offset = 0
    for line in raw.splitlines(keepends=True):
        lines.append((offset, line))
        offset += len(line)
    for index, (start, line) in enumerate(lines):
        stripped = line.lstrip()
        if stripped.startswith("```"):
            continue  # 围栏行由第 3 步整体处理
        if "`" in line:
            ticks = [position for position, char in enumerate(line) if char == "`"]
            for left, right in zip(ticks[0::2], ticks[1::2]):
                _blank(chars, start + left, start + right + 1)
        if _EXAMPLE_STRONG_MARKER_RE.search(line):
            _blank(chars, start, start + len(line))
            # "示例：" / "示例格式如下：" 这类引出行：紧跟着的 1~2 行才是示例本体
            if stripped.rstrip().endswith(("：", ":")):
                following = 0
                # P2-1（v1.3.4）：按下标取紧随的 1~2 行，**绝不切片**。旧实现
                # ``for next_start, next_line in lines[index + 1:]`` 每次复制剩余全部行，
                # N 个「示例：」行 → O(N²)（255KB≈735ms、1.15MB≈10.8s）。
                for next_index in range(index + 1, len(lines)):
                    next_start, next_line = lines[next_index]
                    if not next_line.strip():
                        break
                    _blank(chars, next_start, next_start + len(next_line))
                    following += 1
                    if following >= 2:
                        break

    # 3) 由示例标记引出的围栏代码块
    fences = [match.start() for match in _FENCE_RE.finditer(raw)]
    for index in range(0, len(fences) - 1, 2):
        fstart, fend = fences[index], fences[index + 1] + len("```")
        context = raw[max(0, fstart - _EXAMPLE_CONTEXT_CHARS): fstart]
        if _EXAMPLE_MARKER_RE.search(context):
            _blank(chars, fstart, fend)
    return "".join(chars)


# ---------------------------------------------------------------------------
# 线性配对（复现非贪婪 finditer 语义，无回溯）
# ---------------------------------------------------------------------------
def _pair_matches(
    opens: list[re.Match[str]], closes: list[re.Match[str]]
) -> list[tuple[re.Match[str], re.Match[str]]]:
    """按「非贪婪、左到右、不重叠」语义配对开/闭标签（单调指针，O(N)）。

    等价于旧实现 ``re.compile(open + r"(.*?)" + close, re.DOTALL).finditer`` 的配对结果，
    但把「每个起始位置都向后扫全文」的 O(N²) 行为换成指针单调推进。``opens`` / ``closes``
    必须已按出现位置排序（``finditer`` 天然如此）。
    """
    pairs: list[tuple[re.Match[str], re.Match[str]]] = []
    open_index = 0
    close_index = 0
    cursor = 0
    while open_index < len(opens):
        open_match = opens[open_index]
        if open_match.start() < cursor:
            open_index += 1
            continue
        while close_index < len(closes) and closes[close_index].start() < open_match.end():
            close_index += 1
        if close_index >= len(closes):
            break
        close_match = closes[close_index]
        pairs.append((open_match, close_match))
        cursor = close_match.end()
        open_index += 1
        close_index += 1
    return pairs


# ---------------------------------------------------------------------------
# DSML
# ---------------------------------------------------------------------------
def _parse_dsml(
    text: str,
    calls: list[ToolCall],
    errors: list[str],
    spans: list[tuple[int, int]],
) -> None:
    calls_open = list(_DSML_CALLS_OPEN_RE.finditer(text))
    calls_close = list(_DSML_CALLS_CLOSE_RE.finditer(text))
    blocks = _pair_matches(calls_open, calls_close)
    if len(calls_open) != len(calls_close) or len(calls_open) != len(blocks):
        errors.append("dsml_unclosed_calls")
    # 有闭合块但外面还漂着孤立 invoke：同样是畸形输出
    if not blocks and not calls_open:
        errors.append("dsml_missing_calls_block")
    for open_match, close_match in blocks:
        spans.append((open_match.start(), close_match.end()))
        inner = text[open_match.end(): close_match.start()]
        invoke_loose = list(_DSML_INVOKE_OPEN_LOOSE_RE.finditer(inner))
        invoke_closes = list(_DSML_INVOKE_CLOSE_RE.finditer(inner))
        invokes = _pair_matches(list(_DSML_INVOKE_OPEN_RE.finditer(inner)), invoke_closes)
        if len(invoke_loose) != len(invoke_closes) or len(invoke_loose) != len(invokes):
            errors.append("dsml_unclosed_invoke")
        if not invokes:
            errors.append("dsml_missing_invoke")
        for invoke_open, invoke_close in invokes:
            name = (invoke_open.group(1) or "").strip()
            body = inner[invoke_open.end(): invoke_close.start()]
            if not name:
                errors.append("dsml_invoke_without_name")
                continue
            arguments: dict[str, Any] = {}
            param_ok = True
            param_tags = list(_DSML_PARAM_TAG_RE.finditer(body))
            param_closes = list(_DSML_PARAM_CLOSE_RE.finditer(body))
            self_closing: list[re.Match[str]] = []
            paired_open: list[re.Match[str]] = []
            for tag in param_tags:
                if tag.group(0).rstrip().endswith("/>"):
                    self_closing.append(tag)
                else:
                    paired_open.append(tag)
            params = _pair_matches(paired_open, param_closes)
            if len(param_tags) != len(params) + len(self_closing):
                errors.append("dsml_unclosed_parameter")
                param_ok = False
            for param_open, param_close in params:
                parsed = _dsml_parameter(
                    param_open.group(1), body[param_open.end(): param_close.start()]
                )
                if parsed is None:
                    errors.append(f"dsml_parameter_invalid:{_attr(param_open.group(1), 'name')}")
                    param_ok = False
                    continue
                key, value = parsed
                arguments[key] = value
            for tag in self_closing:
                parsed = _dsml_parameter(tag.group(1), "")
                if parsed is None:
                    errors.append(f"dsml_parameter_invalid:{_attr(tag.group(1), 'name')}")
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
    text: str,
    calls: list[ToolCall],
    errors: list[str],
    spans: list[tuple[int, int]],
) -> None:
    opens = list(_TOOL_CALL_OPEN_RE.finditer(text))
    closes = list(_TOOL_CALL_CLOSE_RE.finditer(text))
    blocks = _pair_matches(opens, closes)
    if len(opens) != len(closes) or len(opens) != len(blocks):
        errors.append("tool_call_unclosed")
    for open_match, close_match in blocks:
        spans.append((open_match.start(), close_match.end()))
        try:
            payload = json.loads(text[open_match.end(): close_match.start()].strip())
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
    text: str,
    calls: list[ToolCall],
    errors: list[str],
    spans: list[tuple[int, int]],
) -> None:
    opens = list(_LOCAL_EXEC_OPEN_RE.finditer(text))
    closes = list(_LOCAL_EXEC_CLOSE_RE.finditer(text))
    blocks = _pair_matches(opens, closes)
    if len(opens) != len(closes) or len(opens) != len(blocks):
        errors.append("local_exec_unclosed")
    for open_match, close_match in blocks:
        spans.append((open_match.start(), close_match.end()))
        inner = text[open_match.end(): close_match.start()]
        arguments: dict[str, Any] = {}
        for key, value in _iter_child_tags(inner):
            arguments[key] = _coerce_scalar(html.unescape(value or "").strip())
        if not arguments:
            # 没有子标签就没有「明确的参数」——不猜命令，按无法安全解析处理。
            errors.append("local_exec_missing_arguments")
            continue
        calls.append(_make_call("local_exec", arguments, calls))


def _iter_child_tags(body: str) -> list[tuple[str, str]]:
    """``<name>value</name>`` 子标签（线性；替代 ``(.*?)</\\1>`` 反向引用）。

    复现旧 ``_CHILD_TAG_RE.findall`` 的「开标签 → 之后最近同名闭标签、不重叠」语义：
    按名维护闭标签指针 + 全局 cursor，指针只前进，故最坏 O(N)。
    """
    closers: dict[str, list[re.Match[str]]] = {}
    for match in _CHILD_CLOSE_RE.finditer(body):
        closers.setdefault(match.group(1), []).append(match)
    pointers: dict[str, int] = {}
    blocks: list[tuple[str, str]] = []
    cursor = 0
    for open_match in _CHILD_OPEN_RE.finditer(body):
        if open_match.start() < cursor:
            continue
        name = open_match.group(1)
        candidates = closers.get(name)
        if not candidates:
            continue
        index = pointers.get(name, 0)
        while index < len(candidates) and candidates[index].start() < open_match.end():
            index += 1
        if index >= len(candidates):
            continue
        close_match = candidates[index]
        pointers[name] = index + 1
        blocks.append(
            (name, body[open_match.end(): close_match.start()])
        )
        cursor = close_match.end()
    return blocks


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
