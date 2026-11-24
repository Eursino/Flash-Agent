"""Runtime 配置 Schema（单一契约源，CFG-001~007 / FR-002/003/007/011）。

Console 校验与 Runtime 本地校验共用本 Schema；版本号变更需同时更新
docs/contracts/openapi.json 与前端类型。
"""

from __future__ import annotations

from typing import Any

from jsonschema import Draft202012Validator

CONFIG_SCHEMA_VERSION = "1.0"

EXECUTION_MODES = ("direct", "fast_tool", "complex")

#: ``body.profile`` 里内联参与对话的制品类型（SOUL → AGENTS → skills/*/SKILL.md）。
PROFILE_INLINE_KINDS = ("SOUL", "AGENTS", "SKILL")

#: 单个 profile 内联文档条数上限（SOUL/AGENTS/各 Skill 全算上，防御异常数据）。
MAX_PROFILE_DOCUMENTS = 128

#: 单个 profile 内联的**技能组成文件**（脚本等）条数上限（t_a7e0a397）。
MAX_PROFILE_SKILL_FILES = 64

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
                        "enum": ["llama_cpp", "vllm", "strata", "openai_compatible", "generic"],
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
                # 启用时 local_exec 进入工具目录，且**每次调用都必须人工审批**
                # （risk_level=privileged，不因通道关闭审批而直通）。
                "local_exec": {"type": "boolean"},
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


def schema_errors(body: Any) -> list[str]:
    """契约 Schema 的其余错误（关键字段之外的类型/枚举/上限）。"""
    if not isinstance(body, dict):
        return ["<root>: 配置体不是对象"]
    return [
        f"{'/'.join(str(part) for part in error.absolute_path) or '<root>'}: {error.message}"
        for error in Draft202012Validator(RUNTIME_CONFIG_SCHEMA).iter_errors(body)
    ]


def config_errors(body: Any) -> list[str]:
    """关键字段 + 契约 Schema 的合并错误清单（去重、保序）。

    这是「一份配置能不能被真实应用」的**唯一判定入口**：启动期拒绝、Console 下发前
    复核、Runtime 热应用复核都调用它。
    """
    merged: list[str] = []
    for item in [*critical_config_errors(body), *schema_errors(body)]:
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
            "max_tokens": 1024,
        },
        "tools": {"allowed": [], "denied": [], "max_tools_per_request": 16},
    }
