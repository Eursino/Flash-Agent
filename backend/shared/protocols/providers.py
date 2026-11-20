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

from dataclasses import dataclass, field
from typing import Any

STATUS_VERIFIED = "verified"
STATUS_UNVERIFIED = "unverified"
STATUS_UNSUPPORTED = "unsupported"

VENDOR_LLAMA_CPP = "llama_cpp"
VENDOR_VLLM = "vllm"
VENDOR_STRATA = "strata"
VENDOR_OPENAI = "openai_compatible"
VENDOR_GENERIC = "generic"

VENDORS: tuple[str, ...] = (
    VENDOR_LLAMA_CPP,
    VENDOR_VLLM,
    VENDOR_STRATA,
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
_REASONING_EFFORT_VENDORS = frozenset({VENDOR_STRATA, VENDOR_OPENAI})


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

#: CR-002：上下文窗口 2048~1048576（1M）
CONTEXT_WINDOW_TOKENS_RANGE: tuple[int, int] = (2048, 1048576)
CONTEXT_WINDOW_TOKENS_DEFAULT = 32768
#: 超时 1s~10min（毫秒）
TIMEOUT_MS_RANGE: tuple[int, int] = (1000, 600000)
TIMEOUT_MS_DEFAULT = 120000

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
    report: dict[str, Any] = {"vendor": resolved, "applied": [], "unsupported": []}

    if enable_thinking is False:
        if resolved in _THINKING_KEY_VENDORS:
            patch["enable_thinking"] = False
            report["applied"].append("enable_thinking=false")
        elif resolved in _CHAT_TEMPLATE_VENDORS:
            patch["chat_template_kwargs"] = {"enable_thinking": False}
            report["applied"].append("chat_template_kwargs.enable_thinking=false")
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
            patch["reasoning_effort"] = effort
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
