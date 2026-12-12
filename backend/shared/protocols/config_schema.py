"""Runtime 配置 Schema（单一契约源，CFG-001~007 / FR-002/003/007/011）。

Console 校验与 Runtime 本地校验共用本 Schema；版本号变更需同时更新
docs/contracts/openapi.json 与前端类型。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from jsonschema import Draft202012Validator

from shared.protocols.providers import (
    DEFAULT_MAX_INPUT_TOKENS,
    DEFAULT_MAX_OUTPUT_TOKENS,
    MAX_TOKENS_DEFAULT,
    MIN_OUTPUT_TOKENS,
    RUNTIME_CONTEXT_WINDOW_MIN,
    TOKEN_UNIT_PATTERN,
    VENDORS,
    TokenUnitError,
    humanize_token_limit,
    max_input_tokens,
    max_output_tokens,
    parse_token_limit,
    token_value_error_message,
)

CONFIG_SCHEMA_VERSION = "1.0"

EXECUTION_MODES = ("direct", "fast_tool", "complex")

#: ``body.profile`` 里内联参与对话的制品类型（SOUL → AGENTS → skills/*/SKILL.md）。
PROFILE_INLINE_KINDS = ("SOUL", "AGENTS", "SKILL")

#: 单个 profile 内联文档条数上限（SOUL/AGENTS/各 Skill 全算上，防御异常数据）。
MAX_PROFILE_DOCUMENTS = 128

#: 单个 profile 内联的**技能组成文件**（脚本等）条数上限（t_a7e0a397）。
MAX_PROFILE_SKILL_FILES = 64

#: 内置本地执行工具配置段（t_ad5ccbad，v1.3.5）。
#:
#: 形态一（旧写法，仍是合法契约）：``"local_exec": true/false`` —— 只表达启用/禁用，
#: ``auto_approve`` 恒为 false（每次调用仍需人工审批）。
#: 形态二（新写法）：``{"enabled": true, "auto_approve": false}``。
#:
#: ``auto_approve`` 的语义**只对 local_exec 生效**：为 true 且 ``enabled`` 不为 false 时，
#: 该工具的调用跳过审批挂起直接执行（审计仍落盘并标注 ``auto_approved=true``）；
#: 默认为 false = 现行审批流程不变。其它 privileged 工具（``http_request_write`` 等）
#: 不受本开关影响。``default`` 只是给 Console/前端表单的注解，不作为运行时兜底。
_LOCAL_EXEC_SCHEMA: dict[str, Any] = {
    "anyOf": [
        {"type": "boolean"},
        {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "enabled": {"type": "boolean"},
                "auto_approve": {"type": "boolean", "default": False},
            },
        },
    ]
}

#: 旧布尔写法里被视为「关闭」的字符串（历史容错，与 t_a7e0a397 的读取口径一致）。
_FALSE_LIKE_STRINGS = frozenset({"0", "false", "no", "off"})


@dataclass(frozen=True)
class LocalExecSettings:
    """``tools.local_exec`` 的解析结果（Console 校验与 Runtime 执行共用同一口径）。"""

    enabled: bool = True
    auto_approve: bool = False


def resolve_local_exec_settings(config: Mapping[str, Any] | None) -> LocalExecSettings:
    """解析 ``tools.local_exec``：缺省 / 旧 boolean / 新对象三形态统一成一份设置。

    fail-closed 口径：

    - 缺键 / ``tools`` 非对象 → 启用、不免审批（历史默认）；
    - 布尔 → 原样表达 ``enabled``，``auto_approve`` 恒 false；
    - 字符串（历史脏数据）→ 只认 ``"false"/"0"/"no"/"off"`` 为关闭；
    - 对象 → ``enabled`` 缺省 true，``auto_approve`` **只有严格布尔 True** 才算打开
      （``"true"``/``1`` 一律按未声明，绝不因类型强转变成免审批）。
    """
    tools = (config or {}).get("tools") if isinstance(config, Mapping) else None
    if not isinstance(tools, Mapping) or "local_exec" not in tools:
        return LocalExecSettings()
    value = tools.get("local_exec")
    if isinstance(value, bool):
        return LocalExecSettings(enabled=value, auto_approve=False)
    if isinstance(value, str):
        return LocalExecSettings(
            enabled=value.strip().lower() not in _FALSE_LIKE_STRINGS, auto_approve=False
        )
    if isinstance(value, Mapping):
        enabled = value.get("enabled", True)
        if "enabled" in value and not isinstance(enabled, bool):
            # 非布尔 ``enabled`` 是脏数据：按「未声明」= 启用（与历史实现一致），
            # 但绝不让它和 auto_approve 组合成免审批（fail-closed）。
            return LocalExecSettings(enabled=True, auto_approve=False)
        auto_approve = value.get("auto_approve") is True
        return LocalExecSettings(
            enabled=enabled, auto_approve=auto_approve and enabled
        )
    return LocalExecSettings()

#: ``body.profile``：Profile 绑定 runtime 并真实生效于对话的**内联载体**（人类指令
#: t_e8b3677c 第 1 点）。
#:
#: 写入侧两种形态：
#: 1. **草稿/模板**里只放引用 ``{"profile_id": "..."}``（或 ``slug``）；Console 发布
#:    配置版本时按 profile_service 的**已发布**制品解析并替换成形态 2（未发布制品
#:    一律不得入线上配置）；
#: 2. **已发布版本**里的完整内联：``documents``（含逐字 body）+ ``manifest``
#:    （path/kind/version/sha256，逐字核验用）+ 拼装指纹 ``assembled_sha256``。
#:
#: Runtime 只用形态 2 拼装 ``system_prompt``，因此配置回滚（desired 指向旧版本）时
#: profile 自然随之回滚 —— 内联内容就在版本 body 里，不需要另一次 profile 查询。
_PROFILE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        # 形态 1：引用（发布期解析成形态 2）
        "profile_id": {"type": "string", "minLength": 1, "maxLength": 64},
        "slug": {"type": "string", "minLength": 2, "maxLength": 63},
        # 形态 2：发布期内联结果（只读，Console 生成）
        "profile_slug": {"type": "string", "maxLength": 63},
        "profile_name": {"type": "string", "maxLength": 128},
        "assembled_sha256": {"type": "string", "maxLength": 64},
        "prompt_chars": {"type": "integer", "minimum": 0, "maximum": 65536},
        "prompt_limit": {"type": "integer", "minimum": 1, "maximum": 65536},
        "manifest": {
            "type": "array",
            "maxItems": MAX_PROFILE_DOCUMENTS,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["kind", "path", "version", "sha256"],
                "properties": {
                    "kind": {"type": "string", "enum": list(PROFILE_INLINE_KINDS)},
                    "path": {"type": "string", "minLength": 1, "maxLength": 200},
                    "version": {"type": "integer", "minimum": 1},
                    "sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                },
            },
        },
        "documents": {
            "type": "array",
            "maxItems": MAX_PROFILE_DOCUMENTS,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["kind", "path", "version", "sha256", "body"],
                "properties": {
                    "kind": {"type": "string", "enum": list(PROFILE_INLINE_KINDS)},
                    "path": {"type": "string", "minLength": 1, "maxLength": 200},
                    "version": {"type": "integer", "minimum": 1},
                    "sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                    "body": {"type": "string", "maxLength": 262144},
                },
            },
        },
        # t_a7e0a397：技能组成文件（脚本等）——只参与**落盘**，不进 system_prompt。
        # 发布期从已发布 SKILL 制品（skills/<name>/... 非 SKILL.md）内联；Runtime 配置
        # 收敛时按 path+sha256 物化到 <workspace>/skills/<name>/ 并清理旧版本文件。
        "skill_files": {
            "type": "array",
            "maxItems": MAX_PROFILE_SKILL_FILES,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["path", "version", "sha256", "body"],
                "properties": {
                    "path": {"type": "string", "minLength": 1, "maxLength": 200},
                    "version": {"type": "integer", "minimum": 1},
                    "sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                    "body": {"type": "string", "maxLength": 262144},
                },
            },
        },
    },
}

#: 生效配置里 ``channels`` 的最大条数。写入侧（``create_channel``）必须与本常量同源校验：
#: 只在读取侧限制会让第 17 个通道写进库、随后整份生效配置校验失败（CONFIG_FETCH 409），
#: 把该 Runtime 的所有配置应用/回滚一起卡死（复审 MAJOR-03）。
MAX_CHANNELS = 16

# --------------------------------------------------------------------------- v1.2 F2
#: ``tools.http_request``（设计包 ``docs/design/v1.2/02_http_tool.md`` §7 / D2 / D3）。
#:
#: 值域常量在**这里**（``shared`` 层不得 import ``runtime.http_policy``，否则分层反向依赖），
#: 与 ``runtime/http_policy.py`` 的硬上限必须逐项一致；两侧对拍见
#: ``tests/test_v12_w13_http_config_gate.py``（改一处必须改两处，否则该用例变红）。
#:
#: 关键不变量：
#: - ``http_request`` 是**可选对象**：旧配置不带该键 = 关闭（``enabled`` 缺省 false）；
#: - ``enabled`` 严格 True 才下发读工具，写工具另需 ``allow_write`` 严格 True；
#: - ``denied_hosts`` 永远优先于 ``allowed_hosts``（运行期语义在 ``http_policy``）；
#: - 端口默认 ``[80, 443]``，其他端口必须显式配置（防「公网 IP + 内网端口」探测）；
#: - 超时/响应体有**硬上限**，配置只能收紧不能放宽。
HTTP_TOOL_CAPABILITY = "http_tool"
HTTP_REQUEST_HOSTS_MAX_ITEMS = 64
HTTP_REQUEST_HOST_MAX_LENGTH = 253
HTTP_REQUEST_PORTS_DEFAULT: tuple[int, ...] = (80, 443)
HTTP_REQUEST_PORTS_MAX_ITEMS = 16
HTTP_REQUEST_TIMEOUT_MIN = 1
HTTP_REQUEST_TIMEOUT_MAX = 30
HTTP_REQUEST_RESPONSE_BYTES_MIN = 1024
HTTP_REQUEST_RESPONSE_BYTES_MAX = 262144
HTTP_REQUEST_REDIRECTS_MIN = 0
HTTP_REQUEST_REDIRECTS_MAX = 3
HTTP_REQUEST_PER_RUN_MIN = 1
HTTP_REQUEST_PER_RUN_MAX = 16

#: 主机名列表（``allowed_hosts`` / ``denied_hosts``）的**结构**约束。
#: 字符/标签级语义（只允许 ``*.`` 前缀通配、标签不得以 ``-`` 起止……）由
#: :func:`http_request_config_errors` 给出，JSON Schema 只兜类型/条数/长度。
_HTTP_HOST_LIST_SCHEMA: dict[str, Any] = {
    "type": "array",
    "maxItems": HTTP_REQUEST_HOSTS_MAX_ITEMS,
    "uniqueItems": True,
    "items": {
        "type": "string",
        "minLength": 1,
        "maxLength": HTTP_REQUEST_HOST_MAX_LENGTH,
    },
}

_HTTP_REQUEST_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        # 缺省 = 关（旧配置不带该键等价于 enabled=false）
        "enabled": {"type": "boolean"},
        # 写工具三重闸门的第二重（另两重：enabled + 环境 FA_ALLOW_WRITE_TOOLS）
        "allow_write": {"type": "boolean"},
        # 空 = 公网任意（仍过 SSRF 网段检查）；非空 = 白名单模式；denied 永远优先
        "allowed_hosts": _HTTP_HOST_LIST_SCHEMA,
        "denied_hosts": _HTTP_HOST_LIST_SCHEMA,
        "allowed_ports": {
            "type": "array",
            "minItems": 1,
            "maxItems": HTTP_REQUEST_PORTS_MAX_ITEMS,
            "uniqueItems": True,
            "items": {"type": "integer", "minimum": 1, "maximum": 65535},
        },
        "timeout_seconds": {
            "type": "number",
            "minimum": HTTP_REQUEST_TIMEOUT_MIN,
            "maximum": HTTP_REQUEST_TIMEOUT_MAX,
        },
        "max_response_bytes": {
            "type": "integer",
            "minimum": HTTP_REQUEST_RESPONSE_BYTES_MIN,
            "maximum": HTTP_REQUEST_RESPONSE_BYTES_MAX,
        },
        "max_redirects": {
            "type": "integer",
            "minimum": HTTP_REQUEST_REDIRECTS_MIN,
            "maximum": HTTP_REQUEST_REDIRECTS_MAX,
        },
        "max_requests_per_run": {
            "type": "integer",
            "minimum": HTTP_REQUEST_PER_RUN_MIN,
            "maximum": HTTP_REQUEST_PER_RUN_MAX,
        },
    },
}

RUNTIME_CONFIG_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "https://flash-agent.local/schemas/runtime-config-1.0.json",
    "title": "FlashAgent Runtime Config",
    "type": "object",
    "additionalProperties": False,
    # RT-001 / MAJOR-1：``provider`` 是**必填**的关键段。缺 provider 的配置在启动期会被
    # 拒绝（``runtime.startup_validation``），若这里不声明必填，同一条「缺关键字段」的
    # 配置就能经 CONFIG_FETCH 热更新通道下发并静默回落 env/内置默认 —— 保护会被正常业务
    # 通道绕过。``partial=True``（模板/版本草稿）会递归去掉 required，因此三级继承的
    # 分层覆盖语义不受影响。
    "required": ["schema_version", "runner", "provider"],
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
                # t_f9c88ee8：上限与 Console 的 Provider 选项 / 服务端范围校验同源，且可由
                # env（FA_CONFIG_MAX_OUTPUT_TOKENS，默认 393216 = 384K）配置 —— 见
                # ``shared.protocols.providers.max_output_tokens``；``sync_token_bounds()``
                # 在每次校验前把最新 env 值刷进本节点的 maximum（改 env 立即生效）。
                # 值接受「整数或带 K/M 单位的字符串」，校验前由 ``normalize_token_units``
                # 归一成 int（存储恒为 int）。
                "max_tokens": {
                    "type": ["integer", "string"],
                    "pattern": TOKEN_UNIT_PATTERN,
                    "minimum": MIN_OUTPUT_TOKENS,
                    "maximum": DEFAULT_MAX_OUTPUT_TOKENS,
                    "description": (
                        "输出 token 上限：整数，或带 K/M 单位的字符串"
                        "（如 262k、384K、1M；K=1024，M=1048576）"
                    ),
                    "examples": [1024, "262k", "384K"],
                },
                # FR-009：不支持时 UI 必须显示"不支持"，不能假装生效
                "enable_thinking": {"type": "boolean"},
                "reasoning_effort": {"type": "string", "enum": ["none", "low", "medium", "high"]},
                # PV-001/003/004/005：供应商、上下文窗口、流式与白名单额外参数
                "vendor": {
                    "type": "string",
                    # 单一来源：shared.protocols.providers.VENDORS（新增 vendor 不得漏改）
                    "enum": list(VENDORS),
                },
                # t_f9c88ee8：输入窗口上限同样由 env（FA_CONFIG_MAX_INPUT_TOKENS，默认
                # 1048576 = 1M）配置，并接受 K/M 单位字符串（见 ``max_tokens`` 注释）。
                "context_window": {
                    "type": ["integer", "string"],
                    "pattern": TOKEN_UNIT_PATTERN,
                    "minimum": RUNTIME_CONTEXT_WINDOW_MIN,
                    "maximum": DEFAULT_MAX_INPUT_TOKENS,
                    "description": (
                        "上下文窗口（输入 tokens）上限：整数，或带 K/M 单位的字符串"
                        "（如 262k、1M；K=1024，M=1048576）"
                    ),
                    "examples": [32768, "262k", "1M"],
                },
                "stream": {"type": "boolean"},
                "extra_params": {"type": "object"},
                # t_fd917460：视觉（多模态）能力声明 —— 企微入站图片走这里决定
                # 「原生多模态 / 双 provider 看图 / 不支持如实回执」。
                "vision": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "enabled": {"type": "boolean"},
                        "max_images": {"type": "integer", "minimum": 1, "maximum": 10},
                        "max_bytes": {
                            "type": "integer", "minimum": 1024, "maximum": 20971520,
                        },
                        # 双 provider：绑定 body.providers 里的具名视觉 provider
                        "provider": {"type": "string", "minLength": 1, "maxLength": 128},
                        # 或内联视觉端点（与 provider 二选一）
                        "base_url": {"type": "string", "format": "uri", "minLength": 1},
                        "model": {"type": "string", "minLength": 1, "maxLength": 200},
                        "api_key_ref": {"type": "string", "maxLength": 128},
                    },
                },
            },
        },
        # t_fd917460：具名 Provider 列表（「主模型 + 视觉模型」双 provider 组合的
        # 绑定目标）。只出现引用（api_key_ref），明文密钥永不进入配置体。
        "providers": {
            "type": "array",
            "maxItems": 8,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["name", "base_url", "model"],
                "properties": {
                    "name": {"type": "string", "minLength": 1, "maxLength": 128},
                    "label": {"type": "string", "maxLength": 128},
                    "base_url": {"type": "string", "format": "uri", "minLength": 1},
                    "model": {"type": "string", "minLength": 1, "maxLength": 200},
                    "vendor": {
                        "type": "string",
                        "enum": list(VENDORS),
                    },
                    "api_key_ref": {"type": "string", "maxLength": 128},
                },
            },
        },
        # 人类指令 t_e8b3677c：Profile 绑定 runtime 并真实生效于对话（发布期内联、
        # 随配置版本下发、随配置回滚）。草稿只放引用，已发布版本放完整内联内容。
        "profile": _PROFILE_SCHEMA,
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
                # t_a7e0a397：内置本地执行工具开关（默认启用；管理员可禁）。
                # t_ad5ccbad（v1.3.5）：升级为对象 ``{enabled, auto_approve}``，
                # 兼容旧 boolean 写法（true/false = enabled，auto_approve 恒 false）。
                # ``auto_approve=true``（默认 false）时该工具调用免审批直接执行，
                # 但审计仍落盘（``auto_approved=true`` 标记）；其它 privileged 工具
                # （``http_request_write`` 等）不受影响。
                "local_exec": _LOCAL_EXEC_SCHEMA,
                # v1.2 F2：Agent HTTP 工具（可选对象；旧配置不带该键 = 默认关闭）。
                # Console 只对声明 ``http_tool`` 能力的 Runtime 下发本段（能力门控
                # 在 ``config_service.apply_runtime_sections``）。
                "http_request": _HTTP_REQUEST_SCHEMA,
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


def _is_int(value: Any) -> bool:
    # bool 是 int 的子类，``True`` 不能当成合法预算。
    return isinstance(value, int) and not isinstance(value, bool)


# --------------------------------------------------------------------------- t_f9c88ee8
#: ``provider`` 里接受「整数或 K/M 单位字符串」的两个字段（输入窗口 / 输出上限）。
_TOKEN_UNIT_FIELDS: tuple[str, ...] = ("context_window", "max_tokens")


def sync_token_bounds() -> None:
    """把 env 里最新的 token 上限刷进契约 Schema（「改 .env 立即生效」的落点）。

    上限来自 ``FA_CONFIG_MAX_INPUT_TOKENS`` / ``FA_CONFIG_MAX_OUTPUT_TOKENS``（默认
    1M / 384K）。**不能在 import 期固化成常量**：那样同进程里改了 ``os.environ``
    （运维改 .env 后重启/热更，或测试里 monkeypatch）下一次 validate 仍按旧上限判。
    字典原地改，所有持有 ``RUNTIME_CONFIG_SCHEMA`` 引用的调用方（Console validate、
    Runtime 启动期/热应用、test_executor）看到的是同一份。
    """
    properties = RUNTIME_CONFIG_SCHEMA["properties"]["provider"]["properties"]
    properties["max_tokens"]["maximum"] = max_output_tokens()
    properties["context_window"]["maximum"] = max_input_tokens()


def _provider_token_items(body: Any) -> list[tuple[str, Any]]:
    """取出 ``provider.{context_window,max_tokens}`` 里**实际出现**的字段。"""
    if not isinstance(body, dict):
        return []
    provider = body.get("provider")
    if not isinstance(provider, dict):
        return []
    return [(field, provider[field]) for field in _TOKEN_UNIT_FIELDS if field in provider]


def _is_token_unit_path(path: Any) -> bool:
    parts = tuple(str(part) for part in path)
    return len(parts) == 2 and parts[0] == "provider" and parts[1] in _TOKEN_UNIT_FIELDS


def _token_field_error(field: str, value: Any) -> str | None:
    """``provider/<field>`` 的非法取值错误（唯一文案来源，``None`` = 合法）。

    MAJOR-1（t_9bd98757）：解析器保证只抛 :class:`TokenUnitError`，这里再兜一层
    ``ValueError`` / ``OverflowError`` —— 校验路径**任何**解析异常都必须是「一条可读的
    校验错误」，绝不允许穿透成 500（Console）或启动崩溃（Runtime）。
    """
    try:
        parse_token_limit(value)
    except TokenUnitError as exc:
        return f"provider/{field}: {exc}"
    except (ValueError, OverflowError):  # pragma: no cover - parse_token_limit 已收敛
        return f"provider/{field}: {token_value_error_message(value)}"
    return None


def token_unit_errors(body: Any) -> list[str]:
    """``provider.context_window`` / ``provider.max_tokens`` 的非法取值错误（单一文案来源）。

    JSON Schema 只能表达「整数，或匹配 ``TOKEN_UNIT_PATTERN`` 的字符串」，说不清
    「K=1024 / M=1048576」「1G 不支持」；schema 的 pattern 错误又是英文正则串，运维看不懂。
    因此 schema 仍保留 pattern（契约/前端类型要用），但 ``pattern`` / ``type`` 两类错误由
    本函数的中文文案取代（``iter_schema_errors`` 丢弃它们，避免一处错误两种说法 ——
    MINOR-2：``true`` / ``null`` / 数组同时出现英文类型错误与中文单位错误）。
    """
    errors: list[str] = []
    for field, value in _provider_token_items(body):
        message = _token_field_error(field, value)
        if message is not None:
            errors.append(message)
    return errors


def normalize_token_units(body: Any) -> tuple[Any, list[str]]:
    """把 ``provider.context_window`` / ``max_tokens`` 的 K/M 单位字符串解析成 int。

    返回 ``(归一化后的 body, 错误清单)``，**不原地改入参**：可解析的值一律换成 int
    （存储恒为 int），不可解析的保留原值并给出 ``provider/<field>: ...`` 错误 —— 能不能
    用仍由调用方按校验结果判定（草稿允许存非法值，validate/publish 必须拦下）。
    """
    items = _provider_token_items(body)
    if not items:
        return body, []
    provider = dict(body["provider"])
    normalized = {**body, "provider": provider}
    errors: list[str] = []
    for field, value in items:
        try:
            provider[field] = parse_token_limit(value)
        except TokenUnitError as exc:
            errors.append(f"provider/{field}: {exc}")
        except (ValueError, OverflowError):  # pragma: no cover - parse_token_limit 已收敛
            errors.append(f"provider/{field}: {token_value_error_message(value)}")
    return normalized, errors


def critical_config_errors(body: Any) -> list[str]:
    """关键字段清单（RT-001 的单一实现，Console 与 Runtime 共用同一口径）。

    Runtime 启动期（``runtime.startup_validation``）与 Console 的下发/校验路径都必须用
    这一份清单，否则「启动期拒绝、热更新却放行」的绕过会再次出现（MAJOR-1）。

    | 字段 | 规则 |
    |---|---|
    | ``schema_version`` | 存在且是字符串（契约版本由 Schema 的 const 校验） |
    | ``runner`` | 对象，``mode`` ∈ EXECUTION_MODES，``max_model_calls`` 1..64、``max_tool_rounds`` 0..16 整数 |
    | ``provider`` | 对象，``base_url`` / ``model`` 非空字符串（缺失不得静默回落 env） |
    """
    errors: list[str] = []
    if not isinstance(body, dict):
        return ["<root>: 配置体不是对象"]

    if "schema_version" not in body:
        errors.append("schema_version: 缺失（配置必须声明契约版本）")
    elif not isinstance(body.get("schema_version"), str):
        errors.append("schema_version: 必须是字符串")

    runner = body.get("runner")
    if not isinstance(runner, dict):
        errors.append("runner: 缺失或不是对象（执行预算无从而知）")
        runner = {}
    mode = runner.get("mode")
    if mode is None:
        errors.append("runner.mode: 缺失")
    elif mode not in EXECUTION_MODES:
        errors.append(f"runner.mode: {mode!r} 不在 {list(EXECUTION_MODES)}")
    for key, low, high in (
        ("max_model_calls", 1, 64),
        ("max_tool_rounds", 0, 16),
    ):
        value = runner.get(key)
        if value is None:
            errors.append(f"runner.{key}: 缺失")
        elif not _is_int(value):
            errors.append(f"runner.{key}: {value!r} 不是整数（拒绝执行而不是 500）")
        elif not low <= value <= high:
            errors.append(f"runner.{key}: {value} 超出 {low}..{high}")

    provider = body.get("provider")
    if not isinstance(provider, dict):
        errors.append("provider: 缺失或不是对象（不再静默回落环境变量）")
        provider = {}
    base_url = provider.get("base_url")
    if not isinstance(base_url, str) or not base_url.strip():
        errors.append("provider.base_url: 缺失或为空")
    model = provider.get("model")
    if not isinstance(model, str) or not model.strip():
        errors.append("provider.model: 缺失或为空")
    return errors


def iter_schema_errors(schema: dict[str, Any], body: Any):
    """遍历契约 Schema 错误，产出 ``(路径元组, 文案)``。

    t_f9c88ee8 / t_9bd98757：``provider.context_window`` / ``provider.max_tokens`` 的
    ``pattern`` **与 ``type``** 错误被丢弃 —— 这两条路径的非法取值由
    :func:`token_unit_errors` 用中文单一文案报告：

    - ``pattern`` 的文案是英文正则串，运维看不懂；
    - ``type``（``true`` / ``null`` / 数组 / 对象）会同时产生「英文类型错误 + 中文单位错误」
      两条说法（MINOR-2），统一只报中文那一条；
    - ``minimum`` / ``maximum`` 保留判定，但文案改中文双写（v1.3 B4）：``384.5K`` 换算后
      393728 超上限时报 ``393728 超过上限 384K（393216）`` —— 既有英文 ``is greater than
      the maximum of`` 只有精确整数，运维得自己拿计算器换算。
    """
    for error in Draft202012Validator(schema).iter_errors(body):
        if _is_token_unit_path(error.absolute_path) and error.validator in {"pattern", "type"}:
            continue
        if _is_token_unit_path(error.absolute_path) and error.validator in {"maximum", "minimum"}:
            # 精确值（``error.instance`` / 边界）一个都不省：人类口径只加在前后，替换不了整数。
            bound = humanize_token_limit(int(error.validator_value))
            relation = "超过上限" if error.validator == "maximum" else "低于下限"
            yield tuple(error.absolute_path), f"{error.instance} {relation} {bound}"
            continue
        yield tuple(error.absolute_path), error.message


def schema_errors(body: Any) -> list[str]:
    """契约 Schema 的其余错误（关键字段之外的类型/枚举/上限）。"""
    if not isinstance(body, dict):
        return ["<root>: 配置体不是对象"]
    # t_f9c88ee8：校验前现取 env 上限 + 把 K/M 单位字符串归一成 int，范围判定才有意义
    # （字符串的 ``minimum/maximum`` 在 JSON Schema 里不生效）。
    sync_token_bounds()
    normalized, _unit_errors = normalize_token_units(body)
    messages: list[str] = []
    for path, message in iter_schema_errors(RUNTIME_CONFIG_SCHEMA, normalized):
        text = "/".join(str(part) for part in path) or "<root>"
        messages.append(f"{text}: {message}")
    return messages


#: 主机名标签：字母/数字/``-``/``_``（现实里存在带下划线的主机名，运行期匹配也不拒绝）。
_HOST_LABEL = re.compile(r"^[0-9a-z_]([0-9a-z_-]{0,61}[0-9a-z_])?$")
#: 出现即说明写的是 **URL** 而不是主机（scheme/路径/端口/userinfo/IPv6 方括号）。
_HOST_FORBIDDEN_CHARS = frozenset("/:@?#[]\\ \t\r\n")
#: 主机名段错误码：错误文本已带字段路径，这里给稳定码便于前端/日志分流。
HTTP_HOST_FORMAT_INVALID = "HTTP_HOST_FORMAT_INVALID"
HTTP_HOST_DUPLICATE = "HTTP_HOST_DUPLICATE"


def _host_entry_error(value: Any) -> str | None:
    """一条主机白/黑名单项的**结构**校验；``None`` = 合法。

    JSON Schema 只能表达「字符串、长度 ≤253」，表达不了「允许 ``*.suffix`` 但不允许
    裸 ``*`` / ``a*b`` / ``example.*``」「标签不得以 ``-`` 起止」这些主机名语义。
    把这些留给运行期，结果是**配置发布成功、每次调用才失败**（错误码退化成
    ``HTTP_INVALID_URL``），运维看不到是配置写错了 —— 所以在发布前拦。
    """
    if not isinstance(value, str):
        return "必须是字符串"
    if value != value.strip():
        return "不允许首尾空白"
    text = value.strip()
    if not text:
        return "不能为空"
    if len(text) > HTTP_REQUEST_HOST_MAX_LENGTH:
        return f"超过 {HTTP_REQUEST_HOST_MAX_LENGTH} 字符上限"
    if text == "*":
        return "不允许裸 * 通配（只允许精确主机或 *.example.com）"
    if text.startswith("*."):
        suffix = text[2:]
    else:
        suffix = text
        if "*" in text:
            return "只允许 *. 前缀通配（不接受 a*b / example.*）"
    if not suffix:
        return "*. 前缀后必须有主机名"
    if suffix.startswith(".") or suffix.endswith(".") or ".." in suffix:
        return "主机名不能以 . 开头/结尾，也不能出现连续点"
    if any(char in _HOST_FORBIDDEN_CHARS for char in suffix):
        return "只写主机名，不要带 scheme/路径/端口/方括号（如 https://a.com/x、a.com:443）"
    for label in suffix.split("."):
        if not label:
            return "主机名出现空标签"
        if label.startswith("-") or label.endswith("-"):
            return f"标签 {label!r} 不能以 - 开头或结尾"
        if label.isascii():
            if not _HOST_LABEL.match(label.lower()):
                return f"标签 {label!r} 含非法字符（只允许字母/数字/-/_）"
        else:
            try:
                ascii_label = label.encode("idna").decode("ascii")
            except UnicodeError:
                return f"标签 {label!r} 不是合法的 IDN（无法转 punycode）"
            if len(ascii_label) > 63:
                return f"标签 {label!r} 转 punycode 后超过 63 字符"
    return None


def _normalized_host_key(value: str) -> str:
    text = value.strip().lower().rstrip(".")
    if text.isascii():
        return text
    try:
        return text.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return text


def http_request_config_errors(body: Any) -> list[str]:
    """``tools.http_request`` 的**语义**校验（JSON Schema 之外的「主机名语义/重复项」）。

    与 :func:`schema_errors` 互补：本函数只报 JSON Schema 表达不了的错误，因此
    :func:`config_errors` 的合并结果里不会出现「同一处错误两种说法」。

    覆盖（设计 §5.6 / §7 约定）：
    - 主机名只允许精确主机或 ``*.`` 前缀通配，禁止裸 ``*``/中缀 ``*``/scheme/端口/路径；
    - 标签长度 ≤63、不得以 ``-`` 起止、IDN 必须能转 punycode；
    - 同一列表内**归一后**重复的规则（``Example.com`` 与 ``example.com``）；
    - 数值上限/端口范围由 JSON Schema 管（``timeout_seconds`` 1..30、
      ``max_response_bytes`` 1024..262144、``allowed_ports`` 1..65535 等）。
    """
    errors: list[str] = []
    if not isinstance(body, dict):
        return errors
    tools = body.get("tools")
    if not isinstance(tools, dict):
        return errors
    section = tools.get("http_request")
    if not isinstance(section, dict):
        # 非对象 / 缺失：JSON Schema 已经给出结论（缺失 = 关闭，不是错误）
        return errors
    for key in ("allowed_hosts", "denied_hosts"):
        value = section.get(key)
        if value is None:
            continue
        if not isinstance(value, list):
            # 类型错误由 JSON Schema 报（保持错误文本单一来源）
            continue
        seen: dict[str, int] = {}
        for index, entry in enumerate(value):
            reason = _host_entry_error(entry)
            if reason:
                errors.append(
                    f"tools/http_request/{key}/{index}: {reason}（{HTTP_HOST_FORMAT_INVALID}）"
                )
                continue
            normalized = _normalized_host_key(str(entry))
            if normalized in seen:
                errors.append(
                    f"tools/http_request/{key}/{index}: {entry!r} 与第 {seen[normalized]} 项"
                    f"归一后重复（{HTTP_HOST_DUPLICATE}）"
                )
            else:
                seen[normalized] = index
    return errors


def config_errors(body: Any) -> list[str]:
    """关键字段 + 契约 Schema + ``tools.http_request`` 语义的合并错误清单（去重、保序）。

    这是「一份配置能不能被真实应用」的**唯一判定入口**：启动期拒绝、Console 下发前
    复核、Runtime 热应用复核都调用它。
    """
    merged: list[str] = []
    for item in [
        *critical_config_errors(body),
        *schema_errors(body),
        *token_unit_errors(body),
        *http_request_config_errors(body),
    ]:
        if item not in merged:
            merged.append(item)
    return merged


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
            # t_9bd98757（MINOR-3）：env 把上限收得比默认值还小时，默认值跟着收紧 ——
            # 否则「新建模板」拿到的默认 body 一出生就不合规（自相矛盾的 400）。
            "max_tokens": min(MAX_TOKENS_DEFAULT, max_output_tokens()),
        },
        # t_9208f9bd（v1.3.5）：默认**不写** ``tools.allowed``。
        #
        # M-02 的授权口径是三态（``runtime/tool_runtime.resolve_authorized_tools``）：
        # 键缺失或 ``None`` = 不限制；``[]`` = 白名单空集 = **全部工具禁用**；
        # ``[names]`` = 仅这些工具。旧默认把 ``allowed`` 写成 ``[]``，于是「启用
        # http_request / local_exec」这种只改 ``enabled`` 不动 ``allowed`` 的新配置
        # 一出生就被全禁：工具既不进模型 Schema 也不许执行 → 模型只能把调用写成
        # DSML 文本 → 本轮判 UNRESOLVED_TOOL_INTENT（v1.3.3 诊断卡 t_a17488cd）。
        #
        # 默认配置的语义应当是「没有工具级限制」（管理员要收紧时显式写 ``allowed``），
        # 因此这里省略该键；``denied`` 保持 ``[]``（= 没有禁止项，语义正确）。
        "tools": {"denied": [], "max_tools_per_request": 16},
    }
