"""Provider/模型适配单一来源（PV-001~PV-006 / FR-009）。

Console 保存 Provider Preset 与 Runtime 组装请求都用本模块，避免「前端/后端/运行时
各自维护一份白名单」造成协议差异：

- ``VENDOR_SPECS``：各供应商（llama.cpp / vLLM / Strata / OpenAI 兼容）能力与状态；
- ``validate_extra_params``：额外请求参数只允许白名单键，且拒绝覆盖受管字段
  （PV-004：非法或危险透传字段被拒绝）；
- ``adapt_thinking``：``enable_thinking=false`` / ``reasoning_effort=none`` 按供应商
  适配；不支持时返回 ``supported=False`` 与原因（FR-009：UI 显示不支持而不是假装生效）。

状态取值：``verified``（已在 Mock 契约中验证）/ ``unverified``（协议允许但未验证）/
``unsupported``（明确不支持）。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from shared.protocols.env_source import env_value_source, read_env_value

logger = logging.getLogger(__name__)

STATUS_VERIFIED = "verified"
STATUS_UNVERIFIED = "unverified"
STATUS_UNSUPPORTED = "unsupported"

VENDOR_LLAMA_CPP = "llama_cpp"
VENDOR_VLLM = "vllm"
VENDOR_STRATA = "strata"
VENDOR_DEEPSEEK = "deepseek"
VENDOR_OPENAI = "openai_compatible"
VENDOR_GENERIC = "generic"

VENDORS: tuple[str, ...] = (
    VENDOR_LLAMA_CPP,
    VENDOR_VLLM,
    VENDOR_STRATA,
    VENDOR_DEEPSEEK,
    VENDOR_OPENAI,
    VENDOR_GENERIC,
)

#: 受管字段：不能通过 extra_params 覆盖（会绕过预算、鉴权或消息构造）
MANAGED_FIELDS = frozenset(
    {
        "model", "messages", "tools", "tool_choice", "stream", "stream_options",
        "max_tokens", "temperature", "api_key", "authorization", "headers", "url",
        "base_url", "token", "secret", "password",
    }
)

#: 每个供应商允许透传的额外参数（PV-004 白名单）
EXTRA_PARAM_WHITELIST: dict[str, frozenset[str]] = {
    VENDOR_LLAMA_CPP: frozenset(
        {
            "top_k", "top_p", "min_p", "repeat_penalty", "repeat_last_n", "seed",
            "cache_prompt", "chat_template_kwargs", "n_keep", "typical_p",
        }
    ),
    VENDOR_VLLM: frozenset(
        {
            "top_k", "top_p", "min_p", "repetition_penalty", "seed", "guided_json",
            "guided_regex", "guided_choice", "chat_template_kwargs", "ignore_eos",
            "best_of", "use_beam_search",
        }
    ),
    VENDOR_STRATA: frozenset(
        {
            "top_k", "top_p", "seed", "enable_thinking", "reasoning_effort",
            "chat_template_kwargs", "stop_sequences",
        }
    ),
    VENDOR_OPENAI: frozenset(
        {
            "top_p", "seed", "presence_penalty", "frequency_penalty",
            "response_format", "logit_bias", "reasoning_effort",
        }
    ),
    # DeepSeek 官方 /chat/completions 支持的透传键；**不含 chat_template_kwargs**
    # （那是 llama.cpp/vLLM 的模板参数，DeepSeek 端点不认）。思考开关走
    # ``reasoning_effort``（受管字段，见 ``adapt_thinking``），不在此白名单。
    VENDOR_DEEPSEEK: frozenset(
        {
            "top_p", "presence_penalty", "frequency_penalty", "stop",
            "response_format", "logprobs", "top_logprobs",
        }
    ),
    VENDOR_GENERIC: frozenset({"top_p", "seed", "chat_template_kwargs"}),
}

#: 哪些额外参数属于「嵌套对象」，其键也要递归校验（只允许简单标量/数组/字典）
_NESTED_WHITELIST: dict[str, frozenset[str]] = {
    "chat_template_kwargs": frozenset({"enable_thinking", "thinking", "add_generation_prompt"}),
    "response_format": frozenset({"type", "json_schema"}),
}
#: 结构化输出参数允许自由 JSON（内容不是「透传字段名」，而是 schema 本身）
_FREE_FORM_NESTED = frozenset({"guided_json", "guided_regex", "guided_choice"})

_THINKING_KEY_VENDORS = frozenset({VENDOR_STRATA})
_CHAT_TEMPLATE_VENDORS = frozenset({VENDOR_LLAMA_CPP, VENDOR_VLLM, VENDOR_GENERIC})
_REASONING_EFFORT_VENDORS = frozenset({VENDOR_STRATA, VENDOR_DEEPSEEK, VENDOR_OPENAI})


@dataclass(frozen=True, slots=True)
class VendorSpec:
    vendor: str
    label: str
    streaming: str = STATUS_VERIFIED
    tool_calls: str = STATUS_VERIFIED
    thinking_disable: str = STATUS_UNSUPPORTED
    reasoning_effort: str = STATUS_UNSUPPORTED
    extra_params: frozenset[str] = field(default_factory=frozenset)
    notes: str = ""


VENDOR_SPECS: dict[str, VendorSpec] = {
    VENDOR_LLAMA_CPP: VendorSpec(
        vendor=VENDOR_LLAMA_CPP,
        label="llama.cpp (OpenAI 兼容)",
        thinking_disable=STATUS_UNVERIFIED,
        extra_params=EXTRA_PARAM_WHITELIST[VENDOR_LLAMA_CPP],
        notes="通过 chat_template_kwargs 传递 enable_thinking=false",
    ),
    VENDOR_VLLM: VendorSpec(
        vendor=VENDOR_VLLM,
        label="vLLM (OpenAI 兼容)",
        thinking_disable=STATUS_UNVERIFIED,
        reasoning_effort=STATUS_UNSUPPORTED,
        extra_params=EXTRA_PARAM_WHITELIST[VENDOR_VLLM],
        notes="通过 chat_template_kwargs 关闭 thinking；guided_* 用于结构化输出",
    ),
    VENDOR_STRATA: VendorSpec(
        vendor=VENDOR_STRATA,
        label="Strata",
        thinking_disable=STATUS_VERIFIED,
        reasoning_effort=STATUS_VERIFIED,
        extra_params=EXTRA_PARAM_WHITELIST[VENDOR_STRATA],
        notes="原生支持 enable_thinking / reasoning_effort",
    ),
    # 一等供应商（诊断 §9.3）：DeepSeek 官方端点已实测「流式 + 工具调用」结构化返回；
    # 关闭思考走 ``reasoning_effort=none``（官方端点 200 实测），没有顶层
    # ``enable_thinking`` 开关 —— 配置语义不再按「通用端点」近似。
    VENDOR_DEEPSEEK: VendorSpec(
        vendor=VENDOR_DEEPSEEK,
        label="DeepSeek",
        streaming=STATUS_VERIFIED,
        tool_calls=STATUS_VERIFIED,
        thinking_disable=STATUS_VERIFIED,
        reasoning_effort=STATUS_VERIFIED,
        extra_params=EXTRA_PARAM_WHITELIST[VENDOR_DEEPSEEK],
        notes=(
            "DeepSeek 关闭思考走 reasoning_effort=none；无顶层 enable_thinking 开关，"
            "不支持 chat_template_kwargs"
        ),
    ),
    VENDOR_OPENAI: VendorSpec(
        vendor=VENDOR_OPENAI,
        label="OpenAI 兼容通用端点",
        thinking_disable=STATUS_UNSUPPORTED,
        reasoning_effort=STATUS_UNVERIFIED,
        extra_params=EXTRA_PARAM_WHITELIST[VENDOR_OPENAI],
        notes="通用端点不假设非标准字段",
    ),
    VENDOR_GENERIC: VendorSpec(
        vendor=VENDOR_GENERIC,
        label="通用 OpenAI 兼容",
        thinking_disable=STATUS_UNVERIFIED,
        extra_params=EXTRA_PARAM_WHITELIST[VENDOR_GENERIC],
    ),
}

_DETECT_HINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (VENDOR_LLAMA_CPP, ("llama.cpp", "llamacpp", "llama-cpp", "llama_cpp")),
    (VENDOR_VLLM, ("vllm", "v-llm")),
    (VENDOR_STRATA, ("strata",)),
    # 必须排在 generic/openai_compatible 兜底之前（诊断 §9.3）
    (VENDOR_DEEPSEEK, ("api.deepseek.com", "deepseek-")),
)


# ---------------------------------------------------------------------------
# PV-003：ProviderPreset 一等配置字段（Console 校验与 OpenAPI 契约的单一来源）
# ---------------------------------------------------------------------------
#: 规范字段名（需求 §6.4 / PV-003）。写入与对外返回只能是这些键。
OPTION_VENDOR = "vendor"
OPTION_CONTEXT_WINDOW_TOKENS = "context_window_tokens"
OPTION_TIMEOUT_MS = "timeout_ms"
OPTION_MAX_TOKENS = "max_tokens"
OPTION_TEMPERATURE = "temperature"
OPTION_STREAM = "stream"
OPTION_ENABLE_THINKING = "enable_thinking"
OPTION_REASONING_EFFORT = "reasoning_effort"
OPTION_EXTRA_PARAMS = "extra_params"

#: 规范字段集合（PV-003 标准配置项 + PV-004 白名单额外参数容器）
PROVIDER_OPTION_FIELDS: tuple[str, ...] = (
    OPTION_VENDOR,
    OPTION_CONTEXT_WINDOW_TOKENS,
    OPTION_TIMEOUT_MS,
    OPTION_MAX_TOKENS,
    OPTION_TEMPERATURE,
    OPTION_STREAM,
    OPTION_ENABLE_THINKING,
    OPTION_REASONING_EFFORT,
    OPTION_EXTRA_PARAMS,
)

#: 历史字段名 → 规范名。仅用于**入参**与历史数据读取兼容，不出现在对外契约里。
#: BUG-001 的根因就是这两项被当成 PV-004「额外透传参数」判成未知选项。
OPTION_ALIASES: dict[str, str] = {
    "context_window": OPTION_CONTEXT_WINDOW_TOKENS,
    "timeout_seconds": OPTION_TIMEOUT_MS,
}

#: CR-002：上下文窗口下限 2048（Console Provider 选项口径）
CONTEXT_WINDOW_TOKENS_MIN = 2048
CONTEXT_WINDOW_TOKENS_DEFAULT = 32768
#: 生效配置（``shared.protocols.config_schema``）里 ``provider.context_window`` 的下限。
#: 历史口径比 Console 选项松（1024 vs 2048），本卡不动下限以免放宽/收紧既有配置。
RUNTIME_CONTEXT_WINDOW_MIN = 1024
#: 超时 1s~10min（毫秒）
TIMEOUT_MS_RANGE: tuple[int, int] = (1000, 600000)
TIMEOUT_MS_DEFAULT = 120000

# --------------------------------------------------------------------------- t_f9c88ee8
#: token 上限（人类批准）：**输入/输出上限都由 env 覆盖**，默认输入 1M、输出 384K。
#:
#: 单一来源不变量：Console 的 Provider 选项 JSON Schema、服务端范围校验、发布前
#: validate 与 Runtime 启动期/热应用用的契约 Schema（``shared.protocols.config_schema``）
#: 都从这里读；**上限必须在每次读取时现取环境变量**，不能在 import 期固化成常量 ——
#: 否则「改 .env 立即生效」做不到（进程内改了 os.environ 也看不到）。
ENV_MAX_INPUT_TOKENS = "FA_CONFIG_MAX_INPUT_TOKENS"
ENV_MAX_OUTPUT_TOKENS = "FA_CONFIG_MAX_OUTPUT_TOKENS"
DEFAULT_MAX_INPUT_TOKENS = 1048576  # 1M（二进制 1024*1024）
DEFAULT_MAX_OUTPUT_TOKENS = 393216  # 384K（384*1024）
#: 输出 token 下限（旧 ``MAX_TOKENS_RANGE`` 的下限语义，1 = 至少生成 1 个 token）。
MIN_OUTPUT_TOKENS = 1
MAX_TOKENS_DEFAULT = 1024

#: 单位口径（二进制，与人类 384K=393216、1M=1048576 一致）；不分大小写。
TOKEN_UNIT_FACTORS: dict[str, int] = {"k": 1024, "m": 1048576}
#: ``provider.context_window`` / ``provider.max_tokens`` 接受「整数或带 K/M 单位的字符串」。
#: 纯数字字符串（``"262144"``）同样接受（前端表单常按字符串提交）；负号/其他单位一律拒绝。
TOKEN_UNIT_PATTERN: str = r"^[0-9]+(\.[0-9]+)?[kKmM]$"
#: token 数可表示范围（int64）。超过它的「数字」不是配置错误就是攻击载荷：直接拒，
#: 绝不让它进入 ``int()`` / ``repr()``（CPython 对超 4300 位整数串的转换会抛 ValueError，
#: 一条畸形输入就能把写接口打成 500 或让启动校验崩溃 —— 见 MAJOR-1）。
MAX_TOKEN_VALUE = 2**63 - 1
#: 纯数字字符串的位数上限（int64 最多 19 位，18 位以内绝不会溢出转换上限）。
_MAX_DECIMAL_DIGITS = 18


class TokenUnitError(ValueError):
    """``1G`` / ``abc`` / ``-1k`` 这类非法 token 数（映射为校验错误 / 400）。"""


#: 同一条 env 写错只告警一次（避免每次校验都刷日志）。
_WARNED_ENV: set[tuple[str, str]] = set()


def _warn_env_once(kind: str, name: str, raw: str, message: str, *args: Any) -> None:
    key = (kind, f"{name}={raw}")
    if key in _WARNED_ENV:
        return
    _WARNED_ENV.add(key)
    logger.warning(message, *args)


def _positive_env_int(name: str, default: int, *, minimum: int) -> int:
    """读 env 里的正整数上限；缺失 → 默认值，非法 → 告警后回落默认值，低于下限 → 钳制。

    ``minimum`` 是该字段的**固定下限**（输出 1 / 输入窗口 2048）：env 写得更小时，若原样
    采信会让「下限 > 上限」的区间倒置，把整条 Provider 选项链路锁死（MINOR-3）。这里按下
    限钳制并告警，区间永远合法。

    回落而不是抛错：这两个值是**上限**，回落默认值是收紧方向的 fail-safe，不会让
    线上出现「配置被放行到任意大」；同时一条 WARNING 让部署方看见 env 写错了。
    """
    raw = (read_env_value(name) or "").strip()
    if not raw:
        return default
    # 只认纯 ASCII 十进制（``"²"`` / 全角 / 千分位 / 正负号一律回落默认）：
    # ``int()`` 对这些输入要么静默接受非契约写法，要么在有超长数字串时抛 ValueError。
    if not (raw.isascii() and raw.isdigit()) or len(raw) > _MAX_DECIMAL_DIGITS:
        _warn_env_once(
            "syntax", name, raw,
            "%s=%r 不是 1~%s 范围内的十进制整数，回落到默认上限 %s",
            name, raw, MAX_TOKEN_VALUE, default,
        )
        return default
    value = int(raw, 10)
    if value <= 0:
        _warn_env_once(
            "syntax", name, raw, "%s=%r 不是正整数，回落到默认上限 %s", name, raw, default
        )
        return default
    if value < minimum:
        _warn_env_once(
            "below-min", name, raw,
            "%s=%s 低于该字段固定下限 %s，按 %s 处理（否则会出现「下限 > 上限」的倒置区间）",
            name, value, minimum, minimum,
        )
        return minimum
    return value


def max_input_tokens() -> int:
    """``provider.context_window`` 的上限（env ``FA_CONFIG_MAX_INPUT_TOKENS``，默认 1M）。

    读取顺序：进程环境变量 → ``.env``（``FA_CONFIG_ENV_FILE``，默认 ``./.env``）→ 默认值；
    **每次调用现取**，所以改 ``.env`` 后下一条请求就按新上限判（见 ``env_source``）。
    """
    return _positive_env_int(
        ENV_MAX_INPUT_TOKENS, DEFAULT_MAX_INPUT_TOKENS, minimum=CONTEXT_WINDOW_TOKENS_MIN
    )


def max_output_tokens() -> int:
    """``provider.max_tokens`` 的上限（env ``FA_CONFIG_MAX_OUTPUT_TOKENS``，默认 384K）。"""
    return _positive_env_int(
        ENV_MAX_OUTPUT_TOKENS, DEFAULT_MAX_OUTPUT_TOKENS, minimum=MIN_OUTPUT_TOKENS
    )


def token_limits_snapshot() -> dict[str, Any]:
    """当前生效的 token 上限 + 来源（Console 启动日志用，便于确认 ``.env`` 有没有接上）。"""
    snapshot: dict[str, Any] = {}
    for key, name, value, default in (
        (
            "input",
            ENV_MAX_INPUT_TOKENS,
            max_input_tokens(),
            DEFAULT_MAX_INPUT_TOKENS,
        ),
        (
            "output",
            ENV_MAX_OUTPUT_TOKENS,
            max_output_tokens(),
            DEFAULT_MAX_OUTPUT_TOKENS,
        ),
    ):
        snapshot[key] = {
            "env": name,
            "source": env_value_source(name) or "default",
            "raw": (read_env_value(name) or "").strip() or None,
            "value": value,
            "default": default,
        }
    return snapshot


def humanize_token_limit(value: int) -> str:
    """token 数的「人类口径 + 精确值」双写：``393216`` → ``384K（393216）``（v1.3 B4）。

    **只用于展示**（校验文案 / 契约描述）：范围判定永远比较 ``int``，这里绝不参与任何
    比较，也不改变落库值（存储/回传恒为精确整数）。

    - 能被 1M 整除 → ``<n>M（<int>）``；能被 1K 整除 → ``<n>K（<int>）``；
    - 其余（含 <1024 的值）直接给出十进制整数 —— 不编造单位（``1536`` 不是「1.5K」的
      契约写法，``"1.5K"`` 换算后虽合法，文案只复述用户能直接用的精确值）。
    """
    count = int(value)
    for factor, suffix in (
        (TOKEN_UNIT_FACTORS["m"], "M"),
        (TOKEN_UNIT_FACTORS["k"], "K"),
    ):
        if count >= factor and count % factor == 0:
            return f"{count // factor}{suffix}（{count}）"
    return str(count)


def max_tokens_range() -> tuple[int, int]:
    """输出 token 的闭区间 ``(1, max_output_tokens())``（每次调用现取 env）。"""
    return (MIN_OUTPUT_TOKENS, max_output_tokens())


def context_window_tokens_range() -> tuple[int, int]:
    """Console Provider 选项 ``context_window_tokens`` 的闭区间 ``(2048, max_input_tokens())``。"""
    return (CONTEXT_WINDOW_TOKENS_MIN, max_input_tokens())


def runtime_context_window_range() -> tuple[int, int]:
    """生效配置 ``provider.context_window`` 的闭区间 ``(1024, max_input_tokens())``。"""
    return (RUNTIME_CONTEXT_WINDOW_MIN, max_input_tokens())


def _truncate(text: str, limit: int = 64) -> str:
    return text if len(text) <= limit else f"{text[: limit - 3]}..."


def _safe_repr(value: Any) -> str:
    """错误文案里的取值展示：绝不让 ``repr()`` 自己抛异常（超长整数会抛 ValueError）。"""
    try:
        return _truncate(repr(value))
    except (ValueError, RuntimeError, MemoryError):  # pragma: no cover - 防御性
        return f"<{type(value).__name__} 超出可打印范围>"


def _reject_token_value(value: Any) -> TokenUnitError:
    return TokenUnitError(
        f"{_safe_repr(value)} 不是合法的 token 数：请写整数或带 K/M 单位的字符串"
        "（如 262144、262k、384K、1M；K=1024，M=1048576）"
    )


def _reject_too_large(value: Any) -> TokenUnitError:
    return TokenUnitError(
        f"{_safe_repr(value)} 超出 token 数可表示范围（最大 {MAX_TOKEN_VALUE}）："
        "请写整数或带 K/M 单位的字符串（如 262144、262k、384K、1M）"
    )


def token_value_error_message(value: Any) -> str:
    """「非法 token 数」的中文文案（不含 ``provider/<field>`` 前缀）。

    公开 ``_reject_token_value`` 的文本，供兜底分支（解析器自身出意外的极端情况）复用
    同一句话，避免用户看到两种说法。
    """
    return str(_reject_token_value(value))


def _bounded(value: int, original: Any) -> int:
    """只兜「量级超出 int64」：0 / 负数**原样放行**，交给调用方的 ``minimum`` 给可读文案。"""
    if abs(value) > MAX_TOKEN_VALUE:
        raise _reject_too_large(original)
    return value


def parse_token_limit(value: Any) -> int:
    """把「整数或带 K/M 单位的字符串」解析成 int（K=1024 / M=1048576，不分大小写）。

    - ``int``（非 bool）原样返回；整数值的 ``float`` 也接受（JSON 里 ``1048576.0``）；
    - ``"262k"`` → 268288、``"384K"`` → 393216、``"1M"`` → 1048576、``"1.5M"`` → 1572864；
    - 纯数字字符串（``"262144"``）→ 262144；只接受 **ASCII 数字**（全角 ``１００`` /
      ``²`` / 阿拉伯-印度数字一律拒绝，与契约 ``pattern`` 一致）；
    - 其余（``"1G"`` / ``"abc"`` / ``"-1k"`` / 空串 / 非数字）→ :class:`TokenUnitError`。

    **绝不抛 ``ValueError`` / ``OverflowError``**：任何畸形输入（Unicode 数字、>4300 位
    数字串、换算后超出 int64 的值）都收敛成 :class:`TokenUnitError`（一条中文校验错误 →
    4xx），否则调用方（三个写接口 + Runtime 启动校验）会变成 500 / 启动崩溃（MAJOR-1）。

    本函数**不做范围校验**（下限/上限由调用方的 schema/range 判定，错误文案保持同源）。
    """
    if isinstance(value, bool):
        raise _reject_token_value(value)
    if isinstance(value, int):
        return _bounded(value, value)
    if isinstance(value, float):
        if value.is_integer():
            return _bounded(int(value), value)
        raise _reject_token_value(value)
    if not isinstance(value, str):
        raise _reject_token_value(value)
    text = value.strip()
    if not text:
        raise _reject_token_value(value)
    if text.isascii() and text.isdigit():
        if len(text) > _MAX_DECIMAL_DIGITS:
            raise _reject_too_large(value)
        return int(text)
    if not re.fullmatch(TOKEN_UNIT_PATTERN, text):
        raise _reject_token_value(value)
    factor = TOKEN_UNIT_FACTORS[text[-1].lower()]
    try:
        scaled = Decimal(text[:-1]) * factor
    except (InvalidOperation, ValueError) as exc:  # pragma: no cover - 正则已保证是数字
        raise _reject_token_value(value) from exc
    if scaled != scaled.to_integral_value():
        raise TokenUnitError(
            f"{_safe_repr(value)} 换算后不是整数 tokens（{_truncate(str(scaled))}）："
            "请改用整数或更小的单位"
        )
    try:
        parsed = int(scaled)
    except (ValueError, OverflowError) as exc:  # pragma: no cover - 防御性
        raise _reject_token_value(value) from exc
    return _bounded(parsed, value)


def coerce_token_limit(value: Any, default: int) -> int:
    """读取路径的容错解析：解析不出来就用 ``default``（Runtime 侧读配置用）。"""
    if value is None:
        return default
    try:
        return parse_token_limit(value)
    except (TokenUnitError, ValueError, OverflowError):
        # TokenUnitError 是 ValueError 子类；这里显式列全，读取路径宁可回落默认也绝不抛。
        return default


_ALIAS_TO_MS = frozenset({OPTION_TIMEOUT_MS})


class ProviderSpecError(ValueError):
    """参数不合规（映射为 400）。"""


def canonicalize_provider_options(
    options: dict[str, Any] | None,
) -> tuple[dict[str, Any], list[str]]:
    """把 ProviderPreset options 归一为规范字段名。

    返回 ``(规范化后的 options, 实际用到的别名列表)``：

    - ``context_window`` → ``context_window_tokens``；
    - ``timeout_seconds`` → ``timeout_ms``（秒 → 毫秒）；
    - 同一语义同时给出别名与规范名且取值不一致时抛 :class:`ProviderSpecError`，
      避免静默采用其中一个（例如 30 秒 与 120000 毫秒并存）。
    """
    normalized: dict[str, Any] = {}
    # MINOR-07：记录每个规范键来自哪个原始键名，冲突文案才能定位到底哪两个键打架
    # （否则别名与规范名同时给出时，文案会把两个键写成同一个名字）。
    origin: dict[str, str] = {}
    aliases_used: list[str] = []
    for key, value in dict(options or {}).items():
        canonical = OPTION_ALIASES.get(key, key)
        if key != canonical:
            aliases_used.append(key)
            if canonical in _ALIAS_TO_MS and isinstance(value, (int, float)) and not isinstance(
                value, bool
            ):
                value = int(round(float(value) * 1000))
        if canonical in normalized and normalized[canonical] != value:
            raise ProviderSpecError(
                f"{key!r} 与 {origin[canonical]!r} 归一后同为 {canonical}，"
                f"取值冲突（{value!r} != {normalized[canonical]!r}）"
            )
        normalized[canonical] = value
        origin[canonical] = key
    return normalized, aliases_used



def normalize_vendor(value: str | None) -> str:
    candidate = (value or "").strip().lower().replace("-", "_")
    return candidate if candidate in VENDOR_SPECS else VENDOR_GENERIC


def detect_vendor(*, base_url: str = "", model: str = "", hint: str | None = None) -> str:
    """按显式 hint → base_url/model 关键字推断供应商。"""
    if hint:
        return normalize_vendor(hint)
    haystack = f"{base_url} {model}".lower()
    for vendor, needles in _DETECT_HINTS:
        if any(needle in haystack for needle in needles):
            return vendor
    return VENDOR_OPENAI if base_url else VENDOR_GENERIC


def capabilities_matrix(vendor: str) -> dict[str, Any]:
    spec = VENDOR_SPECS[normalize_vendor(vendor)]
    return {
        "vendor": spec.vendor,
        "label": spec.label,
        "streaming": spec.streaming,
        "tool_calls": spec.tool_calls,
        "thinking_disable": spec.thinking_disable,
        "reasoning_effort": spec.reasoning_effort,
        "extra_params": sorted(spec.extra_params),
        "notes": spec.notes,
    }


def _reject(reason: str, key: str) -> ProviderSpecError:
    return ProviderSpecError(f"额外参数 {key!r} 不被允许：{reason}")


def validate_extra_params(vendor: str, extra: dict[str, Any] | None) -> dict[str, Any]:
    """校验并返回归一化后的额外参数（PV-004）。"""
    if extra is None:
        return {}
    if not isinstance(extra, dict):
        raise ProviderSpecError("extra_params 必须是对象")
    resolved = normalize_vendor(vendor)
    allowed = EXTRA_PARAM_WHITELIST[resolved]
    cleaned: dict[str, Any] = {}
    for key, value in extra.items():
        if not isinstance(key, str) or not key:
            raise ProviderSpecError("额外参数键必须是非空字符串")
        if key in MANAGED_FIELDS:
            raise _reject("受管字段不能透传", key)
        if key not in allowed:
            raise _reject(f"不在 {resolved} 白名单内", key)
        if isinstance(value, dict):
            if key in _FREE_FORM_NESTED:
                cleaned[key] = value
                continue
            allowed_nested = _NESTED_WHITELIST.get(key)
            if allowed_nested is None:
                raise _reject("该参数不接受对象值", key)
            unknown = set(value) - set(allowed_nested)
            if unknown:
                raise _reject(f"嵌套键 {sorted(unknown)} 不允许", key)
        elif isinstance(value, (str, int, float, bool, list)) or value is None:
            pass
        else:
            raise _reject("值类型不支持", key)
        cleaned[key] = value
    return cleaned


def adapt_thinking(
    vendor: str, *, enable_thinking: bool | None, reasoning_effort: str | None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """返回 ``(payload_patch, report)``。

    report 明确告诉调用方哪些适配生效、哪些明确不支持（FR-009）。
    """
    resolved = normalize_vendor(vendor)
    spec = VENDOR_SPECS[resolved]
    patch: dict[str, Any] = {}
    report: dict[str, Any] = {
        "vendor": resolved,
        "applied": [],
        "unsupported": [],
        #: R2 / MINOR-4：同一字段上互斥的两项配置（"关闭思考" vs reasoning_effort）。
        #: 旧实现「后写者赢」且回执仍宣称已关闭 —— 现在显式记录，绝不假生效。
        "conflicts": [],
    }
    #: 本次是否由 ``enable_thinking=false`` 占用 ``reasoning_effort`` 这个字段。
    thinking_disabled_via_effort = False

    if enable_thinking is False:
        if resolved in _THINKING_KEY_VENDORS:
            patch["enable_thinking"] = False
            report["applied"].append("enable_thinking=false")
        elif resolved in _CHAT_TEMPLATE_VENDORS:
            patch["chat_template_kwargs"] = {"enable_thinking": False}
            report["applied"].append("chat_template_kwargs.enable_thinking=false")
        elif resolved == VENDOR_DEEPSEEK:
            # 官方端点没有顶层 enable_thinking 开关；关闭思考的受支持写法是
            # ``reasoning_effort=none``（真实端点实测 200）。不发送假的 enable_thinking。
            patch["reasoning_effort"] = "none"
            thinking_disabled_via_effort = True
            report["applied"].append("reasoning_effort=none(DeepSeek 关闭思考)")
        else:
            report["unsupported"].append(
                {
                    "parameter": "enable_thinking",
                    "reason": f"{spec.label} 不支持关闭 thinking，配置不会假装生效",
                }
            )

    if reasoning_effort is not None:
        effort = str(reasoning_effort).strip().lower()
        if effort not in {"none", "low", "medium", "high"}:
            raise ProviderSpecError("reasoning_effort 必须是 none/low/medium/high")
        if resolved in _REASONING_EFFORT_VENDORS:
            if thinking_disabled_via_effort and effort != "none":
                # MINOR-4：DeepSeek 把「关思考」与 reasoning_effort 压在同一字段上。
                # ``reasoning_effort=high`` 会覆盖 ``none``（= 思考又被打开）却仍在回执里
                # 宣称「已关闭」—— 显式冲突，按 ``enable_thinking=false`` 生效（用户显式
                # 关了思考就别偷偷开回来），并把被忽略的取值如实报出。
                report["conflicts"].append(
                    {
                        "parameter": "reasoning_effort",
                        "requested": effort,
                        "winner": "enable_thinking=false",
                        "reason": (
                            f"{spec.label} 的「关闭思考」与 reasoning_effort 共用同一字段："
                            f"已按 enable_thinking=false 关闭思考，reasoning_effort="
                            f"{effort} 被忽略（不会假生效）"
                        ),
                    }
                )
            else:
                patch["reasoning_effort"] = effort
                # 关闭思考分支可能已用同值 reasoning_effort=none 生效：不重复记账。
                if not any(
                    str(item).startswith(f"reasoning_effort={effort}")
                    for item in report["applied"]
                ):
                    report["applied"].append(f"reasoning_effort={effort}")
        else:
            report["unsupported"].append(
                {
                    "parameter": "reasoning_effort",
                    "reason": f"{spec.label} 不支持 reasoning_effort",
                }
            )

    report["supported"] = not report["unsupported"]
    return patch, report


def build_request_patch(
    vendor: str,
    *,
    enable_thinking: bool | None = None,
    reasoning_effort: str | None = None,
    extra_params: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """把受管选项 + 白名单额外参数合并成一次请求的 patch 与适配报告。"""
    patch, thinking_report = adapt_thinking(
        vendor, enable_thinking=enable_thinking, reasoning_effort=reasoning_effort
    )
    cleaned = validate_extra_params(vendor, extra_params)
    # 显式防覆盖：额外参数不能改掉 thinking 适配结果
    for key in ("enable_thinking", "reasoning_effort"):
        cleaned.pop(key, None)
    patch.update(cleaned)
    report = {**thinking_report, "extra_params": sorted(cleaned)}
    return patch, report


# ---------------------------------------------------------------------------
# 视觉（多模态）能力声明（t_fd917460：企微入站图片）
# ---------------------------------------------------------------------------
#: 生效配置 ``body.provider.vision``（可选段）。三种形态：
#:
#: - ``enabled=false``（或缺省）→ 主模型不接受图片：附件落盘 + **如实回执**
#:   「该模型不支持图片输入」，绝不静默丢弃；
#: - ``enabled=true`` 且未绑定视觉 provider → **主模型原生多模态**：
#:   ``content`` 构造 ``{"type":"image_url","image_url":{"url":"data:<mime>;base64,..."}}``；
#: - ``enabled=true`` 且绑定视觉 provider（``provider`` 指向 ``body.providers`` 里的名字，
#:   或直接内联 ``base_url``/``model``）→ **双 provider**：看图走视觉模型（runner 里
#:   预解析成文字），对话仍走主模型。
OPTION_VISION = "vision"

#: ``body.providers``：具名 Provider 列表（双 provider 组合的绑定目标）。
OPTION_PROVIDERS = "providers"
MAX_PROVIDERS = 8

#: 单个 provider 条目允许的键（不含明文密钥：``api_key_ref`` 只是引用名）。
PROVIDER_ENTRY_FIELDS: tuple[str, ...] = (
    "name", "label", "base_url", "model", "vendor", "api_key_ref",
)

#: ``vision`` 段允许的键（未知键 400，避免「配了但没生效」）。
VISION_OPTION_FIELDS: tuple[str, ...] = (
    "enabled", "max_images", "max_bytes", "provider", "base_url", "model", "api_key_ref",
)

VISION_MAX_IMAGES_RANGE: tuple[int, int] = (1, 10)
VISION_MAX_BYTES_RANGE: tuple[int, int] = (1024, 20 * 1024 * 1024)
VISION_MAX_IMAGES_DEFAULT = 4
VISION_MAX_BYTES_DEFAULT = 10 * 1024 * 1024

VISION_MODE_DISABLED = "disabled"
VISION_MODE_NATIVE = "native"
VISION_MODE_DELEGATED = "delegated"
VISION_MODES: tuple[str, ...] = (VISION_MODE_DISABLED, VISION_MODE_NATIVE, VISION_MODE_DELEGATED)


@dataclass(frozen=True, slots=True)
class VisionSpec:
    """视觉能力声明（``body.provider.vision`` 的归一结果）。"""

    enabled: bool = False
    max_images: int = VISION_MAX_IMAGES_DEFAULT
    max_bytes: int = VISION_MAX_BYTES_DEFAULT
    #: 绑定到 ``body.providers`` 里的视觉 provider 名称；空 = 主模型原生多模态
    provider: str = ""
    #: 内联视觉端点（与 ``provider`` 二选一；都空时走主模型）
    base_url: str = ""
    model: str = ""
    api_key_ref: str = ""

    @property
    def mode(self) -> str:
        if not self.enabled:
            return VISION_MODE_DISABLED
        return VISION_MODE_DELEGATED if self.provider or self.base_url else VISION_MODE_NATIVE

    def as_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "mode": self.mode,
            "max_images": self.max_images,
            "max_bytes": self.max_bytes,
            "provider": self.provider,
            "base_url": self.base_url,
            "model": self.model,
            "api_key_ref": self.api_key_ref,
        }


def _coerce_bool(value: Any, *, field: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in {"true", "false", "1", "0"}:
        return value.strip().lower() in {"true", "1"}
    raise ProviderSpecError(f"vision.{field} 必须是布尔值")


def _coerce_int(value: Any, *, field: str, bounds: tuple[int, int]) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ProviderSpecError(f"vision.{field} 必须是整数")
    low, high = bounds
    if not low <= value <= high:
        raise ProviderSpecError(f"vision.{field} 必须在 {low}~{high} 之间（当前 {value}）")
    return value


def parse_vision(value: dict[str, Any] | None) -> VisionSpec:
    """校验 ``body.provider.vision`` → :class:`VisionSpec`（未知键/非法值即报错）。

    配置错误必须在**发布期/加载期**暴露（400），不能等到用户发图才发现「配了没生效」。
    """
    if value is None:
        return VisionSpec()
    if not isinstance(value, dict):
        raise ProviderSpecError("provider.vision 必须是对象")
    unknown = set(value) - set(VISION_OPTION_FIELDS)
    if unknown:
        raise ProviderSpecError(f"provider.vision 含未知键: {sorted(unknown)}")
    spec = VisionSpec(
        enabled=_coerce_bool(value.get("enabled", False), field="enabled"),
        max_images=_coerce_int(
            value.get("max_images", VISION_MAX_IMAGES_DEFAULT),
            field="max_images", bounds=VISION_MAX_IMAGES_RANGE,
        ) if value.get("max_images") is not None else VISION_MAX_IMAGES_DEFAULT,
        max_bytes=_coerce_int(
            value.get("max_bytes", VISION_MAX_BYTES_DEFAULT),
            field="max_bytes", bounds=VISION_MAX_BYTES_RANGE,
        ) if value.get("max_bytes") is not None else VISION_MAX_BYTES_DEFAULT,
        provider=str(value.get("provider") or ""),
        base_url=str(value.get("base_url") or ""),
        model=str(value.get("model") or ""),
        api_key_ref=str(value.get("api_key_ref") or ""),
    )
    if spec.provider and spec.base_url:
        raise ProviderSpecError("vision.provider 与 vision.base_url 只能二选一（绑定或内联）")
    if spec.base_url and not spec.model:
        raise ProviderSpecError("vision 内联端点必须同时给 model")
    return spec


def resolve_vision_route(
    provider: dict[str, Any] | None,
    providers: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """``body.provider`` + ``body.providers`` → 视觉路由（runner 直接消费）。

    返回 ``{enabled, mode, max_images, max_bytes, name, base_url, model, api_key_ref}``：

    - ``mode=disabled``：禁用（或配置非法时 fail-closed 成禁用，绝不假装能看图）；
    - ``mode=native``：主模型原生多模态（``base_url``/``model`` 即主模型）；
    - ``mode=delegated``：看图走绑定/内联的视觉 provider。
    """
    conf = provider if isinstance(provider, dict) else {}
    try:
        spec = parse_vision(conf.get(OPTION_VISION) if "vision" in conf else None)
    except ProviderSpecError as exc:
        return {
            "enabled": False, "mode": VISION_MODE_DISABLED,
            "max_images": VISION_MAX_IMAGES_DEFAULT,
            "max_bytes": VISION_MAX_BYTES_DEFAULT,
            "name": "", "base_url": "", "model": "", "api_key_ref": "",
            "error": str(exc),
        }
    main_base = str(conf.get("base_url") or "")
    main_model = str(conf.get("model") or "")
    route: dict[str, Any] = {
        "enabled": spec.enabled,
        "mode": spec.mode,
        "max_images": spec.max_images,
        "max_bytes": spec.max_bytes,
        "name": "",
        "base_url": main_base,
        "model": main_model,
        "api_key_ref": str(conf.get("api_key_ref") or ""),
    }
    if spec.mode != VISION_MODE_DELEGATED:
        return route
    if spec.base_url:
        route.update(name=f"inline:{spec.model}", base_url=spec.base_url, model=spec.model,
                     api_key_ref=spec.api_key_ref
                     or str(conf.get("api_key_ref") or ""))
        return route
    for entry in providers or []:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("name") or "") != spec.provider:
            continue
        route.update(
            name=spec.provider,
            base_url=str(entry.get("base_url") or ""),
            model=str(entry.get("model") or ""),
            api_key_ref=str(entry.get("api_key_ref") or ""),
        )
        return route
    # 绑定了不存在的 provider：fail-closed（记错误，不静默退回主模型假装支持）。
    route.update(
        enabled=False, mode=VISION_MODE_DISABLED,
        error=f"vision.provider {spec.provider!r} 未在 body.providers 中声明",
    )
    return route


def vision_contract() -> dict[str, Any]:
    """视觉能力契约（Console/UI 提示联动用；不含任何密钥明文）。"""
    return {
        "option": OPTION_VISION,
        "fields": {
            "enabled": {"type": "boolean", "default": False},
            "max_images": {
                "type": "integer",
                "default": VISION_MAX_IMAGES_DEFAULT,
                "minimum": VISION_MAX_IMAGES_RANGE[0],
                "maximum": VISION_MAX_IMAGES_RANGE[1],
            },
            "max_bytes": {
                "type": "integer",
                "default": VISION_MAX_BYTES_DEFAULT,
                "minimum": VISION_MAX_BYTES_RANGE[0],
                "maximum": VISION_MAX_BYTES_RANGE[1],
            },
            "provider": {"type": "string", "description": "绑定 body.providers 里的视觉 provider"},
            "base_url": {"type": "string", "description": "内联视觉端点（与 provider 二选一）"},
            "model": {"type": "string"},
            "api_key_ref": {"type": "string", "description": "SecretRef 名称，非明文"},
        },
        "modes": list(VISION_MODES),
        "modes_explained": {
            VISION_MODE_DISABLED: "不支持图片输入：附件落盘，回复如实说明未解析",
            VISION_MODE_NATIVE: "主模型原生多模态：content 走 image_url + data:base64",
            VISION_MODE_DELEGATED: "双 provider：看图走视觉模型，对话走主模型",
        },
        "providers_option": OPTION_PROVIDERS,
        "provider_entry_fields": list(PROVIDER_ENTRY_FIELDS),
        "max_providers": MAX_PROVIDERS,
    }
