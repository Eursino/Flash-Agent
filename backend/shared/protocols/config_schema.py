"""Runtime 配置 Schema（单一契约源，CFG-001~007 / FR-002/003/007/011）。

Console 校验与 Runtime 本地校验共用本 Schema；版本号变更需同时更新
docs/contracts/openapi.json 与前端类型。
"""

from __future__ import annotations

from typing import Any

CONFIG_SCHEMA_VERSION = "1.0"

EXECUTION_MODES = ("direct", "fast_tool", "complex")

#: 生效配置里 ``channels`` 的最大条数。写入侧（``create_channel``）必须与本常量同源校验：
#: 只在读取侧限制会让第 17 个通道写进库、随后整份生效配置校验失败（CONFIG_FETCH 409），
#: 把该 Runtime 的所有配置应用/回滚一起卡死（复审 MAJOR-03）。
MAX_CHANNELS = 16

RUNTIME_CONFIG_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "https://flash-agent.local/schemas/runtime-config-1.0.json",
    "title": "FlashAgent Runtime Config",
    "type": "object",
    "additionalProperties": False,
    "required": ["schema_version", "runner"],
    "properties": {
        "schema_version": {"type": "string", "const": CONFIG_SCHEMA_VERSION},
        "runner": {
            "type": "object",
            "additionalProperties": False,
            "required": ["mode", "max_model_calls", "max_tool_rounds"],
            "properties": {
                # native | flash（FR-001）
                "engine": {"type": "string", "enum": ["flash", "native"]},
                "mode": {"type": "string", "enum": list(EXECUTION_MODES)},
                "max_model_calls": {"type": "integer", "minimum": 1, "maximum": 64},
                "max_tool_rounds": {"type": "integer", "minimum": 0, "maximum": 16},
                # 恢复预算独立于主预算；Fast 默认 0（FR-007）
                "max_recovery_calls": {"type": "integer", "minimum": 0, "maximum": 8},
                # UI-12 / FR-010：一次请求里最多向模型暴露多少个工具（0 = 不暴露）。
                # 运行期 ``ToolSelector(max_tools=...)`` 用真正的这个值，不再是硬编码 16。
                "max_visible_tools": {"type": "integer", "minimum": 0, "maximum": 50},
                "finalize_on_exhaustion": {"type": "boolean"},
                "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 600},
            },
        },
        "provider": {
            "type": "object",
            "additionalProperties": False,
            "required": ["base_url", "model"],
            "properties": {
                "base_url": {"type": "string", "format": "uri", "minLength": 1},
                "model": {"type": "string", "minLength": 1, "maxLength": 200},
                "api_key_ref": {"type": "string", "maxLength": 128},
                "temperature": {"type": "number", "minimum": 0, "maximum": 2},
                "max_tokens": {"type": "integer", "minimum": 1, "maximum": 32768},
                # FR-009：不支持时 UI 必须显示"不支持"，不能假装生效
                "enable_thinking": {"type": "boolean"},
                "reasoning_effort": {"type": "string", "enum": ["none", "low", "medium", "high"]},
                # PV-001/003/004/005：供应商、上下文窗口、流式与白名单额外参数
                "vendor": {
                    "type": "string",
                    "enum": ["llama_cpp", "vllm", "strata", "openai_compatible", "generic"],
                },
                "context_window": {"type": "integer", "minimum": 1024, "maximum": 1048576},
                "stream": {"type": "boolean"},
                "extra_params": {"type": "object"},
            },
        },
        "tools": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "allowed": {
                    "type": "array",
                    "maxItems": 64,
                    "items": {"type": "string", "minLength": 1, "maxLength": 128},
                },
                "denied": {
                    "type": "array",
                    "maxItems": 64,
                    "items": {"type": "string", "minLength": 1, "maxLength": 128},
                },
                "max_tools_per_request": {"type": "integer", "minimum": 0, "maximum": 32},
            },
        },
        # DEF-008：已登记 Channel 必须进入生效配置，否则 Runtime 无从实例化长连接。
        # 这里只出现「配置形态」（引用与参数），明文密钥永不进入配置体。
        "channels": {
            "type": "array",
            "maxItems": MAX_CHANNELS,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["name", "channel_type"],
                "properties": {
                    "id": {"type": "string", "maxLength": 64},
                    "name": {"type": "string", "minLength": 1, "maxLength": 128},
                    "channel_type": {
                        "type": "string",
                        "enum": ["wecom", "web", "cli", "other"],
                    },
                    "enabled": {"type": "boolean"},
                    "settings": {"type": "object"},
                    # SecretRef：只传引用（id/名称/环境变量名），不传明文。
                    "secret_ref": {"type": "string", "maxLength": 64},
                    "secret_ref_name": {"type": "string", "maxLength": 128},
                },
            },
        },
    },
}


def default_runtime_config() -> dict[str, Any]:
    return {
        "schema_version": CONFIG_SCHEMA_VERSION,
        "runner": {
            "engine": "flash",
            "mode": "fast_tool",
            "max_model_calls": 2,
            "max_tool_rounds": 1,
            "max_recovery_calls": 0,
            "finalize_on_exhaustion": False,
            # 与 ``tools.max_tools_per_request`` 同值：默认最多向模型暴露 16 个工具
            "max_visible_tools": 16,
            "timeout_seconds": 60,
        },
        "provider": {
            "base_url": "http://mock-llm:8090/v1",
            "model": "mock-small",
            "temperature": 0.2,
            "max_tokens": 1024,
        },
        "tools": {"allowed": [], "denied": [], "max_tools_per_request": 16},
    }
