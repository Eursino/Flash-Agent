"""VendorAdapter：llama.cpp / vLLM / Strata / 通用 OpenAI 兼容协议差异适配（PV-001~006）。

本模块把 `shared.protocols.providers` 的单一来源契约落到运行时：

- 只透传白名单内的额外参数（受管字段一律拒绝）；
- 关闭 thinking：Strata 用 ``enable_thinking=false``；llama.cpp/vLLM 用
  ``chat_template_kwargs.enable_thinking=false``；不支持时**明确报告**而不是假装生效；
- 能力矩阵：``verified`` / ``unverified`` / ``unsupported``，供 Console 展示
  「已验证/未验证/不支持」（PV-005）；
- 断流/部分响应/超时仍由 Provider 抛 ``ProviderError`` 并计入调用预算（PV-006）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from shared.protocols.providers import (
    ProviderSpecError,
    VendorSpec,
    build_request_patch,
    capabilities_matrix,
    detect_vendor,
    normalize_vendor,
    validate_extra_params,
)

__all__ = [
    "VendorAdapter",
    "VendorSpec",
    "ProviderSpecError",
    "build_adapter_from_config",
    "capabilities_matrix",
]


@dataclass(slots=True)
class VendorAdapter:
    vendor: str
    enable_thinking: bool | None = None
    reasoning_effort: str | None = None
    extra_params: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        self.vendor = normalize_vendor(self.vendor)
        # 构造期校验：非法/危险透传尽早失败，而不是运行到一半才报错
        self.extra_params = validate_extra_params(self.vendor, self.extra_params)

    @classmethod
    def from_config(cls, provider_conf: dict[str, Any]) -> "VendorAdapter":
        base_url = str(provider_conf.get("base_url") or "")
        model = str(provider_conf.get("model") or "")
        vendor = provider_conf.get("vendor") or detect_vendor(base_url=base_url, model=model)
        return cls(
            vendor=normalize_vendor(vendor),
            enable_thinking=provider_conf.get("enable_thinking"),
            reasoning_effort=provider_conf.get("reasoning_effort"),
            extra_params=provider_conf.get("extra_params") or {},
        )

    def patch(self) -> tuple[dict[str, Any], dict[str, Any]]:
        return build_request_patch(
            self.vendor,
            enable_thinking=self.enable_thinking,
            reasoning_effort=self.reasoning_effort,
            extra_params=self.extra_params,
        )

    def apply(self, payload: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        """把适配结果合并进请求体；受管字段保持原值。"""
        patch, report = self.patch()
        managed = {"model", "messages", "tools", "tool_choice", "stream", "max_tokens",
                   "temperature"}
        for key, value in patch.items():
            if key in managed:
                continue
            payload[key] = value
        report["vendor"] = self.vendor
        return payload, report

    def capabilities(self) -> dict[str, Any]:
        return capabilities_matrix(self.vendor)


def build_adapter_from_config(provider_conf: dict[str, Any]) -> VendorAdapter:
    return VendorAdapter.from_config(provider_conf)
