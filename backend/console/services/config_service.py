"""配置中心基础：模板 / 版本 / 校验 / 发布（CFG-001~007 的服务端骨架）。"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import Engine, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, SessionTransaction

from console.api.errors import ApiError
from console.db.base import (
    begin_immediate,
    can_write_in_place,
    create_session_factory,
    lock_critical_section,
)
from console.db.models import (
    ConfigAssignment,
    ConfigSkillSnapshot,
    ConfigTemplate,
    ConfigVersion,
    Runtime,
    RuntimeGroupMember,
)
from console.services import (
    profile_inline_service,
    provider_health,
    revocation_guard,
    secret_injection,
)
from shared.protocols import config_merge
from shared.protocols.config_schema import (
    CONFIG_SCHEMA_VERSION,
    HTTP_TOOL_CAPABILITY,
    RUNTIME_CONFIG_SCHEMA,
    config_errors,
    default_runtime_config,
    http_request_config_errors,
    iter_schema_errors,
    normalize_token_units,
    resolve_local_exec_settings,
    sync_token_bounds,
    token_unit_errors,
)
from shared.protocols.roles import SCOPE_RUNTIME, SCOPE_RUNTIME_GROUP, VALID_SCOPE_TYPES
from shared.protocols.runner_policy import POLICY_TEMPLATE_NAME, mode_ceiling

logger = logging.getLogger("flashagent.console.config")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def canonical_json(body: dict[str, Any]) -> str:
    return json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def body_sha256(body: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


def canonical_stored(raw: str) -> str:
    """列里读回的 JSON 文本 → 规范形（跨方言比较用）。

    PG 的 ``JSONText`` 读回是 ``json.dumps`` **默认分隔符**（``"k": 1``，见
    ``console/db/json.py``，为与 v1.0 SQLite 存量文本逐字对齐），而 ``canonical_json``
    是紧凑分隔符；直接比较字符串会让「同值 PATCH」在 PG 上被判成有变更（W3-5c PG
    矩阵红：``test_patch_same_value_is_idempotent_noop``）。这里只用于**比较**，
    存储口径不变（写入仍是 ``canonical_json``）。
    """
    try:
        loaded = json.loads(raw)
    except (TypeError, ValueError):
        return raw
    if not isinstance(loaded, dict):
        return raw
    return canonical_json(loaded)


@dataclass(frozen=True, slots=True)
class ValidationIssue:
    """校验结论的结构化错误项（W2-minor MINOR-2）。

    ``errors`` 保留旧的自由文本列表（前端/日志既有口径不破）；``issues`` 与之一一对应
    并携带 **稳定错误码 + details**，让 ``POST /config-versions/{id}/validate`` 与发布期
    的 ``ApiError.code`` 同一口径（前端按 code 分支，不匹配中文文案）。
    """

    code: str
    message: str
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ValidationOutcome:
    valid: bool
    errors: list[str]
    issues: list[ValidationIssue] = field(default_factory=list)


#: ``validate_config_body`` 的 Schema 错误码（与 JSON-Schema 校验失败同源）。
CONFIG_SCHEMA_INVALID = "CONFIG_SCHEMA_INVALID"
#: ``secret_ref_errors`` 的错误码（SecretRef 无法解析，见 MAJOR-M2）。
#: D2（v1.1.1）：把「不存在」与「存在但解密失败」拆成两个码 —— 早期合并成一条
#: 「不存在或无法解密」，排障时会把 ``FA_MASTER_KEY``/``key_version`` 不一致误读成
#: 「忘了建密钥」，也不会暴露「引用填了 id」这种合法写法。
SECRET_REF_UNRESOLVED = "SECRET_REF_UNRESOLVED"
#: 引用在库里既无同名也无同 id 的密钥（真的没建）。
SECRET_REF_NOT_FOUND = "SECRET_REF_NOT_FOUND"
#: 密钥存在但解不开（主密钥版本/值不一致、密文损坏）。
SECRET_REF_DECRYPT_FAILED = "SECRET_REF_DECRYPT_FAILED"
#: 版本 body 声明的执行模式预算超过运行期硬上限（R6-P3-3；与 UI-12 策略接口同码）。
MODE_CEILING_EXCEEDED = "MODE_CEILING_EXCEEDED"


def mode_ceiling_issues(body: dict[str, Any]) -> list["ValidationIssue"]:
    """版本 body **自身声明**的执行模式预算是否越过运行期硬上限（R6-P3-3）。

    ``runtime/modes.py`` 的 ``ModePolicy.clamp()`` 会把预算夹到 ``HARD_LIMITS``
    （fast_tool 最多 ``max_model_calls=2`` / ``max_tool_rounds=1``，direct 恰好一次）。
    发布侧若放行更大的值，UI 上显示的策略与实际执行值不一致（「假装生效」）——R6 现场
    发布的 ``fast_tool 4/3`` 就是这样：运行期偷偷夹成 2/1。

    因此发布校验与运行期**同源**（``shared.protocols.runner_policy.MODE_LIMITS``）：
    越界即拒绝（与 UI-12 的 ``PUT /runner-policy`` 同一错误码），而不是静默夹取
    ——夹取会让「发布出去的版本 body」与「用户提交的内容」不一致，但又不报错。

    口径：只看**本版本 body 里同时给出的 ``runner.mode`` 与预算字段**。模式来自继承层
    时无法在单层判断（该层可能只写 ``max_model_calls``），此时仍由运行期 ``clamp()``
    兜底；UI 发布整份 body，恒会命中本校验。
    """
    runner = body.get("runner")
    if not isinstance(runner, dict):
        return []
    mode = runner.get("mode")
    ceiling = mode_ceiling(mode) if isinstance(mode, str) else {}
    if not ceiling:  # 模式缺失/非法：交给 Schema 校验（错误码 CONFIG_SCHEMA_INVALID）
        return []
    issues: list[ValidationIssue] = []
    # R6-BE-fix MINOR-2：三个预算字段都要校验。旧实现只遍历前两个，
    # ``fast_tool max_recovery_calls=8`` 于是 validate/publish 全绿、运行期被 ``clamp()``
    # 夹成 1 —— 与前两个字段同一类「假装生效」，且 ``MODE_LIMITS`` 本来就带这个上限。
    for field_name in ("max_model_calls", "max_tool_rounds", "max_recovery_calls"):
        value = runner.get(field_name)
        if isinstance(value, bool) or not isinstance(value, int):
            continue  # 类型错误同样归 Schema
        limit = ceiling.get(field_name)
        if limit is None or value <= limit:
            continue
        issues.append(
            ValidationIssue(
                code=MODE_CEILING_EXCEEDED,
                message=(
                    f"runner.{field_name}: {mode} 模式的运行期硬上限是 {limit}，当前 {value}；"
                    "超出部分运行期会被夹到上限，下发会与实际执行不一致"
                    f"（请改为不超过 {limit} 后重新校验/发布）"
                ),
                details={"mode": mode, "field": field_name, "value": value, "limit": limit},
            )
        )
    return issues


def mode_ceiling_warnings(body: dict[str, Any] | None) -> list[dict[str, Any]]:
    """存量版本的执行预算越界**告警**（R6-BE-fix MINOR-3）。

    P3-3 的双门（validate / publish）只拦「新发布」；已经 ``published`` 的存量版本
    （R6 现场的 ``fast_tool 4/3/180``）仍可被 apply/rollback 下发，运行期照样被
    ``clamp()`` 夹到硬上限 —— 面板显示 4/3、实际跑 2/1。

    修复**不回溯存量**（已发布版本的 body 是不可变快照，改写会连带改变设备侧已应用
    版本的哈希）。因此在 apply/rollback 时把这些越界项作为 ``warnings`` 随响应返回、
    并落审计 detail，让运维当场看到「这份配置下发后不会按声明执行」；一键纠正走
    ``scripts/clamp_version_budgets.py``（在同模板下生成夹取后的 draft 版本）。
    """
    warnings: list[dict[str, Any]] = []
    for issue in mode_ceiling_issues(body or {}):
        warnings.append({
            "code": issue.code,
            "field": issue.details.get("field"),
            "mode": issue.details.get("mode"),
            "value": issue.details.get("value"),
            "limit": issue.details.get("limit"),
            "message": issue.message,
            "fix": "scripts/clamp_version_budgets.py --apply（生成夹取后的 draft 版本）",
        })
    return warnings


def version_mode_ceiling_warnings(version: "ConfigVersion | None") -> list[dict[str, Any]]:
    """``ConfigVersion`` 存量 body 的预算越界告警（body 解析失败视为无告警）。"""
    if version is None:
        return []
    try:
        body = json.loads(version.body_json or "{}")
    except ValueError:
        return []
    return mode_ceiling_warnings(body if isinstance(body, dict) else None)


# ---------------------------------------------------------------------------
# 工具下发一致性告警（v1.3.2 FIX-DEEPSEEK-TOOLCALL P2，诊断 §9.5）
# ---------------------------------------------------------------------------
TOOL_NOT_DELIVERED = "TOOL_NOT_DELIVERED"
TOOL_DISABLED_BUT_MENTIONED = "TOOL_DISABLED_BUT_MENTIONED"

#: 生效配置/Profile 文本里可能出现的工具名（用于「教它调工具、配置又关掉」检测）。
_MENTIONED_TOOL_RE = re.compile(r"\b(local_exec|http_request_write|http_request)\b")

#: R2 / MINOR-6：否定句（「不要使用 local_exec」「禁止调用 local_exec」）不是「教它调
#: 工具」，报警只会变成噪声。命中工具名前 _NEGATION_WINDOW 个字符内出现否定词即跳过。
_NEGATION_RE = re.compile(
    r"(不要|不用|不需要|不启用|不使用|别|勿|禁止|避免|不得|不能|不应|无需|"
    r"never|do not|don't|avoid|without|no need)",
    re.IGNORECASE,
)
_NEGATION_WINDOW = 24


def _instruction_texts(conf: dict[str, Any]) -> list[str]:
    """配置里会被模型看到的**指令文本**（Profile 内联文档 + 技能组成文件 + 兼容形态）。

    R2 / MINOR-6：旧实现只 ``json.dumps(body["profile"])``，技能正文（``kind=SKILL``
    / ``skill_files``）虽在 profile 内，但一旦上层换成 ``body.skills`` / 草稿形态就漏扫。
    这里显式列出全部指令载体，保证「技能教它调工具、配置又关掉」一定告警。
    """
    texts: list[str] = []

    def _collect(value: Any) -> None:
        if isinstance(value, str):
            texts.append(value)
        elif isinstance(value, dict):
            for key in ("body", "content", "text"):
                if isinstance(value.get(key), str):
                    texts.append(value[key])
        elif isinstance(value, (list, tuple)):
            for item in value:
                _collect(item)

    profile = conf.get("profile")
    if isinstance(profile, dict):
        _collect(profile.get("documents"))
        _collect(profile.get("skill_files"))
        # 兼容更早/更简的形态：``profile.skills`` / ``profile.instructions``
        for key in ("skills", "instructions", "system_prompt"):
            _collect(profile.get(key))
    # 兼容草稿形态：``body.skills`` / ``body.instructions``（不在 schema 里也不漏扫）
    for key in ("skills", "instructions", "system_prompt"):
        _collect(conf.get(key))
    return texts


def _mentioned_tools(texts: list[str]) -> list[str]:
    """指令文本里**真的在教模型调用**的工具名（否定句不算，MINOR-6）。

    否定判定只看**同一分句**（``。；;！!？?`` 换行为界）内的前文：否则「不要用搜索；
    改用 http_request 取数」会把后半句的真实用法也一起吞掉。
    """
    mentioned: set[str] = set()
    for text in texts:
        for match in _MENTIONED_TOOL_RE.finditer(text):
            window = text[max(0, match.start() - _NEGATION_WINDOW): match.start()]
            clause = re.split(r"[。；;！!？?\n]", window)[-1]
            if _NEGATION_RE.search(clause):
                continue
            mentioned.add(match.group(1))
    return sorted(mentioned)


def tool_delivery_warnings(body: dict[str, Any] | None) -> list[dict[str, Any]]:
    """**下发期**告警：该配置下工具 Schema 是否根本不会下发（诊断 §9.5）。

    触发条件（诊断 §7.2/§8）：``runner.mode=direct``（永不下发工具）或
    ``tools.local_exec=false`` 且 HTTP 工具未启用。此时模型仍可能「想调工具」，只能
    把调用写成 content 文本（DSML / ``<tool_call>``），旧版 runtime 会静默当最终答复。

    只告警、不阻断（合法配置仍有单轮问答用途）；文案给出可操作的纠正方向。
    """
    conf: dict[str, Any] = body if isinstance(body, dict) else {}
    runner_raw = conf.get("runner")
    runner: dict[str, Any] = runner_raw if isinstance(runner_raw, dict) else {}
    tools_raw = conf.get("tools")
    tools: dict[str, Any] = tools_raw if isinstance(tools_raw, dict) else {}
    mode = runner.get("mode")
    warnings: list[dict[str, Any]] = []

    http_raw = tools.get("http_request")
    http_section: dict[str, Any] = http_raw if isinstance(http_raw, dict) else {}
    http_enabled = bool(http_section.get("enabled"))
    # t_ad5ccbad：local_exec 支持 ``{enabled, auto_approve}`` 对象写法，启用判定必须与
    # Runtime 执行端同源（``resolve_local_exec_settings``），否则对象写法在这里会被
    # 误当成「启用」而漏掉 TOOL_NOT_DELIVERED 告警。
    local_exec_disabled = not resolve_local_exec_settings(conf).enabled

    if mode == "direct":
        warnings.append(
            {
                "code": TOOL_NOT_DELIVERED,
                "field": "runner.mode",
                "message": (
                    "runner.mode=direct 永不下发工具 Schema：模型无法真实调用任何工具，"
                    "只会把调用写成文本（DSML/工具标签），本次执行将判为未完成；"
                    "需要工具时请改用 fast_tool / complex"
                ),
                "fix": "把 runner.mode 改为 fast_tool 或 complex",
            }
        )
    elif local_exec_disabled and not http_enabled:
        warnings.append(
            {
                "code": TOOL_NOT_DELIVERED,
                "field": "tools",
                "message": (
                    "tools.local_exec=false 且 HTTP 工具未启用：通道工具目录可能为空，"
                    "模型会把工具调用写成文本（DSML/工具标签），执行不会真实发生；"
                    "请确认 tools.* 与 MCP 工具目录非空"
                ),
                "fix": "启用 tools.local_exec 或 tools.http_request.enabled，或接入 MCP 工具",
            }
        )

    mentioned = _mentioned_tools(_instruction_texts(conf))
    disabled = []
    if local_exec_disabled and "local_exec" in mentioned:
        disabled.append("local_exec")
    if not http_enabled:
        disabled.extend(
            name for name in ("http_request", "http_request_write") if name in mentioned
        )
    if disabled:
        warnings.append(
            {
                "code": TOOL_DISABLED_BUT_MENTIONED,
                "field": "profile/skills",
                "message": (
                    f"Profile/Skill 文本提到 {sorted(set(disabled))}，但该配置未启用这些工具："
                    "模型会被要求调用却无法真实执行（只会输出文本工具调用）"
                ),
                "fix": "启用对应 tools.* 开关，或从 Profile/Skill 文本移除这些工具名",
            }
        )
    return warnings


def version_tool_delivery_warnings(version: "ConfigVersion | None") -> list[dict[str, Any]]:
    """``ConfigVersion`` body 的工具下发一致性告警（body 解析失败视为无告警）。"""
    if version is None:
        return []
    try:
        body = json.loads(version.body_json or "{}")
    except ValueError:
        return []
    return tool_delivery_warnings(body if isinstance(body, dict) else None)


@dataclass(slots=True)
class LastGoodProbe:
    """``last_good`` 提升前的**预检结果**（MINOR-04）。

    探测（HTTP 网络 I/O）必须在写闸/写事务**之外**完成：心跳与 HELLO 都在写事务里
    调用 ``promote_last_good``，若在事务内探测 Provider（默认 1500ms、可到 10s），
    期间持写闸会阻塞全部写入。调用方先用只读会话调用
    :func:`prepare_last_good_probe` 拿结果，再把结果传进 :func:`promote_last_good`。

    ``ok is None`` 表示无需探测（探测关闭 / 无 provider / last_good 指针未变），
    不是「未探测成功」——避免把「无需探测」误判成失败。
    """

    target: str
    ok: bool | None = None
    detail: str = ""


def validate_config_body(body: dict[str, Any], *, partial: bool = True) -> ValidationOutcome:
    """校验配置。

    - ``partial=True``（模板/版本层）：允许只写要覆盖的字段，类型与取值范围仍然校验，
      这样三级继承才有意义；
    - ``partial=False``（有效配置）：必须满足完整 Schema（含必填项），并与 Runtime 启动期
      / 热应用**同源**判定（``config_errors``：关键字段清单 + 契约 Schema）。RT-001 /
      MAJOR-1：两处口径必须一致，否则「启动期拒绝、热更新放行」的绕过会复现。
    """
    if not partial:
        errors = config_errors(body)
        return ValidationOutcome(
            valid=not errors, errors=errors,
            issues=[ValidationIssue(code=CONFIG_SCHEMA_INVALID, message=text) for text in errors],
        )
    # t_f9c88ee8：K/M 单位字符串先归一成 int（范围判定/存储都按 int 口径），
    # 上限在每次校验前从 env 现取（FA_CONFIG_MAX_INPUT_TOKENS /
    # FA_CONFIG_MAX_OUTPUT_TOKENS，默认 1M / 384K）。
    sync_token_bounds()
    normalized, unit_errors = normalize_token_units(body)
    schema = _partial_schema(RUNTIME_CONFIG_SCHEMA)
    errors = [
        f"{'/'.join(str(part) for part in path) or '<root>'}: {message}"
        for path, message in sorted(
            iter_schema_errors(schema, normalized),
            key=lambda item: [str(part) for part in item[0]],
        )
    ]
    # 非法单位（1G / abc / -1k）与 schema 校验同源文案（provider/<field>: ...）
    errors.extend(unit_errors)
    # v1.2 F2（W1-3）：主机名语义（只允许 ``*.`` 前缀通配/标签规则/归一后重复）JSON
    # Schema 表达不了，单层模板校验也要拦 —— 否则非法主机名能发布成功，Runtime 每次
    # 调用才失败（错误码退化成 HTTP_INVALID_URL，运维看不见是配置写错）。
    errors.extend(http_request_config_errors(body))
    return ValidationOutcome(
        valid=not errors, errors=errors,
        issues=[ValidationIssue(code=CONFIG_SCHEMA_INVALID, message=text) for text in errors],
    )


def _partial_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """递归去掉 required，保留类型/枚举/范围约束（用于单层模板校验）。"""
    result = dict(schema)
    result.pop("required", None)
    properties = result.get("properties")
    if isinstance(properties, dict):
        result["properties"] = {key: _partial_schema(value) for key, value in properties.items()}
    items = result.get("items")
    if isinstance(items, dict):
        result["items"] = _partial_schema(items)
    return result


def validate_effective_config(db: Session, runtime_id: str) -> ValidationOutcome:
    body = effective_config(db, runtime_id)
    outcome = validate_config_body(body, partial=False)
    errors = list(outcome.errors)
    issues = list(outcome.issues)
    # MAJOR-M2：SecretRef 必须真的能解析（否则 Runtime 侧只能 fail-closed，
    # 与其让「配了不生效」上线，不如在下发前 409 暴露）。
    secret_issues = secret_ref_issues(db, body)
    errors.extend(issue.message for issue in secret_issues)
    issues.extend(secret_issues)
    return ValidationOutcome(valid=not errors, errors=errors, issues=issues)


def secret_ref_issues(db: Session, body: dict[str, Any] | None) -> list[ValidationIssue]:
    """配置体里无法解析的 SecretRef → 结构化错误（引用名，不含明文）。

    D2（v1.1.1）：引用可以是**密钥名称**或**密钥 id**（Console 密钥管理返回两者，
    「从资源插入 Provider 预设」写的是 id）。解析统一走
    :func:`console.services.secret_injection.resolve_secret_refs_detailed`，并把
    「不存在」与「存在但解密失败」拆成不同 code / 文案：
    后者是主密钥或密文问题，改配置或重建密钥都救不回来，必须让部署方看见。
    """
    resolution = secret_injection.resolve_secret_refs_detailed(
        db, secret_injection.collect_api_key_refs(body)
    )
    issues: list[ValidationIssue] = []
    for name in resolution.missing:
        issues.append(
            ValidationIssue(
                code=SECRET_REF_NOT_FOUND,
                message=(
                    f"api_key_ref: 密钥引用 {name} 不存在（请在 Console → 密钥管理先创建该密钥；"
                    "引用可填密钥名称或密钥 id）"
                ),
                details={"ref": name, "reason": "not_found"},
            )
        )
    for name in resolution.undecryptable:
        issues.append(
            ValidationIssue(
                code=SECRET_REF_DECRYPT_FAILED,
                message=(
                    f"api_key_ref: 密钥引用 {name} 存在但无法解密（密文与当前 "
                    "FA_MASTER_KEY / FA_MASTER_KEY_VERSION 不一致：核对部署密钥后重建或轮换该密钥）"
                ),
                details={"ref": name, "reason": "decrypt_failed"},
            )
        )
    # v1.3.1 方案乙：Channel settings 里的 SecretRef（企微 bot_secret_ref）与 provider
    # 同口径校验 —— 写了引用但不存在的密钥，必须在发布/下发前暴露，而不是等 Runtime
    # 长连接 fail-closed（SECRET_REF_UNRESOLVED）才发现「配了不生效」。
    channel_resolution = secret_injection.resolve_secret_refs_detailed(
        db, secret_injection.collect_channel_secret_refs(body)
    )
    for name in channel_resolution.missing:
        issues.append(
            ValidationIssue(
                code=SECRET_REF_NOT_FOUND,
                message=(
                    f"bot_secret_ref: 密钥引用 {name} 不存在（请在 Console → 密钥管理先创建该密钥；"
                    "引用可填密钥名称或密钥 id）"
                ),
                details={"ref": name, "reason": "not_found", "field": "bot_secret_ref"},
            )
        )
    for name in channel_resolution.undecryptable:
        issues.append(
            ValidationIssue(
                code=SECRET_REF_DECRYPT_FAILED,
                message=(
                    f"bot_secret_ref: 密钥引用 {name} 存在但无法解密（密文与当前 "
                    "FA_MASTER_KEY / FA_MASTER_KEY_VERSION 不一致：核对部署密钥后重建或轮换该密钥）"
                ),
                details={
                    "ref": name, "reason": "decrypt_failed", "field": "bot_secret_ref",
                },
            )
        )
    return issues


def secret_ref_errors(db: Session, body: dict[str, Any] | None) -> list[str]:
    """配置体里无法解析的 SecretRef → 可读错误（引用名，不含明文）。"""
    return [issue.message for issue in secret_ref_issues(db, body)]


def create_template(
    db: Session,
    *,
    name: str,
    scope_type: str,
    scope_id: str,
    body: dict[str, Any],
    created_by: str | None,
) -> ConfigTemplate:
    if scope_type not in VALID_SCOPE_TYPES:
        raise ApiError(400, "INVALID_SCOPE", "scope_type 非法")
    if scope_type != "global" and not scope_id:
        raise ApiError(400, "INVALID_SCOPE", "非全局模板必须指定 scope_id")
    _assert_name_scope_free(db, name=name, scope_type=scope_type, scope_id=scope_id)
    # t_f9c88ee8：token 上限字段的 K/M 单位字符串在落库前归一为 int（存储恒为 int）
    body, _unit_errors = normalize_token_units(body)
    now = utc_now()
    template = ConfigTemplate(
        id=str(uuid.uuid4()),
        name=name,
        scope_type=scope_type,
        scope_id=scope_id,
        schema_version=CONFIG_SCHEMA_VERSION,
        body_json=canonical_json(body),
        created_by=created_by,
        created_at=now,
        updated_at=now,
    )
    db.add(template)
    db.flush()
    return template


def _assert_name_scope_free(
    db: Session,
    *,
    name: str,
    scope_type: str,
    scope_id: str,
    exclude_id: str | None = None,
) -> None:
    """``(name, scope_type, scope_id)`` 唯一（与 DB 唯一约束同口径；编辑时排除自身）。"""
    query = select(ConfigTemplate.id).where(
        ConfigTemplate.name == name,
        ConfigTemplate.scope_type == scope_type,
        ConfigTemplate.scope_id == scope_id,
    )
    if exclude_id is not None:
        query = query.where(ConfigTemplate.id != exclude_id)
    if db.scalar(query) is not None:
        raise ApiError(409, "TEMPLATE_EXISTS", "同名同范围的模板已存在")


def get_template(db: Session, template_id: str) -> ConfigTemplate:
    template = db.get(ConfigTemplate, template_id)
    if template is None:
        raise ApiError(404, "TEMPLATE_NOT_FOUND", "配置模板不存在")
    return template


def template_versions(db: Session, template_id: str) -> list[ConfigVersion]:
    """模板下的全部版本（按 ``version_no`` 升序）—— 删除守卫与 scope 锁定共用。"""
    return list(
        db.scalars(
            select(ConfigVersion)
            .where(ConfigVersion.template_id == template_id)
            .order_by(ConfigVersion.version_no)
        ).all()
    )


def template_snapshot(template: ConfigTemplate) -> dict[str, Any]:
    """审计用摘要：不含 body 明文，只留 sha256（审计表只存摘要哈希）。"""
    return {
        "name": template.name,
        "scope_type": template.scope_type,
        "scope_id": template.scope_id,
        "body_sha256": hashlib.sha256(template.body_json.encode("utf-8")).hexdigest(),
    }


def update_template(
    db: Session,
    *,
    template_id: str,
    name: str | None = None,
    scope_type: str | None = None,
    scope_id: str | None = None,
    body: dict[str, Any] | None = None,
) -> tuple[ConfigTemplate, list[str]]:
    """模板部分更新（DEF-017）。返回 ``(模板, 实际变更的字段名列表)``。

    **scope 变更约束策略（本接口的权威口径，已文档化在修复日志与路由 docstring）**：

    - 模板只要存在**已发布**版本（``status='published'``），就**禁止**改 scope
      （``409 TEMPLATE_SCOPE_LOCKED`` + 已发布版本清单）。原因：已发布版本已被
      ``publish_version()`` 解析到具体 Runtime 集合并下发，改模板 scope 会让「已下发内容」
      与「模板声明的归属」永久错位；正确的做法是新建一个目标 scope 的模板并发布新版本。
    - 只有 ``draft`` / ``validated``（尚未发布、未离开 Console）的版本时，**允许**改 scope：
      草稿尚未下发，模板归属就是它们的归属，改 scope 不会让任何设备上的存量配置漂移。
    - ``global`` 模板的 ``scope_id`` 恒为空；非 global 必须带 ``scope_id``。
    - 改 name 或 scope 会重新做 ``(name, scope_type, scope_id)`` 唯一校验（``409 TEMPLATE_EXISTS``）。

    幂等语义：字段「未提交」（``None``）保持原值；字段提交了但与现值相同 → 视为成功空操作
    （返回 200、``changed_fields=[]``），不写 ``updated_at``。四个字段全未提交 → ``400 EMPTY_PATCH``。
    """
    if name is None and scope_type is None and scope_id is None and body is None:
        raise ApiError(
            400, "EMPTY_PATCH", "PATCH 至少要包含 name / scope_type / scope_id / body 之一"
        )
    template = get_template(db, template_id)
    new_name = template.name if name is None else name
    new_scope_type = template.scope_type if scope_type is None else scope_type
    new_scope_id = template.scope_id if scope_id is None else scope_id
    if new_scope_type not in VALID_SCOPE_TYPES:
        raise ApiError(400, "INVALID_SCOPE", "scope_type 非法")
    if new_scope_type == "global":
        if scope_id is not None and scope_id.strip():
            raise ApiError(400, "INVALID_SCOPE", "全局模板的 scope_id 必须为空")
        # global 的 scope_id 恒为空：``PATCH {"scope_type": "global"}`` 即把归属归一
        new_scope_id = ""
    elif not new_scope_id.strip():
        raise ApiError(400, "INVALID_SCOPE", "非全局模板必须指定 scope_id")

    scope_changed = (new_scope_type, new_scope_id) != (template.scope_type, template.scope_id)
    if scope_changed:
        published = [v for v in template_versions(db, template_id) if v.status == "published"]
        if published:
            raise ApiError(
                409,
                "TEMPLATE_SCOPE_LOCKED",
                "模板已有已发布版本，不能改作用域；请新建目标作用域的模板并发布新版本",
                details={
                    "template_id": template_id,
                    "current_scope": {
                        "scope_type": template.scope_type, "scope_id": template.scope_id,
                    },
                    "requested_scope": {"scope_type": new_scope_type, "scope_id": new_scope_id},
                    "published_versions": [
                        {"version_id": v.id, "version_no": v.version_no, "status": v.status}
                        for v in published
                    ],
                    "published_versions_count": len(published),
                },
            )
    if new_name != template.name or scope_changed:
        _assert_name_scope_free(
            db,
            name=new_name,
            scope_type=new_scope_type,
            scope_id=new_scope_id,
            exclude_id=template.id,
        )

    changed: list[str] = []
    if new_name != template.name:
        template.name = new_name
        changed.append("name")
    if scope_changed:
        template.scope_type = new_scope_type
        template.scope_id = new_scope_id
        changed.append("scope")
    if body is not None:
        # t_f9c88ee8：模板 body 落库前把 K/M 单位字符串归一为 int（存储恒为 int）
        normalized_body, _unit_errors = normalize_token_units(body)
        canonical = canonical_json(normalized_body)
        if canonical != canonical_stored(template.body_json):
            template.body_json = canonical
            template.schema_version = CONFIG_SCHEMA_VERSION
            changed.append("body")
    if changed:
        template.updated_at = utc_now()
        db.add(template)
        db.flush()
    return template, changed


def delete_template(db: Session, template_id: str) -> dict[str, Any]:
    """删除模板（DEF-017）。被 ``config_versions`` 引用时 ``409 TEMPLATE_IN_USE`` + 引用清单。

    引用清单与守卫**同源**（同一个 ``template_versions()``），UI 据此显示「不可删」
    与明细，不会出现「列表说可删、删除却 409」的分歧。

    v1.3 方案甲起文案指向**退役 → 删除 → 删模板**路径（审查 R1 MINOR-2）：旧文案
    「版本是配置审计链，不允许删除 / 改用其他模板」在方案甲下已不成立 —— 已进入发布链
    的版本可以先退役（``POST /config-versions/{id}/retire``）再删除（``DELETE
    /config-versions/{id}``），删尽后模板即可删除。``details.versions`` 已有版本清单，
    前端可直接复用。
    """
    template = get_template(db, template_id)
    versions = template_versions(db, template_id)
    if versions:
        raise ApiError(
            409,
            "TEMPLATE_IN_USE",
            "模板仍被配置版本引用，不能删除：先把可退役的版本退役"
            "（POST /config-versions/{id}/retire），再删除这些版本"
            "（DELETE /config-versions/{id}），版本删尽后即可删除本模板",
            details={
                "template_id": template_id,
                "versions": [
                    {"version_id": v.id, "version_no": v.version_no, "status": v.status}
                    for v in versions
                ],
                "versions_count": len(versions),
                "guidance": (
                    "先退役可退役的版本（POST /config-versions/{id}/retire），"
                    "再逐个删除（DELETE /config-versions/{id}），版本删尽后即可删除模板"
                ),
            },
        )
    snapshot = template_snapshot(template)
    db.delete(template)
    db.flush()
    return snapshot


def create_version(
    db: Session,
    *,
    template_id: str,
    body: dict[str, Any],
    change_summary: str,
    created_by: str | None,
) -> ConfigVersion:
    template = db.get(ConfigTemplate, template_id)
    if template is None:
        raise ApiError(404, "TEMPLATE_NOT_FOUND", "配置模板不存在")
    next_no = (
        db.scalar(
            select(func.max(ConfigVersion.version_no)).where(
                ConfigVersion.template_id == template_id
            )
        )
        or 0
    ) + 1
    # t_f9c88ee8：单位字符串（262k/384K…）在落库前归一为 int —— 存储与 body_sha256
    # 都按归一后的 body 计算，读路径/发布/runtime 只会看到 int。
    body, _unit_errors = normalize_token_units(body)
    version = ConfigVersion(
        id=str(uuid.uuid4()),
        template_id=template_id,
        version_no=next_no,
        status="draft",
        schema_version=CONFIG_SCHEMA_VERSION,
        body_json=canonical_json(body),
        body_sha256=body_sha256(body),
        change_summary=change_summary[:500],
        created_by=created_by,
        created_at=utc_now(),
    )
    db.add(version)
    db.flush()
    return version


def update_version(
    db: Session,
    *,
    version_id: str,
    body: dict[str, Any] | None,
    change_summary: str | None,
    if_match: str | None,
) -> ConfigVersion:
    """草稿编辑（M-08 / 需求 §7.2「配置并发编辑用 If-Match/版本字段防丢失更新」）。

    - 只有 ``draft`` 可改：已校验/已发布的版本必须走"新建版本"而不是原地改写，
      否则已下发到设备的 sha 会与库内内容对不上；
    - ``If-Match`` 必填（缺失 → 428），值为上一版的 ``etag``（=``body_sha256``），
      不匹配 → 409 ``ETAG_MISMATCH``，避免两个编辑者互相覆盖；
    - 编辑后 sha 变化，版本回到 ``draft``（若原本是 validated 也已被上面拒绝）。
    """
    version = db.get(ConfigVersion, version_id)
    if version is None:
        raise ApiError(404, "VERSION_NOT_FOUND", "配置版本不存在")
    if version.status != "draft":
        raise ApiError(
            409,
            "VERSION_STATE_INVALID",
            f"当前状态 {version.status} 不可编辑；请新建版本",
        )
    if not if_match or not if_match.strip():
        raise ApiError(
            428,
            "PRECONDITION_REQUIRED",
            "编辑配置草稿必须携带 If-Match（上一版 etag）",
            details={"etag": version.body_sha256},
        )
    expected = if_match.strip().strip('"')
    if expected != "*" and expected != version.body_sha256:
        raise ApiError(
            409,
            "ETAG_MISMATCH",
            "配置草稿已被其他编辑者修改，请重新拉取后再提交",
            details={"current_etag": version.body_sha256, "if_match": expected},
        )
    if body is None and change_summary is None:
        raise ApiError(400, "EMPTY_PATCH", "PATCH 至少要包含 body 或 change_summary 之一")
    if body is not None:
        if not isinstance(body, dict):
            raise ApiError(400, "INVALID_BODY", "body 必须是对象")
        # t_f9c88ee8：草稿编辑同样落 int（单位字符串不留在库里）
        normalized_body, _unit_errors = normalize_token_units(body)
        version.body_json = canonical_json(normalized_body)
        version.body_sha256 = body_sha256(normalized_body)
        version.schema_version = CONFIG_SCHEMA_VERSION
    if change_summary is not None:
        version.change_summary = change_summary[:500]
    db.add(version)
    db.flush()
    return version


def validate_version(db: Session, version_id: str) -> ValidationOutcome:
    version = db.get(ConfigVersion, version_id)
    if version is None:
        raise ApiError(404, "VERSION_NOT_FOUND", "配置版本不存在")
    if version.status not in {"draft", "validated"}:
        raise ApiError(409, "VERSION_STATE_INVALID", f"当前状态 {version.status} 不可校验")
    body = json.loads(version.body_json)
    outcome = validate_config_body(body)
    errors = list(outcome.errors)
    issues = list(outcome.issues)
    # R6-P3-3：发布校验对齐运行期硬上限（fast_tool 2/1、direct 1/0 …）。越界即拒绝，
    # 否则 UI 显示 4/3、运行期夹到 2/1，下载的配置与真正执行的不一致（「假装生效」）。
    for issue in mode_ceiling_issues(body):
        errors.append(issue.message)
        issues.append(issue)
    # 人类指令 t_e8b3677c：``body.profile`` 是引用（profile_id/slug），发布期内联成已发布
    # 制品内容。校验阶段先做一次**同源**的解析 + 拼装预检，把「profile 不存在 / 没有已发布
    # 制品 / 拼装超 65536」这类问题在发布前暴露成可读的校验错误（而不是发布时才 400）。
    if not errors:
        _, profile_issue = profile_inline_service.profile_prompt_preview(db, body)
        if profile_issue is not None:
            # MINOR-2：保留发布期同一 code（SKILL_NO_PUBLISHED_VERSION /
            # SKILL_LEGACY_BACKFILL_REQUIRED / PROFILE_PROMPT_TOO_LONG …），文案不变。
            errors.append(f"profile: {profile_issue.message}")
            issues.append(
                ValidationIssue(
                    code=profile_issue.code,
                    message=profile_issue.message,
                    details=dict(profile_issue.details or {}),
                )
            )
    if not errors:
        # MAJOR-M2：api_key_ref 必须能解析（否则发布/下发后 Runtime 只能 fail-closed）
        secret_issues = secret_ref_issues(db, body)
        errors.extend(issue.message for issue in secret_issues)
        issues.extend(secret_issues)
    if not errors:
        version.status = "validated"
        db.add(version)
        db.flush()
    return ValidationOutcome(valid=not errors, errors=errors, issues=issues)


_SCOPE_RANK = {"global": 0, "runtime_group": 1, "runtime": 2}


def highest_published_scope_rank(db: Session, runtime_id: str) -> int:
    """Runtime 当前已发布模板的最高层级（0 global / 1 group / 2 runtime）。"""
    buckets = runtime_scope_templates(db, runtime_id)
    rank = 0
    for scope_type in ("global", "runtime_group", "runtime"):
        if any(_latest_published(db, template) for template in buckets[scope_type]):
            rank = _SCOPE_RANK[scope_type]
    return rank


#: 挂载技能含 privileged（或含脚本）但发布请求未确认时的错误码（02 §5.3 第 4 点）。
SKILL_PRIVILEGED_ACK_REQUIRED = "SKILL_PRIVILEGED_ACK_REQUIRED"


def privileged_ack_digest(skills: Any) -> str:
    """把「本次发布实际解析到的 privileged 技能集」固化成一枚可复核的摘要。

    ack 只记 Console 列（``fa_config_versions.privileged_ack_sha256``），不进线协议
    （ADR-002）。摘要覆盖 ``skill_id / version_id / manifest_sha256``：任一技能换版本、
    换实现或增删 privileged 技能都会改变摘要，因此「确认过的是这一份技能集」可审计。
    """
    lines = sorted(
        f"{item.get('skill_id')}\0{item.get('version_id')}\0{item.get('manifest_sha256')}"
        for item in skills
    )
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def record_skill_snapshots(
    db: Session,
    *,
    version: ConfigVersion,
    skills: tuple[dict[str, Any], ...] | list[dict[str, Any]],
    resolved_at: str | None = None,
) -> int:
    """写 ``fa_config_skill_snapshots``：每个被解析技能一行（02 §5.3 第 5 点）。

    快照就是「这版配置用了哪版技能」的权威来源（usages / 审计 / 回滚判断）；配置版本
    不可变，因此同一 ``(config_version_id, skill_id)`` 只写一次（``merge`` 幂等防御）。
    """
    stamp = str(resolved_at or utc_now())
    for item in skills:
        db.merge(
            ConfigSkillSnapshot(
                config_version_id=version.id,
                skill_id=str(item["skill_id"]),
                skill_version_id=str(item["version_id"]),
                manifest_sha256=str(item["manifest_sha256"]),
                resolved_at=str(item.get("resolved_at") or stamp),
            )
        )
    db.flush()
    return len(skills)


def publish_version(
    db: Session,
    *,
    version_id: str,
    publisher_id: str,
    enforce_canary_guard: bool = True,
    acknowledge_privileged_skills: bool = False,
) -> tuple[ConfigVersion, list[str]]:
    """发布已校验版本，并把 desired 指向该版本的 Runtime 收敛标记为 pending。

    返回 (版本, 受影响的 runtime_id 列表)。实际下发由 WSS/Operation 通道完成（M2）。

    人类指令 t_e8b3677c 第 2 点：**发布时**把 ``body.profile`` 的引用解析成该 profile 下
    **已发布**的 SOUL/AGENTS/Skills 内联内容（manifest 记 path+sha256+version）并写回
    版本 body。内联天然落在版本快照里，因此「配置回滚 → profile 一起回滚」不需要额外机制。

    MAJOR-N1 语义（R2 复审，择一落地）：**活跃灰度期间拒绝向灰度成员发布另一个版本**
    （409 ``CANARY_ACTIVE_FOR_GROUP``，``details`` 带 canary_id / group_id / 冲突成员），
    要求先推进完成或 ``abort`` 灰度。理由见 ``canary_service.guard_publish_targets``：
    灰度按成员门控，放行发布只会让成员 desired 与灰度目标分叉（灰度失去保护意义，
    ``advance`` 还会空等到 ``MEMBER_APPLY_TIMEOUT``）。判定在**任何写操作之前**完成，
    被拒的发布不会把版本改成 published，也不会改任何 Runtime 的 desired。

    ``enforce_canary_guard=False`` 仅用于系统引导（公司默认模板懒初始化）：那不是运维
    发布动作，且下发面仍由控制面批次门控收敛。

    v1.1 W2-2（02 §5.3）：发布是技能解析的**唯一写点** ——

    - ``body.profile`` 的挂载技能由 ``skill_binding_service`` 解析并内联（线协议零变更）；
    - 解析到的每个技能写一行 ``fa_config_skill_snapshots``；
    - 本次解析含 ``privileged`` 技能（风险级别为 privileged 或版本含脚本）时，必须由
      调用方显式 ``acknowledge_privileged_skills=True``，否则 409
      ``SKILL_PRIVILEGED_ACK_REQUIRED``（在任何写操作之前拒绝）；确认后 ack 记在
      Console 列（发布人 / 时间 / 技能集摘要），不进线协议。
    """
    version = db.get(ConfigVersion, version_id)
    if version is None:
        raise ApiError(404, "VERSION_NOT_FOUND", "配置版本不存在")
    if version.status != "validated":
        raise ApiError(409, "VERSION_NOT_VALIDATED", "只有已验证版本可以发布")
    # R6-P3-3（第二道门）：早期已 validated 的存量版本可能带着越界预算通过旧校验，
    # 发布前再判一次，且**在任何写操作之前**拒绝（与灰度/privileged ack 门禁同一口径）。
    ceiling_issues = mode_ceiling_issues(json.loads(version.body_json))
    if ceiling_issues:
        raise ApiError(
            409,
            MODE_CEILING_EXCEEDED,
            ceiling_issues[0].message,
            details={
                "version_id": version.id,
                "issues": [
                    {"code": issue.code, "message": issue.message, "details": issue.details}
                    for issue in ceiling_issues
                ],
            },
        )
    # MAJOR-N1：先算「本次发布会影响谁」（模板范围 + 三级继承优先级），再判灰度冲突。
    targets = _publish_targets(db, version)
    # 锁序（v1.2 W4-R2-FIX-BE7）：本事务会写 A（回执账本）/ V（status）/ R（desired），
    # flush 发射顺序是 A→V→R，与回执的 R→A/V 反向 ⇒ 两边成环（P4/P9/P10/P11 探针）。
    # 修复：**写任何 A/V 之前**先按 runtime_id 升序取完全部目标 R 行**写锁**（条件
    # UPDATE，不是 ``SELECT ... FOR UPDATE``）—— 全仓统一不变量「写 A/V/N 之前先持 R
    # 写锁」。普通 UPDATE 取的是 ``FOR NO KEY UPDATE``，与子表外键检查的
    # ``FOR KEY SHARE`` 兼容，所以多 R 排序不再像 FOR UPDATE 那样与批量插子行成环。
    revocation_guard.guard_runtime_rows(db, [runtime.id for runtime in targets])
    if enforce_canary_guard:
        from console.services import canary_service  # 延迟导入：canary_service → config_service
        canary_service.guard_publish_targets(
            db, [runtime.id for runtime in targets], target_version_id=version.id
        )
    body = json.loads(version.body_json)
    resolution = profile_inline_service.resolve_inline_for_publish(db, body)
    # privileged ack 门禁：在任何写操作（status / desired / 快照）之前拒绝，
    # 被拒的发布不会留下半成品状态（与灰度门禁同一口径）。
    privileged = resolution.privileged_skills
    if privileged and not acknowledge_privileged_skills:
        raise ApiError(
            409,
            SKILL_PRIVILEGED_ACK_REQUIRED,
            "本配置挂载了 privileged 技能（风险级别 privileged 或含脚本），"
            "发布前必须显式确认；请带 acknowledge_privileged_skills=true 重新发布",
            details={
                "version_id": version.id,
                "skills": [
                    {
                        "skill_id": item["skill_id"],
                        "slug": item["slug"],
                        "version": item["version"],
                        "version_id": item["version_id"],
                        "risk_level": item["risk_level"],
                    }
                    for item in privileged
                ],
            },
        )
    inlined = resolution.body
    # t_f9c88ee8：发布落库前再归一一次（存量版本/边缘写入的字符串也不会进线上配置）
    inlined, _unit_errors = normalize_token_units(inlined)
    if inlined != body:
        # 落库的是「真正会下发的 body」：sha256/etag 同步刷新，Runtime 回传的校验值才对得上。
        outcome = validate_config_body(inlined)
        if not outcome.valid:
            raise ApiError(
                400,
                "CONFIG_INVALID",
                "Profile 内联后配置 body 校验失败",
                details={"errors": outcome.errors[:20]},
            )
        version.body_json = canonical_json(inlined)
        version.body_sha256 = body_sha256(inlined)
    # RT-001 / MAJOR-1：发布即推进 affected Runtime 的 desired 指针，**下发通道**必须与
    # 启动期同一校验口径。这里给发布前每个受影响 Runtime 记一份「有效配置错误」快照，
    # 发布后再复核：「本次发布是否让它新增了校验错误」→ 是则整笔发布拒绝（缺 provider
    # 这类关键字段的层绝不能让 desired 变成会被 Runtime 静默回落 env 的配置）。
    # 用「新增错误」而不是「是否有错误」，是为了不误伤三级继承里合法的增量层（低层
    # 已经不合法的历史数据不会阻止无关模板发布）。
    template_pre = db.get(ConfigTemplate, version.template_id)
    baseline_errors: dict[str, set[str]] = {}
    if template_pre is not None:
        pre_scope = (template_pre.scope_type, template_pre.scope_id)
        for runtime in db.scalars(select(Runtime)).all():
            if not _template_applies(db, runtime.id, pre_scope):
                continue
            baseline_errors[runtime.id] = set(validate_effective_config(db, runtime.id).errors)
    version.status = "published"
    version.published_at = utc_now()
    db.add(version)

    affected: list[str] = []
    for runtime in targets:
        runtime.desired_version_id = version.id
        runtime.updated_at = utc_now()
        db.add(runtime)
        assignment = ensure_assignment(db, runtime.id)
        assignment.desired_version_id = version.id
        if runtime.applied_version_id != version.id:
            assignment.reconcile_status = "pending"
        assignment.last_error_code = None
        # MAJOR-1（AUD-005）：新版本发布 = 新期望，失败账本重置（否则旧版本的失败
        # 次数会把修复版直接判成「重试耗尽」而不再下发）。targets 已含三级继承优先级。
        reset_apply_attempts(assignment)
        assignment.updated_at = utc_now()
        db.add(assignment)
        affected.append(runtime.id)
    db.flush()
    # 发布后复核：本次发布是否让某个受影响 Runtime 的有效配置**新增**校验错误。
    introduced: dict[str, list[str]] = {}
    for runtime_id in affected:
        new_errors = sorted(
            set(validate_effective_config(db, runtime_id).errors)
            - baseline_errors.get(runtime_id, set())
        )
        if new_errors:
            introduced[runtime_id] = new_errors[:10]
    if introduced:
        first_runtime, first_errors = next(iter(introduced.items()))
        raise ApiError(
            400,
            "CONFIG_INVALID",
            f"该版本发布后有效配置新增校验错误（Runtime {first_runtime}）: "
            + "; ".join(first_errors[:5]),
            details={"runtimes": introduced},
        )
    # v1.1 W2-2：解析结果固化（每技能一行快照）+ privileged ack 记录。两者都只在
    # Console 侧（线协议零变更，ADR-002）；此后技能升级/下架不回溯本配置版本。
    if resolution.skills:
        record_skill_snapshots(
            db,
            version=version,
            skills=resolution.skills,
            resolved_at=resolution.resolved_at,
        )
    if privileged:
        version.privileged_ack_by = publisher_id
        version.privileged_ack_at = utc_now()
        version.privileged_ack_sha256 = privileged_ack_digest(privileged)
        db.add(version)
        db.flush()
    return version, affected


def publish_delivery(
    db: Session, version: ConfigVersion, affected: list[str]
) -> dict[str, Any]:
    """本次发布的**下发口径**（v1.3 B3）：灰度收敛 vs 直发。

    ``affected`` 是 ``publish_version`` 把 desired 扇出的 Runtime 集合，**不等于**
    实际下发面：活跃灰度期间控制面按 ``canary_service.dispatch_confinement`` 把下发收敛到
    「试点 + 已确认批次」，未确认成员要等 ``advance``。所以同一份 affected 在灰度场景
    下不能对外说「影响 N 个 Runtime」（v1.2.1 验收观察项 B3：分组发布走灰度时
    「影响 0 个 Runtime」被误读成「什么都没发生」）。

    **按目标 Runtime 逐台判定，不按版本级查活跃灰度**（v1.3 审查 R1 MINOR-4）：
    ``dispatch_confinement`` 是控制面下发的唯一收敛表（成员 ∈ 已确认批次才放行）。
    只按 ``config_version_id`` 查活跃灰度会把**别的组**的灰度算进来 —— A 组对 v2 有活跃
    灰度、对 **B 组**直发 v2 时，B 组既不是灰度成员、也不受批次门控，却会被误标
    「已确认下发 0 个 / 待灰度批次下发」（零状态影响，但文案把「已下发」说成「待下发」）。
    逐台判定后：灰度成员且未确认 → 待灰度下发；其余 → 直发。

    返回机器可读口径 + 后端同源文案（前端不再自己数 ``affected_runtime_ids.length``）：
    ``mode=direct``（无目标被灰度门控）/ ``mode=canary``（至少一台待灰度推进）。
    """
    from console.services import canary_service

    written = list(dict.fromkeys(affected))
    targets = set(written)
    pending: set[str] = set()
    canary_confirmed: set[str] = set()
    canary_ids: list[str] = []
    canary_statuses: set[str] = set()
    for entry in canary_service.dispatch_confinement(db):
        members = set(entry["members"]) & targets
        if not members:
            continue
        allowed = set(entry["allowed"]) & members
        blocked = members - allowed
        canary_confirmed |= allowed
        if not blocked:
            continue
        pending |= blocked
        canary_ids.append(entry["canary_id"])
        canary_statuses.add(entry["status"])
    approved = len(targets - pending)
    if not pending:
        return {
            "mode": "direct",
            "canary_ids": [],
            "canary_statuses": [],
            "confirmed_runtime_count": approved,
            "pending_runtime_count": 0,
            "summary": f"发布成功，影响 {approved} 个 Runtime",
        }
    direct = targets - pending - canary_confirmed
    tail = (
        f"其余 {len(pending)} 个待灰度批次下发（不是未生效，是等灰度推进）"
    )
    if not direct:
        head = (
            f"发布成功，该配置走灰度下发：已确认下发 {len(canary_confirmed)} 个 Runtime，"
        )
    else:
        head = (
            f"发布成功，影响 {approved} 个 Runtime（直发 {len(direct)} 个 / "
            f"灰度已确认 {len(canary_confirmed)} 个）；"
        )
    return {
        "mode": "canary",
        "canary_ids": sorted(set(canary_ids)),
        "canary_statuses": sorted(canary_statuses),
        "confirmed_runtime_count": approved,
        "pending_runtime_count": len(pending),
        "summary": head + tail,
    }


def _publish_targets(db: Session, version: ConfigVersion) -> list[Runtime]:
    """本次发布会把 desired 指向该版本的 Runtime 集合（发布影响面）。

    口径与下发面一致：模板范围命中，且没有更高层级模板已发布（三级继承优先级）。
    与 profile 内联无关（只看模板身份与已发布层级），因此可在标记 published 之前算。
    """
    template = db.get(ConfigTemplate, version.template_id)
    if template is None:
        return []
    scope = (template.scope_type, template.scope_id)
    publish_rank = _SCOPE_RANK.get(template.scope_type, 0)
    targets: list[Runtime] = []
    for runtime in db.scalars(select(Runtime)).all():
        if not _template_applies(db, runtime.id, scope):
            continue
        # 更高层级的模板已发布时，低层发布不覆盖其 desired（三级继承优先级）
        if highest_published_scope_rank(db, runtime.id) > publish_rank:
            continue
        targets.append(runtime)
    return targets


def _template_applies(db: Session, runtime_id: str, scope: tuple[str, str]) -> bool:
    if scope[0] == "global":
        return True
    if scope[0] == SCOPE_RUNTIME:
        return runtime_id == scope[1]
    if scope[0] == SCOPE_RUNTIME_GROUP:
        from console.db.models import RuntimeGroupMember

        return (
            db.scalar(
                select(RuntimeGroupMember.group_id).where(
                    RuntimeGroupMember.runtime_id == runtime_id,
                    RuntimeGroupMember.group_id == scope[1],
                )
            )
            is not None
        )
    return False


def diff_versions(db: Session, left_id: str, right_id: str) -> dict[str, Any]:
    left, right = db.get(ConfigVersion, left_id), db.get(ConfigVersion, right_id)
    if left is None or right is None:
        raise ApiError(404, "VERSION_NOT_FOUND", "配置版本不存在")
    return {"left": left.id, "right": right.id, "changes": _flat_diff(
        json.loads(left.body_json), json.loads(right.body_json)
    )}


def _flat_diff(left: Any, right: Any, prefix: str = "") -> dict[str, Any]:
    changes: dict[str, Any] = {}
    if isinstance(left, dict) and isinstance(right, dict):
        for key in sorted(set(left) | set(right)):
            path = f"{prefix}.{key}" if prefix else key
            if key not in left:
                changes[path] = {"before": None, "after": right[key]}
            elif key not in right:
                changes[path] = {"before": left[key], "after": None}
            elif left[key] != right[key]:
                changes.update(_flat_diff(left[key], right[key], path))
        return changes
    if left != right:
        changes[prefix or "<root>"] = {"before": left, "after": right}
    return changes


def version_payload(version: ConfigVersion, *, include_body: bool = True) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": version.id,
        "template_id": version.template_id,
        "version_no": version.version_no,
        "status": version_lifecycle(version),
        "schema_version": version.schema_version,
        "body_sha256": version.body_sha256,
        # M-08：etag == body_sha256（内容变则变），配合 If-Match 防丢失更新。
        "etag": version.body_sha256,
        "change_summary": version.change_summary,
        "created_by": version.created_by,
        "created_at": version.created_at,
        "published_at": version.published_at,
        "apply_status": version.apply_status or "",
        "applied_at": version.applied_at,
        "rolled_back_at": version.rolled_back_at,
    }
    if include_body:
        payload["body"] = json.loads(version.body_json)
    return payload


# ---------------------------------------------------------------------------
# M2：三级继承 / 生命周期 / 对账 / 回滚
# ---------------------------------------------------------------------------

#: 版本生命周期（需求 §7.6）：draft → validated → published → applying → applied/failed
#: → rolled_back。基线 status CHECK 只覆盖前三个，发布后的状态落在 apply_status。
#: v1.3（方案甲）追加退役出口：**已进入发布链的版本**（published/applying/applied/
#: failed/rolled_back）→ ``retired``，由 ``retire_version`` 在守卫通过后驱动；``retired``
#: 是终态（不可再发布/应用），也是 D10 的可删态。
VERSION_LIFECYCLE_TRANSITIONS: dict[str, set[str]] = {
    "draft": {"validated"},
    "validated": {"published"},
    "published": {"applying", "retired"},
    "applying": {"applied", "failed", "retired"},
    "applied": {"rolled_back", "retired"},
    "failed": {"rolled_back", "applying", "retired"},
    "rolled_back": {"applying", "retired"},
    "retired": set(),
}


def version_lifecycle(version: ConfigVersion) -> str:
    """返回对外统一的生命周期状态。"""
    if version.status == "published" and version.apply_status:
        return version.apply_status
    return version.status


def transition_version(version: ConfigVersion, target: str) -> None:
    current = version_lifecycle(version)
    allowed = VERSION_LIFECYCLE_TRANSITIONS.get(current, set())
    if target not in allowed:
        raise ApiError(
            409,
            "VERSION_STATE_INVALID",
            f"配置版本状态不允许 {current} → {target}",
        )
    if target in {"draft", "validated", "published", "retired"}:
        version.status = target
    else:
        version.apply_status = target
    now = utc_now()
    if target == "applied":
        version.applied_at = now
    if target == "rolled_back":
        version.rolled_back_at = now


# ---------------------------------------------------------------------------
# v1.1.2 D10：配置版本删除（可删态 + 保护态）
# ---------------------------------------------------------------------------
#: 可删的版本状态：还没进入发布/下发链的版本（``retired`` 是「已退役归档」态）。
VERSION_DELETEABLE_STATUSES = frozenset({"draft", "validated", "retired"})
#: 发布链生命周期：已发布 / 应用中 / 已应用 —— 版本是审计与回滚锚点，不可删除。
VERSION_DELETE_PROTECTED_LIFECYCLES = frozenset({"published", "applying", "applied"})


def version_snapshot(version: ConfigVersion) -> dict[str, Any]:
    """审计用摘要（不含 body 明文，只留 sha256）。"""
    return {
        "version_id": version.id,
        "template_id": version.template_id,
        "version_no": version.version_no,
        "status": version_lifecycle(version),
        "apply_status": version.apply_status or "",
        "body_sha256": version.body_sha256,
    }


def version_delete_blockers(db: Session, version: ConfigVersion) -> list[dict[str, Any]]:
    """可删性判定 —— 删除端点的**唯一权威**（错误 ``details`` 与前端「不可删」提示同源）。

    可删（v1.1.2 D10）：``draft`` / ``validated`` / ``retired`` —— 还没进入发布/下发链。

    逐项保护（每条 blocker 都带 ``code`` + 人话 + ``guidance`` 指引）：

    - ``published`` / ``applying`` / ``applied``（含 ``rolled_back`` 等 published 派生态）：
      版本仍是下发/回滚锚点 —— **v1.3 方案甲**解除的是「凡发布过就永远删不掉」：先
      ``retire_version`` 停用（守卫通过后状态转 ``retired``），再走本端点物理删除；
    - **活跃灰度**（pending/pilot_applied/expanding）的目标版本：灰度推进还要用它；
    - **被 Runtime / 配置分配记录引用**（desired / applied / last_good）：删掉会把引用
      置空（外键 SET NULL），等于悄悄丢掉下发目标或回滚锚点；
    - ~~被任何灰度记录引用（含已 stopped/succeeded）~~ —— **v1.3 方案甲解除**：历史灰度
      是终态审计流水，保留记录（``config_version_id`` 由外键 SET NULL 置空 +
      ``config_version_no`` 快照留痕），不再因此锁死版本实体。
    """
    blockers: list[dict[str, Any]] = []
    lifecycle = version_lifecycle(version)
    if (
        version.status not in VERSION_DELETEABLE_STATUSES
        or lifecycle in VERSION_DELETE_PROTECTED_LIFECYCLES
    ):
        blockers.append({
            "code": "VERSION_STATUS_PROTECTED",
            "status": lifecycle,
            "message": (
                f"版本当前状态为 {lifecycle}，已进入发布/下发链，不能直接删除"
                "（审计与回滚依赖该版本）"
            ),
            "guidance": "先退役（POST /config-versions/{id}/retire）停用该版本，再删除",
        })
    for blocker in (
        _version_active_canary_blocker(db, version),
        _version_runtime_reference_blocker(db, version),
    ):
        if blocker is not None:
            blockers.append(blocker)
    return blockers


def _version_runtime_reference_blocker(
    db: Session, version: ConfigVersion
) -> dict[str, Any] | None:
    """仍被 Runtime / 配置分配记录的 desired/applied/**last_good** 引用 → 一条 blocker。

    last_good 是**回滚锚点**，与 desired/applied 同权保护（方案甲明确：退役/删除可以
    解除「版本实体不可删」，但不松动回滚锚点）。
    """
    referenced = db.scalars(
        select(Runtime.id).where(
            or_(
                Runtime.desired_version_id == version.id,
                Runtime.applied_version_id == version.id,
                Runtime.last_good_version_id == version.id,
            )
        )
    ).all()
    assignment_refs = db.scalars(
        select(ConfigAssignment.runtime_id).where(
            or_(
                ConfigAssignment.desired_version_id == version.id,
                ConfigAssignment.applied_version_id == version.id,
                ConfigAssignment.last_good_version_id == version.id,
            )
        )
    ).all()
    runtime_ids = sorted({*referenced, *assignment_refs})
    if not runtime_ids:
        return None
    return {
        "code": "RUNTIME_REFERENCED",
        "runtime_ids": runtime_ids[:20],
        "runtime_count": len(runtime_ids),
        "message": "该版本仍被 Runtime 的 desired/applied/last_good 引用",
        "guidance": "先把这些 Runtime 切到其他版本（发布/回滚）并确认应用完成，再继续",
    }


def _version_active_canary_blocker(
    db: Session, version: ConfigVersion
) -> dict[str, Any] | None:
    """活跃灰度（pending/pilot_applied/expanding）以它为目标 → 一条 blocker。

    **历史灰度（终态）不再产生 blocker**（方案甲 A3）：终态流水保留审计记录，但不再
    锁死版本实体 —— 版本删除时外键 ``ON DELETE SET NULL`` 把历史行的
    ``config_version_id`` 置空，``config_version_no`` 快照仍留下「当时灰度的是第几版」。
    """
    # 延迟导入避免 canary_service → config_service 循环
    from console.db.models import CanaryRelease
    from console.services.canary_service import ACTIVE_CANARY_STATUSES

    active = [
        canary
        for canary in db.scalars(
            select(CanaryRelease).where(CanaryRelease.config_version_id == version.id)
        ).all()
        if canary.status in ACTIVE_CANARY_STATUSES
    ]
    if not active:
        return None
    return {
        "code": "CANARY_ACTIVE",
        "canary_ids": [canary.id for canary in active][:20],
        "canary_statuses": sorted({canary.status for canary in active}),
        "message": "该版本是活跃灰度的目标版本",
        "guidance": "先在灰度页推进完成或取消该灰度，再继续",
    }


def _reload_version(db: Session, version_id: str) -> ConfigVersion | None:
    """锁下重读版本行（``populate_existing`` 丢弃身份映射里可能陈旧的列）。"""
    return db.execute(
        select(ConfigVersion)
        .where(ConfigVersion.id == version_id)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()


def _lock_config_version(
    db: Session, version_id: str, *, status: str
) -> ConfigVersion | None:
    """**版本行写锁**（条件 UPDATE 触锁 ⇒ ``FOR NO KEY UPDATE``）+ 锁下重读。

    与 ``revocation_guard`` 同一原语，理由相同（v1.2 W4-R2-FIX-BE7 结构消环）：普通
    ``UPDATE`` 取的 ``FOR NO KEY UPDATE`` 与子表外键检查的 ``FOR KEY SHARE`` **兼容**，
    所以「给版本行加写锁」不会与「批量插引用子行」互为等待边；``SELECT ... FOR UPDATE``
    会（全仓结构性门禁禁止，见 ``test_no_select_for_update_in_console``）。

    锁序：本函数只在 ``retire_version`` 用，持锁事务**不取任何 Runtime 行锁**（守卫是只读
    SELECT，不加锁），因此不引入「R ↔ V」的新环。``rowcount == 0`` ⇒ 行不存在或
    ``status`` 不匹配（返回 ``None``，调用方按 404 / 409 区分）。
    """
    result = db.execute(
        update(ConfigVersion)
        .where(ConfigVersion.id == version_id, ConfigVersion.status == status)
        .values(status=ConfigVersion.status)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount == 0:
        return None
    return _reload_version(db, version_id)


#: 「版本下发闸」的记忆键（``Session.info``）——值为 ``(事务对象, set[version_id])``。
#: 键是**事务生命周期**：提交/回滚后 ``SessionTransaction`` 换代，记忆随之作废。
_DESIRED_VERSION_GATES = "_config_version_desired_gates"


def _desired_gate_memo(db: Session) -> tuple[SessionTransaction, set[str]] | None:
    """取**当前事务**（最内层，含 savepoint）的闸记忆；未开事务时返回 ``None``。

    记忆键必须是事务实例而不是「Session 上的一把平铺 set」：``Session.info`` 与
    Session 同寿命，``commit()/rollback()`` 都不清空；一旦同一 Session 跨事务复用
    且调用方持有陈旧 ``ConfigVersion`` 对象（``expire_on_commit=False``），平铺记忆
    会让人命中身份映射里旧的 ``status='published'`` 而**跳过版本行锁**（v1.3 审查 R2
    MINOR-5）。改用最内层事务对象做键后：

    - 事务一提交/回滚，事务对象换代 ⇒ 旧记忆作废，下次必然重新取锁判定；
    - savepoint 回滚会释放其内新取的行锁 ⇒ 最内层事务换代，同样作废记忆；
    - 未开事务时手上不可能有行锁 ⇒ 返回 ``None``，调用方不得复用记忆。
    """

    transaction = db.get_nested_transaction() or db.get_transaction()
    if transaction is None:
        return None
    memo = db.info.get(_DESIRED_VERSION_GATES)
    if isinstance(memo, tuple) and len(memo) == 2 and memo[0] is transaction:
        return transaction, memo[1]
    gated: set[str] = set()
    db.info[_DESIRED_VERSION_GATES] = (transaction, gated)
    return transaction, gated


def _gate_desired_version(db: Session, version_id: str) -> ConfigVersion | None:
    """下发前的**版本状态闸**（条件 UPDATE 触锁 ⇒ ``FOR NO KEY UPDATE``）。

    ``set_desired`` 只写 Runtime / 分配记录，**不写版本行**，所以「先读 ``version.status``
    再写 desired」是 check-then-act：退役守卫读完引用、提交之前，一次并发下发可以把
    ``desired`` 指回刚退役的版本（v1.3 审查 R1 MINOR-3，退役侧哨兵因此与这里配对使用）。

    这条 ``UPDATE ... SET status = status WHERE id=? AND status='published'`` 让
    **下发与退役在同一条版本行锁上串行**：

    - 退役先提交 ⇒ ``rowcount == 0``（状态已不是 published）→ 409 ``VERSION_NOT_PUBLISHED``，
      零写入（异常在任何赋值之前抛出，事务回滚）；
    - 下发先持有锁 ⇒ 退役的条件 UPDATE 等待本事务提交，待续后**锁下重读**引用即可看见
      这次下发 → 409 ``VERSION_RETIRE_PROTECTED``。

    同一**事务**里对同一版本的多次下发（``publish_version`` 扇出 N 台）只取一次锁
    （:func:`_desired_gate_memo`，按事务实例记忆），不放大锁足迹；**跨事务不复用记忆**。
    """

    memo = _desired_gate_memo(db)
    gated = memo[1] if memo is not None else None
    if gated is not None and version_id in gated:
        return db.get(ConfigVersion, version_id)
    result = db.execute(
        update(ConfigVersion)
        .where(ConfigVersion.id == version_id, ConfigVersion.status == "published")
        .values(status=ConfigVersion.status)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount == 0:
        return _reload_version(db, version_id)
    if gated is None:  # 本条 UPDATE 之前未开事务 ⇒ 现在 autobegin 了，补挂记忆
        memo = _desired_gate_memo(db)
        gated = memo[1] if memo is not None else None
    if gated is not None:
        gated.add(version_id)
    return _reload_version(db, version_id)


def version_retire_blockers(db: Session, version: ConfigVersion) -> list[dict[str, Any]]:
    """可退役判定 —— 退役端点的**唯一权威**（错误 ``details`` 与前端置灰原因同源）。

    可退役（v1.3 方案甲）：``published`` / ``applying`` / ``applied`` / ``failed`` /
    ``rolled_back``（状态门槛由 :data:`VERSION_LIFECYCLE_TRANSITIONS` 兜住，不在这里
    重复判）。逐项保护（每条 blocker 带 ``code`` + 人话 + ``guidance``）：

    - **被 Runtime / 配置分配记录引用**（desired / applied / **last_good**）：退役是
      「停用并归档」的前置动作，还挂在设备上的版本退役会让 desired/回滚目标悬空；
    - **活跃灰度**（pending/pilot_applied/expanding）的目标版本：灰度推进还要用它。

    历史灰度（终态）**不阻塞**（方案甲：流水保留审计，不锁死实体）。与 D10 删除保护
    同源风格：同样的 ``code`` 集合 + 逐条 ``guidance``，前端一套置灰逻辑两处复用。
    """
    blockers: list[dict[str, Any]] = []
    for blocker in (
        _version_runtime_reference_blocker(db, version),
        _version_active_canary_blocker(db, version),
    ):
        if blocker is not None:
            blockers.append(blocker)
    return blockers


def retire_version(db: Session, version_id: str) -> dict[str, Any]:
    """把**已停用**的已发布版本转为 ``retired``（v1.3 方案甲 A1/A2）。

    返回退役前的审计摘要（路由据此写 ``config.version.retire``：``before`` = 摘要，
    ``after`` = 显式「不再生效」）。状态门槛走 :func:`transition_version`：``draft`` /
    ``validated`` 从未进入发布链（直接删即可），``retired`` 已退役（重复退役 = 409
    ``VERSION_STATE_INVALID``，不静默成功 —— 否则审计里会出现两次退役痕迹）。

    **守卫与写入原子化**（v1.3 审查 R1 MINOR-3）：首行先对版本行取**写锁**（条件 UPDATE
    ⇒ ``FOR NO KEY UPDATE``，状态门槛与取锁是同一条语句），**锁下重读**引用/活跃灰度，
    再写 ``status``。因此「守卫读完引用 → 别人下发 → 提交退役」的 TOCTOU 窗口不存在：

    - 并发下发已提交 ⇒ 锁下重读必然看见该引用 → 409 ``VERSION_RETIRE_PROTECTED``；
    - 并发下发尚未提交/刚提交 ⇒ ``set_desired`` 的版本闸与本锁互斥，它要么在本事务
      提交后看到 ``retired`` 而 409 ``VERSION_NOT_PUBLISHED``，要么先提交而被本守卫看见。

    守卫只读（``SELECT`` 不加锁）+ 本路径不取 Runtime 行锁 ⇒ 不新增锁序环
    （R ↔ V 方向仍只有「R 先于 V」这一个方向，见 ``revocation_guard``）。
    """
    version = db.get(ConfigVersion, version_id)
    if version is None:
        raise ApiError(404, "VERSION_NOT_FOUND", "配置版本不存在")
    # 状态门槛 + 版本行写锁（一条语句）：非 ``published`` 行（draft/validated/retired）
    # rowcount=0 ⇒ 下面的 409 与基线口径一致。
    locked = _lock_config_version(db, version_id, status="published")
    if locked is None:
        fresh = _reload_version(db, version_id)
        if fresh is None:
            raise ApiError(404, "VERSION_NOT_FOUND", "配置版本不存在")
        lifecycle = version_lifecycle(fresh)
        raise ApiError(
            409,
            "VERSION_STATE_INVALID",
            f"配置版本状态不允许 {lifecycle} → retired"
            "（只有已进入发布链的版本需要退役；草稿请直接删除）",
            details={"version_id": fresh.id, "status": lifecycle},
        )
    version = locked
    lifecycle = version_lifecycle(version)
    # 锁下重读引用：语句在本事务内新开快照（READ COMMITTED），并发已提交的下发可见。
    blockers = version_retire_blockers(db, version)
    if blockers:
        raise ApiError(
            409,
            "VERSION_RETIRE_PROTECTED",
            f"配置版本 v{version.version_no} 不能退役：{blockers[0]['message']}",
            details={
                "version_id": version.id,
                "template_id": version.template_id,
                "version_no": version.version_no,
                "status": lifecycle,
                "blockers": blockers,
                "guidance": [item["guidance"] for item in blockers],
            },
        )
    snapshot = version_snapshot(version)
    transition_version(version, "retired")
    db.add(version)
    db.flush()
    return snapshot


def delete_version(db: Session, version_id: str) -> dict[str, Any]:
    """删除可删态配置版本；受保护版本 → ``409 VERSION_DELETE_PROTECTED`` + 逐条指引。

    返回删除前的审计摘要（路由据此写 ``config.version.delete`` 审计：``before`` = 摘要，
    ``after`` = 显式「已不存在」）。技能使用面快照（``fa_config_skill_snapshots``）是
    ``ON DELETE CASCADE`` 子表：先显式清理，避免不同方言下的孤儿行。
    """
    version = db.get(ConfigVersion, version_id)
    if version is None:
        raise ApiError(404, "VERSION_NOT_FOUND", "配置版本不存在")
    blockers = version_delete_blockers(db, version)
    if blockers:
        raise ApiError(
            409,
            "VERSION_DELETE_PROTECTED",
            f"配置版本 v{version.version_no} 不能删除：{blockers[0]['message']}",
            details={
                "version_id": version.id,
                "template_id": version.template_id,
                "version_no": version.version_no,
                "status": version_lifecycle(version),
                "blockers": blockers,
                "guidance": [item["guidance"] for item in blockers],
            },
        )
    snapshot = version_snapshot(version)
    db.query(ConfigSkillSnapshot).filter(
        ConfigSkillSnapshot.config_version_id == version.id
    ).delete(synchronize_session=False)
    db.delete(version)
    db.flush()
    return snapshot


def find_assignment(db: Session, runtime_id: str) -> ConfigAssignment | None:
    """只读查找分配记录，**不存在时返回 None 且绝不写库**（GET 路径专用）。

    GET 接口若顺带 INSERT（``ensure_assignment``），会把只读请求变成写请求：
    请求事务已是 DEFERRED 快照，中途升级写锁会直接 ``database is locked``
    （E2E 实测 ``GET /runtimes/{id}/state`` 与 ``GET /drift`` 各触发一次 503）。
    分配记录的创建属于写路径（发布/应用/对账/注册）。
    """
    return db.scalar(
        select(ConfigAssignment).where(ConfigAssignment.runtime_id == runtime_id)
    )


def ensure_assignment(db: Session, runtime_id: str) -> ConfigAssignment:
    assignment = find_assignment(db, runtime_id)
    if assignment is not None:
        return assignment
    runtime = db.get(Runtime, runtime_id)
    if runtime is None:
        raise ApiError(404, "RUNTIME_NOT_FOUND", "Runtime 不存在")
    assignment = ConfigAssignment(
        id=str(uuid.uuid4()),
        runtime_id=runtime_id,
        desired_version_id=runtime.desired_version_id,
        applied_version_id=runtime.applied_version_id,
        last_good_version_id=runtime.last_good_version_id,
        reconcile_status="in_sync" if runtime.desired_version_id == runtime.applied_version_id
        else "pending",
        updated_at=utc_now(),
    )
    db.add(assignment)
    db.flush()
    return assignment


COMPANY_DEFAULT_TEMPLATE_NAME = "company-default"
#: 公司默认模板懒初始化的临界区键（PG advisory lock 的 hashtext 入参；进程内一致即可）。
COMPANY_DEFAULT_LOCK_KEY = "config:company-default:init"


# ---------------------------------------------------------------------------
# 配置应用失败的重试账本（MAJOR-1 / AUD-005 审查 R1）
#
# 背景：AUD-005 让 ``degraded`` 的 Runtime 也能收到配置（自愈）。但设备**明确拒绝
# 应用**（``CONFIG_FAILED``）时，旧实现每 tick 都重推同一版本 —— 无退避、无上限，
# 且每轮写 ``mark_failed`` + ``config.apply.failed`` 审计（append-only）。
# 这里把「失败次数」落到分配记录上（``apply_attempts`` + ``apply_attempts_version_id``），
# 由控制面按指数退避重试，达到上限后停止自动重推并落明确失败态。
# ---------------------------------------------------------------------------

#: 重试耗尽后的错误码前缀（控制台/审计一眼看出「已停止自动重推，需人工介入」）。
APPLY_RETRY_EXHAUSTED_CODE = "APPLY_RETRY_EXHAUSTED"

#: 组件级异常取值（与 ``runtime_service.record_heartbeat`` 同一口径）。
UNHEALTHY_COMPONENT_VALUES = frozenset({"error", "unhealthy", "failed"})


def components_unhealthy(raw: str | None) -> bool:
    """最近一次心跳上报的组件里是否有异常项（解析失败按「无异常」处理）。"""
    try:
        parsed = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return False
    if not isinstance(parsed, dict):
        return False
    return any(str(value) in UNHEALTHY_COMPONENT_VALUES for value in parsed.values())


def apply_attempts_for(
    assignment: "ConfigAssignment | None", version_id: str | None
) -> int:
    """该 ``(runtime, desired_version)`` 已确认的失败次数。

    计数只在 ``apply_attempts_version_id`` 与当前期望版本一致时有效 —— 换了期望版本
    （新修复版 / 回滚）就应重新计数，否则上一版本的失败次数会把新版本直接卡死。
    """
    if assignment is None or not version_id:
        return 0
    if assignment.apply_attempts_version_id != version_id:
        return 0
    return max(0, int(assignment.apply_attempts or 0))


def reset_apply_attempts(assignment: "ConfigAssignment") -> None:
    """期望版本变化 / 应用成功：失败账本归零（新版本发布重置计数）。"""
    assignment.apply_attempts = 0
    assignment.apply_attempts_version_id = None


def apply_retry_max_attempts(settings: Any) -> int:
    return max(1, int(getattr(settings, "control_config_max_apply_attempts", 3) or 3))


def apply_retry_backoff_seconds(attempts: int, settings: Any) -> float:
    """第 ``attempts`` 次失败后的**等待**时长：``base * factor**(n-1)``，封顶。"""
    base = float(getattr(settings, "control_config_retry_base_seconds", 2.0) or 2.0)
    factor = float(getattr(settings, "control_config_retry_backoff_factor", 2.0) or 2.0)
    cap = float(getattr(settings, "control_config_retry_max_seconds", 60.0) or 60.0)
    if attempts <= 0:
        return 0.0
    # 指数上限保护：factor**64 已无意义且可能溢出，先收敛指数再乘。
    exponent = min(int(attempts) - 1, 32)
    return float(min(max(base, 0.0) * (max(factor, 1.0) ** exponent), max(cap, base)))


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def apply_retry_skip(
    assignment: "ConfigAssignment",
    version_id: str,
    settings: Any,
    *,
    now: datetime | None = None,
) -> tuple[bool, str]:
    """本轮是否**跳过**下发，返回 ``(skip, reason)``。

    - ``retry_exhausted``：同一期望版本已失败到上限 → 停止自动重推（明确失败态）；
    - ``retry_backoff``：仍在指数退避窗口内 → 等窗口过期再推；
    - ``("" )``：可以下发。
    """
    attempts = apply_attempts_for(assignment, version_id)
    if attempts <= 0:
        return False, ""
    if attempts >= apply_retry_max_attempts(settings):
        return True, "retry_exhausted"
    last = _parse_iso(assignment.last_reconciled_at)
    if last is None:
        return False, ""
    delay = apply_retry_backoff_seconds(attempts, settings)
    current = now or datetime.now(timezone.utc)
    if current < last + timedelta(seconds=delay):
        return True, "retry_backoff"
    return False, ""


def mark_apply_retry_exhausted(
    db: Session,
    runtime_id: str,
    version_id: str,
    *,
    error_code: str,
    attempts: int,
    max_attempts: int,
) -> ConfigAssignment:
    """重试耗尽：把失败原因显式标成「已停止自动重推」，并保持 ``failed`` 态。

    不引入新的 ``reconcile_status`` 取值（CHECK 约束只有 in_sync/pending/applying/
    drift/failed/unknown）：``failed`` 本身就是明确的失败态，这里只让 ``last_error_code``
    带上「自动重推已放弃」的语义，控制台/审计无需再猜「为什么它不动了」。
    """
    assignment = ensure_assignment(db, runtime_id)
    now = utc_now()
    assignment.apply_attempts = attempts
    assignment.apply_attempts_version_id = version_id
    assignment.reconcile_status = "failed"
    assignment.last_error_code = (
        f"{APPLY_RETRY_EXHAUSTED_CODE}({error_code})"
    )[:64]
    assignment.last_reconciled_at = now
    assignment.updated_at = now
    db.add(assignment)
    db.flush()
    return assignment



def _global_template(db: Session) -> ConfigTemplate | None:
    """公司默认模板（``scope_type='global'``）；不存在返回 None，绝不写库。"""
    return db.scalar(select(ConfigTemplate).where(ConfigTemplate.scope_type == "global"))


def _create_company_default(db: Session) -> ConfigVersion | None:
    """在**已持写闸**的会话里创建公司默认模板 + 首个已发布版本。"""
    template = create_template(
        db,
        name=COMPANY_DEFAULT_TEMPLATE_NAME,
        scope_type="global",
        scope_id="",
        body=default_runtime_config(),
        created_by=None,
    )
    version = create_version(
        db,
        template_id=template.id,
        body=default_runtime_config(),
        change_summary="公司默认配置（自动初始化）",
        created_by=None,
    )
    validate_version(db, version.id)
    # 系统引导不是运维发布动作：不受灰度门禁阻塞（下发面仍由批次门控收敛）。
    publish_version(db, version_id=version.id, publisher_id="system",
                    enforce_canary_guard=False)
    return version


def _ensure_company_default_locked(db: Session) -> ConfigVersion | None:
    """在**独立短写事务**里懒初始化：``BEGIN IMMEDIATE`` 之后先复查再创建。

    写锁（进程内写闸 + SQLite ``BEGIN IMMEDIATE``）把「检查 → 创建」变成临界区：
    第二个并发首访者拿到锁时第一份已经提交，复查命中，直接空返回——幂等由
    **锁内复查**保证，而不是「查过一次、大概不会有人跟我抢」。

    必须用独立会话：调用方是 GET 的只读会话（``BEGIN DEFERRED``），在它里面补写会
    中途升级写锁（``database is locked``），也会触发「只读请求写库」护栏告警。
    """
    writer = create_session_factory(db.get_bind())()
    try:
        begin_immediate(writer)
        if _global_template(writer) is not None:
            writer.rollback()
            return None
        try:
            version = _create_company_default(writer)
        except IntegrityError:
            # 兜底：跨进程（多实例同库）或写锁被绕过时唯一约束仍会撞上。
            # 配置链（模板 + 版本 + 发布）是同一事务，回滚后库仍是首访状态，
            # 由胜者补齐；这里只负责不把并发首访变成 500。
            writer.rollback()
            logger.warning(
                "company-default lazy init lost the race; existing template reused"
            )
            return None
        writer.commit()
        return version
    except BaseException:
        writer.rollback()
        raise
    finally:
        writer.close()


def ensure_company_default(db: Session) -> ConfigVersion | None:
    """公司默认配置：首次使用时创建并发布一个 global 模板版本（CFG-001）。

    **并发安全（DEF-017 B-1）**：新库首次打开 Runtime「配置」tab 时，前端并发发出
    ``config:diff`` 与 ``config:effective``，两条 GET 都走 ``runtime_layers`` 的懒初始化。
    旧实现「先查后插」没有临界区，两个请求同时看到「没有 global 模板」→ 都去
    ``INSERT``，后者撞 ``uq_fa_config_templates_name_scope`` → ``IntegrityError`` →
    统一错误处理映射成 500「数据库错误」（重试才 200）。

    现在的分支：
    - 调用方**已持写闸**（写请求 / 发布链路）→ 就地创建：本进程唯一写者，无需再加锁；
    - 只读请求（GET 懒初始化）→ 交给 :func:`_ensure_company_default_locked`：
      独立短写事务 ``BEGIN IMMEDIATE``，拿到写锁后**复查**，并发首访严格排队且幂等。
    """
    if _global_template(db) is not None:
        return None
    if can_write_in_place(db):
        # W3-5c：PG 没有进程内写闸（``holds_write_gate`` 恒 False），``can_write_in_place``
        # 为 True 只是「就地写安全」，并不代表「只有一个写者」——两个并发首访 GET
        # （``config:diff`` + ``config:effective``）会同时走到这里、都 INSERT，后者撞
        # ``fa_config_templates_name_scope_type_scope_id_key`` → UniqueViolation → 500。
        # 用事务级临界区（PG = ``pg_advisory_xact_lock``，SQLite = 写闸/``BEGIN IMMEDIATE``，
        # 已是唯一写者时是 no-op）把「复查 → 创建」串起来：后到者在锁内复查命中，
        # 空返回，由调用方随后重读 buckets 拿到胜者已提交的模板（README §C1）。
        lock_critical_section(db, key=COMPANY_DEFAULT_LOCK_KEY)
        if _global_template(db) is not None:
            return None
        return _create_company_default(db)
    if not isinstance(db.get_bind(), Engine):
        # 会话绑定在显式 Connection 上（脚本 / 测试的手工会话）：没有独立连接可开短写
        # 事务，就地在调用方的上下文里写——这类路径本身不承载并发首访。
        return _create_company_default(db)
    return _ensure_company_default_locked(db)


def _latest_published(db: Session, template: ConfigTemplate) -> ConfigVersion | None:
    return db.scalar(
        select(ConfigVersion)
        .where(
            ConfigVersion.template_id == template.id,
            ConfigVersion.status == "published",
        )
        .order_by(ConfigVersion.version_no.desc())
        .limit(1)
    )


def is_policy_template(template: ConfigTemplate) -> bool:
    """是否是 UI-12 的 Runner 策略模板（``runner-policy`` @ runtime 作用域）。

    ``(name, scope_type, scope_id)`` 唯一约束保证「每个 Runtime 至多一份」，因此
    「策略模板」是一个**可确定性定位的模板身份**，而不是「runtime 作用域里随便哪份模板」。
    """
    return template.scope_type == SCOPE_RUNTIME and template.name == POLICY_TEMPLATE_NAME


def template_layer_precedence(template: ConfigTemplate) -> int:
    """同作用域内的显式层优先级（越大越靠后合并 = 越优先）。

    MAJOR-2：同 scope 存在第二份 runtime 模板（``runtime-config`` 这类命名，字典序在
    ``runner-policy`` 之后）时，旧实现按「(name, id) 排序 + 稳定排序」决定谁最后合并，
    结果是策略层被覆盖 —— ``publish`` 返回 200 但策略静默不生效。现在策略模板的层带着
    显式优先级，永远最后合并；判定依据是**模板身份**（常量名 + 唯一作用域），不猜名字。
    其它模板一律 0，保持既有顺序语义。
    """
    if is_policy_template(template):
        return config_merge.POLICY_LAYER_PRECEDENCE
    return 0


def _layer_body(template: ConfigTemplate, version: ConfigVersion) -> dict[str, Any]:
    """某层实际参与合并的 body。

    MAJOR-1：策略模板**只对 ``runner`` 段有权威**。发布一份策略只允许固化 runner 段差异，
    其余段（provider / tools / mcp / profile …）必须继续继承 global / group。写入侧已经
    只写 runner 段；这里再在解析期裁一次，覆盖「修复前已发布的版本把整份生效配置固化成
    runtime 层」的存量数据 —— 否则那些 Runtime 的 provider/tools 会被那一刻的快照永久
    遮蔽，全局默认的后续变更再也下发不到它。
    """
    body = json.loads(version.body_json)
    if not is_policy_template(template):
        return body
    runner = body.get("runner") if isinstance(body, dict) else None
    return {"runner": runner} if isinstance(runner, dict) else {}


def runtime_scope_templates(db: Session, runtime_id: str) -> dict[str, list[ConfigTemplate]]:
    """返回 runtime 命中的三层模板（global / runtime_group / runtime）。"""
    buckets: dict[str, list[ConfigTemplate]] = {"global": [], "runtime_group": [], "runtime": []}
    for template in db.scalars(select(ConfigTemplate)).all():
        if template.scope_type == "global":
            buckets["global"].append(template)
        elif template.scope_type == SCOPE_RUNTIME and template.scope_id == runtime_id:
            buckets["runtime"].append(template)
        elif template.scope_type == SCOPE_RUNTIME_GROUP:
            member = db.scalar(
                select(RuntimeGroupMember.group_id).where(
                    RuntimeGroupMember.runtime_id == runtime_id,
                    RuntimeGroupMember.group_id == template.scope_id,
                )
            )
            if member is not None:
                buckets["runtime_group"].append(template)
    for key in buckets:
        # 策略模板排最后（显式优先级），其余按模板名/ID —— 顺序确定性来自模板身份，
        # 而不是「名字靠后就赢」的巧合。
        buckets[key].sort(
            key=lambda item: (template_layer_precedence(item), item.name, item.id)
        )
    return buckets


def _pinned_version(db: Session, runtime: Runtime | None, *, source: str) -> ConfigVersion | None:
    """Runtime 当前「指针」指向的版本（desired / applied）。

    DEF-001/DEF-002 根因：分层解析一律取「模板的最新已发布版本」，于是回滚把
    ``desired_version_id`` 改到 v1，但 ``config:effective`` / ``desired_manifest`` /
    漂移计算 / ``CONFIG_FETCH`` 下发的 body 仍是 v4（最新已发布）→ 指针=v1、内容=v4，
    Runtime 落盘的是坏版本，reconcile 还报 in_sync。
    现在分层解析先看指针：指针指向的版本优先于「最新已发布」。
    """
    if runtime is None:
        return None
    version_id = runtime.desired_version_id if source == "desired" else runtime.applied_version_id
    if not version_id:
        return None
    return db.get(ConfigVersion, version_id)


def runtime_layers(
    db: Session, runtime_id: str, *, source: str = "desired", ensure_defaults: bool = True
) -> list[config_merge.ConfigLayer]:
    """Runtime 命中的三层有效配置。

    ``source="desired"``（默认）：指针版本优先（回滚/应用后即生效），其余层取最新已发布；
    ``source="applied"``：以 Runtime 实际 applied 版本为准（漂移/对账用）。
    """
    runtime = db.get(Runtime, runtime_id)
    pinned = _pinned_version(db, runtime, source=source)
    buckets = runtime_scope_templates(db, runtime_id)
    if not buckets["global"] and ensure_defaults:
        # 懒创建公司默认模板是**写操作**（会取写闸）。只读预检路径显式关闭，
        # 避免「在写闸之外预检」反而先取一次写闸（MINOR-04）。
        ensure_company_default(db)
        buckets = runtime_scope_templates(db, runtime_id)
    layers: list[config_merge.ConfigLayer] = []
    pinned_used = False
    for scope_type in ("global", "runtime_group", "runtime"):
        for template in buckets[scope_type]:
            if pinned is not None and pinned.template_id == template.id:
                version = pinned
                pinned_used = True
            else:
                version = _latest_published(db, template)
            if version is None:
                continue
            layers.append(
                config_merge.ConfigLayer(
                    scope_type=scope_type,
                    scope_id=template.scope_id,
                    body=_layer_body(template, version),
                    version_id=version.id,
                    version_no=version.version_no,
                    name=template.name,
                    precedence=template_layer_precedence(template),
                )
            )
    if pinned is not None and not pinned_used:
        # 指针指向的模板不在该 Runtime 的命中范围（例如跨范围回滚）：显式补一层，
        # 保证「指针版本 == 生效内容」而不是静默丢弃指针（回滚静默失效的另一条路径）。
        template = db.get(ConfigTemplate, pinned.template_id)
        if template is not None:
            logger.warning(
                "runtime %s %s version %s belongs to out-of-scope template %s; appending layer",
                runtime_id, source, pinned.id, template.id,
            )
            layers.append(
                config_merge.ConfigLayer(
                    scope_type=template.scope_type,
                    scope_id=template.scope_id,
                    body=_layer_body(template, pinned),
                    version_id=pinned.id,
                    version_no=pinned.version_no,
                    name=template.name,
                    precedence=template_layer_precedence(template),
                )
            )
    return layers


def legacy_channel_owner(db: Session) -> str | None:
    """历史未归属通道（``runtime_id IS NULL``）的兜底承接者：最早创建的 Runtime。

    单 Runtime 部署升级后，0006 迁移会把历史通道回填到唯一 Runtime；若迁移时没有
    Runtime（或之后 Runtime 被删除导致 FK SET NULL），由这里给出确定性的承接者，
    保证「只下发归属命中项」的同时不出现无人承接的孤儿通道。
    """
    runtime = db.scalars(select(Runtime).order_by(Runtime.created_at, Runtime.id)).first()
    return runtime.id if runtime is not None else None


def channels_section(db: Session, runtime_id: str | None = None) -> list[dict[str, Any]]:
    """把已登记 Channel 转成**某 Runtime 生效配置里的通道段**（DEF-008 / MAJOR-02）。

    - ``runtime_id`` 给定：只下发 ``runtime_id`` 命中项 + 历史未归属项（仅当该 Runtime
      是兜底承接者）。其它 Runtime 的通道绝不下发，避免同一个 bot_id 被多个 Runtime
      重复建连（企微侧互踢 → 重连风暴）；
    - ``runtime_id=None``：全量（仅用于管理面/诊断，不进入任何 Runtime 的生效配置）。

    Runtime 只靠这份配置实例化长连接，因此必须随生效配置下发；但这里只出现
    「配置形态 + SecretRef 引用」，BotSecret 明文永远不进入配置体，也不进日志。
    """
    from console.db.models import Channel, Secret

    statement = select(Channel).order_by(Channel.created_at, Channel.id)
    if runtime_id is not None:
        if legacy_channel_owner(db) == runtime_id:
            statement = statement.where(
                (Channel.runtime_id == runtime_id) | (Channel.runtime_id.is_(None))
            )
        else:
            statement = statement.where(Channel.runtime_id == runtime_id)
    rows = db.scalars(statement).all()
    if not rows:
        return []
    secret_names: dict[str, str] = {}
    secret_ids = {row.secret_ref_id for row in rows if row.secret_ref_id}
    if secret_ids:
        for secret in db.scalars(select(Secret).where(Secret.id.in_(secret_ids))).all():
            secret_names[secret.id] = secret.name
    section: list[dict[str, Any]] = []
    for row in rows:
        try:
            settings = json.loads(row.settings_json or "{}")
        except ValueError:
            settings = {}
        entry: dict[str, Any] = {
            "id": row.id,
            "name": row.name,
            "channel_type": row.channel_type,
            "enabled": True,
            "settings": settings if isinstance(settings, dict) else {},
        }
        # Schema 里 secret_ref 是 string（不接受 null）：未绑定密钥时整键省略，
        # 让「没有 SecretRef」成为缺省事实而不是一个 null 值。
        if row.secret_ref_id:
            entry["secret_ref"] = row.secret_ref_id
            name = secret_names.get(row.secret_ref_id)
            if name:
                entry["secret_ref_name"] = name
        section.append(entry)
    return section


def _highest_layer_profile(layers: list[config_merge.ConfigLayer]) -> dict[str, Any] | None:
    """取中最高优先层里内联的 ``profile``（人类指令 t_e8b3677c）。

    profile 是**整体生效**的：回滚/覆盖时应整段替换，而不是把低层的 ``profile_id`` 与
    高层的 ``documents`` 深合并出「A 的 id + B 的内容」这种不存在的状态。
    """
    profile: dict[str, Any] | None = None
    for layer in config_merge.ordered_layers(layers):
        candidate = layer.body.get("profile") if isinstance(layer.body, dict) else None
        if isinstance(candidate, dict) and candidate:
            profile = candidate
    return profile


def runtime_capabilities(db: Session, runtime_id: str) -> set[str]:
    """Runtime 上报的能力集合（``capabilities_json``）。

    解析失败 / 字段缺失 / 类型不对一律返回**空集**：能力门控是「不声明就不下发」，
    任何异常都只能让功能更少，不能让它意外出现（fail-closed）。
    """
    runtime = db.get(Runtime, runtime_id)
    if runtime is None:
        return set()
    try:
        value = json.loads(runtime.capabilities_json or "[]")
    except (TypeError, ValueError):
        return set()
    if not isinstance(value, list):
        return set()
    return {str(item) for item in value}


def apply_capability_gating(db: Session, runtime_id: str, body: dict[str, Any]) -> dict[str, Any]:
    """按 Runtime 能力裁剪**新引入的配置段**（v1.2 F2，设计包 §7「旧 Runtime 兼容」）。

    为什么必须在 Console 侧裁：``tools`` 段与 ``http_request`` 对象都是
    ``additionalProperties: false``，旧 Runtime 收到不认识的 ``tools.http_request``
    会在 ``config_errors``（``runtime/control_client.py`` 的配置应用前复核）直接
    ``CONFIG_FAILED``。能力名 ``http_tool`` 由 Runtime 在 HELLO 上报，只有声明的机器才
    拿得到这一段 —— 新 Console + 旧 Runtime 零破坏。

    只剔除 ``tools.http_request`` 这一个子键（``allowed``/``denied``/``local_exec``
    原样保留）；``tools`` 因此变空时才整段去掉。返回新字典，不修改入参
    （:func:`apply_runtime_sections` 的调用方会复用同一份 body）。
    """
    tools = body.get("tools")
    if not isinstance(tools, dict) or "http_request" not in tools:
        return body
    if HTTP_TOOL_CAPABILITY in runtime_capabilities(db, runtime_id):
        return body
    trimmed = dict(tools)
    trimmed.pop("http_request", None)
    logger.debug(
        "config capability gating: runtime=%s 未声明 %s，生效配置剔除 tools.http_request",
        runtime_id,
        HTTP_TOOL_CAPABILITY,
    )
    gated = dict(body)
    if trimmed:
        gated["tools"] = trimmed
    else:
        gated.pop("tools", None)
    return gated


def apply_runtime_sections(
    db: Session,
    runtime_id: str,
    layers: list[config_merge.ConfigLayer],
    body: dict[str, Any],
) -> dict[str, Any]:
    """把**不是模板字段**的两段组织级内容并进一份「配置层解析结果」（R6-P1-1/P2-2）。

    「某个 Runtime 的生效配置」有两个来源：三级继承（模板 body）与按 Runtime 归属
    注入的组织级段。任何「设备上报的哈希 / desired_manifest.sha256 / 灰度期望值」
    都必须是**两者合并后**的哈希，否则同一份配置会出现两套 sha256（R6 现场：
    设备报 ``33c825d6…``（manifest 口径），灰度期望 ``e5d3cf67…``（纯配置层）→ 已挂
    通道的 Runtime 灰度必然 ``sha_mismatch`` → ``PILOT_UNHEALTHY``）。

    - ``profile``：人类指令 t_e8b3677c —— **整段生效**（不做深合并），没有则显式剔除；
    - ``channels``：DEF-008 / MAJOR-02 —— Channel 是「资源表里的运行态配置」，按
      Runtime 归属下发（只下发命中项），有登记就先覆盖，没有登记则显式剔除（避免模板里
      残留的旧通道继续下发）。

    本函数是「生效配置」的唯一拼装点：``effective_config_detail``（当前期望）与
    ``effective_config_for_version``（目标版本）都必须走这里，两侧口径才不会分叉。
    """
    profile = _highest_layer_profile(layers)
    # R6-BE-fix MINOR-6：不再就地修改入参（隐式副作用 —— 调用方传进来的 body 会被
    # 悄悄改掉，复用同一份字典时会串味）。浅拷贝即可：这里只增删顶层两段。
    body = dict(body)
    if profile is not None:
        body["profile"] = profile
    else:
        body.pop("profile", None)
    channels = channels_section(db, runtime_id)
    if channels:
        body["channels"] = channels
    else:
        body.pop("channels", None)
    # v1.2 F2（W1-3，设计 §7「旧 Runtime 兼容」）：``tools.http_request`` 只有声明
    # ``http_tool`` 能力的 Runtime 才下发 —— 旧 Runtime 的 Schema 是
    # ``additionalProperties: false``，多一个键就会 CONFIG_FAILED。
    body = apply_capability_gating(db, runtime_id, body)
    return body


def effective_config_detail(db: Session, runtime_id: str) -> dict[str, Any]:
    layers = runtime_layers(db, runtime_id)
    body = config_merge.resolve_effective_config(layers)
    # 人类指令 t_e8b3677c（profile 整段生效）+ DEF-008 / MAJOR-02（按归属注入 channels）：
    # 与 ``effective_config_for_version`` 共用同一个拼装点（R6-P1-1）。
    # 注意：``apply_runtime_sections`` **返回新字典**（不再就地修改入参），必须接住返回值。
    body = apply_runtime_sections(db, runtime_id, layers, body)
    runtime = db.get(Runtime, runtime_id)
    desired_sha = body_sha256(body)
    # 实际 applied 内容（Runtime 回报的 applied_config_json 优先，其次 applied 版本 body），
    # 供对账/漂移与人工核验使用：绝不拿「最新已发布」冒充「已生效」。
    reported = applied_body(db, runtime_id)
    applied_sha = body_sha256(reported) if reported is not None else None
    return {
        "runtime_id": runtime_id,
        "body": body,
        "sha256": desired_sha,
        "layers": [layer.as_dict() for layer in layers],
        # 显式标注「这份生效配置是以哪个版本指针为锚解析出来的」，便于取证与回归。
        "source": "desired",
        "desired_version_id": runtime.desired_version_id if runtime is not None else None,
        "applied_version_id": runtime.applied_version_id if runtime is not None else None,
        "applied_sha256": applied_sha,
        "in_sync": bool(
            runtime is not None
            and runtime.applied_version_id is not None
            and runtime.applied_version_id == runtime.desired_version_id
            and (applied_sha is None or applied_sha == desired_sha)
        ),
    }


def effective_config(db: Session, runtime_id: str) -> dict[str, Any]:
    return effective_config_detail(db, runtime_id)["body"]


def applied_body(db: Session, runtime_id: str) -> dict[str, Any] | None:
    runtime = db.get(Runtime, runtime_id)
    if runtime is None:
        return None
    if runtime.applied_config_json:
        try:
            value = json.loads(runtime.applied_config_json)
            return value if isinstance(value, dict) else None
        except ValueError:
            pass
    version_id = runtime.applied_version_id or runtime.last_good_version_id
    if not version_id:
        return None
    version = db.get(ConfigVersion, version_id)
    return json.loads(version.body_json) if version else None


def desired_manifest(db: Session, runtime_id: str) -> dict[str, Any] | None:
    """desired 版本元数据 + 变更分类（服务端权威计算）。

    ``sha256`` 是**有效配置**（三级继承合并后）的哈希，也是 Runtime 应用后必须回传的
    校验值；``version_sha256`` 是该版本自身 body 的哈希（不可变快照指纹）。
    """
    runtime = db.get(Runtime, runtime_id)
    if runtime is None or not runtime.desired_version_id:
        return None
    version = db.get(ConfigVersion, runtime.desired_version_id)
    if version is None:
        return None
    effective = effective_config(db, runtime_id)
    # R6-BE-fix MINOR-1：分类基线也必须是**生效口径**（设备回报优先；没有回报时用
    # 「已应用版本 + 当前组织级段」重建）。旧实现拿裸版本 body 比较，存量未回报
    # ``applied_config_json`` 的机器会凭空出现 ``channels`` 伪差异。
    classification = config_merge.classify_config_change(
        applied_effective_body(db, runtime_id), effective
    )
    template = db.get(ConfigTemplate, version.template_id)
    return {
        "version_id": version.id,
        "version_no": version.version_no,
        "sha256": body_sha256(effective),
        "version_sha256": version.body_sha256,
        "change_class": classification.change_class,
        "changed_paths": classification.changed_paths,
        "template_id": version.template_id,
        "template_name": template.name if template else "",
        "published_at": version.published_at,
    }


def ensure_runtime_desired(db: Session, runtime_id: str) -> ConfigVersion | None:
    """为尚未指定 desired 的 Runtime 选择最高优先级层的最新发布版本。"""
    runtime = db.get(Runtime, runtime_id)
    if runtime is None:
        return None
    if runtime.desired_version_id:
        version = db.get(ConfigVersion, runtime.desired_version_id)
        if version is not None:
            return version
    layers = runtime_layers(db, runtime_id)
    if not layers:
        return None
    top = layers[-1]
    if not top.version_id:
        return None
    version = db.get(ConfigVersion, top.version_id)
    if version is not None and version.status == "published":
        set_desired(db, runtime_id, version.id)
    return version


def set_desired(
    db: Session, runtime_id: str, version_id: str
) -> tuple[Runtime, ConfigVersion, ConfigAssignment]:
    # 锁序（BE7）：本事务写 A（``assignment``）+ R（``runtime.desired_version_id``），
    # flush 顺序是 A→R，与回执的 R→A 反向 ⇒ 成环。先取 R 行写锁，统一为「R 第一」。
    # 已在同一事务里持锁的调用方（``publish_version`` / ``rollback_runtime`` / 灰度预锁）
    # 重复取锁是同事务内的无操作。
    runtime = revocation_guard.guard_runtime_row(db, runtime_id)
    if runtime is None:
        raise ApiError(404, "RUNTIME_NOT_FOUND", "Runtime 不存在")
    # 版本闸（v1.3 审查 R1 MINOR-3）：下发与退役在**同一条版本行锁**上串行 ——
    # 单读 ``version.status`` 是 check-then-act，并发退役会让 desired 指回 retired 版本。
    version = _gate_desired_version(db, version_id)
    if version is None:
        raise ApiError(404, "VERSION_NOT_FOUND", "配置版本不存在")
    if version.status != "published":
        raise ApiError(409, "VERSION_NOT_PUBLISHED", "只能下发已发布版本")
    assignment = ensure_assignment(db, runtime_id)
    runtime.desired_version_id = version.id
    runtime.updated_at = utc_now()
    assignment.desired_version_id = version.id
    assignment.reconcile_status = (
        "in_sync" if runtime.applied_version_id == version.id else "pending"
    )
    assignment.last_error_code = None
    # MAJOR-1：期望版本变化（含 rollback/reapply）→ 失败账本归零，重新给新版本预算。
    reset_apply_attempts(assignment)
    assignment.updated_at = utc_now()
    db.add(runtime)
    db.add(assignment)
    db.flush()
    return runtime, version, assignment


def hold_desired(db: Session, runtime_id: str) -> tuple[str | None, str | None]:
    """把 desired **退回该 Runtime 当前已应用的版本**（从未应用过则置空）。

    用途（CFG-008 / B-1）：``publish_version`` 会把 desired 扇出到模板范围内的**全部**
    Runtime，这是非灰度发布的既有语义（M2 下发链）。灰度只应影响试点批次，因此灰度
    创建时用它把非试点成员退回「它们此刻运行的配置」——``desired == applied`` 的
    Runtime 不会进入 ``_collect_config_pushes`` 的下发面，爆炸半径收敛为试点一台。

    返回 ``(回退后的 desired, 回退前的 desired)``，供 API 如实记录「收敛了谁」。
    退回目标只取 ``applied_version_id``：不从 ``last_good`` 猜，也不复制别的成员的
    指针；没有已应用版本就置空（等灰度批次显式下发），绝不假装已应用。
    """
    # 锁序（BE7）：同 ``set_desired`` —— 本事务写 A + R，先取 R 行写锁（R 第一）。
    runtime = revocation_guard.guard_runtime_row(db, runtime_id)
    if runtime is None:
        raise ApiError(404, "RUNTIME_NOT_FOUND", "Runtime 不存在")
    prior = runtime.desired_version_id
    target = runtime.applied_version_id
    runtime.desired_version_id = target
    runtime.updated_at = utc_now()
    assignment = ensure_assignment(db, runtime_id)
    assignment.desired_version_id = target
    # desired 已回退到「设备当前运行的版本」→ 收敛完成，不再待下发
    assignment.reconcile_status = "in_sync"
    assignment.last_error_code = None
    assignment.updated_at = utc_now()
    db.add(runtime)
    db.add(assignment)
    db.flush()
    return target, prior


def require_config_receipt_runtime(db: Session, runtime_id: str) -> Runtime:
    """配置回执写库前的**原子终态闸**：``revoked`` Runtime 不接受任何配置回执。

    MINOR-1（v1.2 W4-R2 审查 R1）：``CONFIG_PREPARED`` / ``CONFIG_APPLIED`` /
    ``CONFIG_FAILED`` 在 P1-1 修复后仍能把软注销的 Runtime 写回 ``online``
    （``mark_applied``）或 ``degraded``（``mark_failed``）——与「心跳复活 revoked」
    同类，等于从配置回执这扇门把注销撤掉。

    BE2 只做了 check-then-write（先读 ``status`` 再写），R1 审查 MINOR-1 用探针
    确定性复现了 **TOCTOU**：注销 commit 落在「读」与「本回执 commit」之间时，
    回执的 ``UPDATE`` 仍会把 ``revoked`` 覆盖成 ``online``/``degraded``。

    BE3 用 ``SELECT ... FOR UPDATE`` 收口；BE7（人类裁决 B）改为
    :func:`console.services.revocation_guard.guard_runtime_write` —— **条件 UPDATE 触锁**
    （``UPDATE ... SET status=status WHERE id=? AND status<>'revoked'``）持有到本事务
    commit：注销要么先提交（``rowcount=0`` → 403，零写入），要么阻塞到本回执提交后由
    注销覆盖终态，回执无法覆盖它。锁强度是 ``FOR NO KEY UPDATE``（不是 ``FOR UPDATE``）
    ⇒ 与子表外键的 ``FOR KEY SHARE`` 兼容，结构上不再与批量插子行成环。

    闸放在**服务层**而不是逐个 handler：写入入口（含未来新增）都绕不过去，
    且抛错发生在任何赋值 / ``db.add`` / ``flush`` 之前，事务回滚后零写入。
    错误码与 HELLO / 心跳同口径（403 ``RUNTIME_REVOKED``）。
    """
    return revocation_guard.guard_runtime_write(db, runtime_id)


def mark_applying(db: Session, runtime_id: str, version_id: str) -> ConfigVersion | None:
    # 先过终态闸，再读版本（revoked 优先于版本是否存在，且闸前无任何写操作）。
    require_config_receipt_runtime(db, runtime_id)
    version = db.get(ConfigVersion, version_id)
    if version is None:
        return None
    if version.apply_status == "rolled_back":
        # 已回滚的版本不因一次迟到的 applying 回执复活；只有重新发布才会推进状态。
        return version
    assignment = ensure_assignment(db, runtime_id)
    assignment.reconcile_status = "applying"
    assignment.updated_at = utc_now()
    db.add(assignment)
    db.add(version)
    db.flush()
    _refresh_version_status(db, version)
    return version


def mark_applied(
    db: Session,
    runtime_id: str,
    version_id: str,
    *,
    sha256: str | None = None,
    change_class: str | None = None,
    applied_body_value: dict[str, Any] | None = None,
) -> ConfigVersion:
    runtime = require_config_receipt_runtime(db, runtime_id)
    version = db.get(ConfigVersion, version_id)
    if version is None:
        raise ApiError(404, "VERSION_NOT_FOUND", "配置版本不存在")
    now = utc_now()
    previous_applied = runtime.applied_version_id
    assignment = ensure_assignment(db, runtime_id)
    # MINOR-2（AUD-005 审查 R1）：应用配置**不能**把「组件故障型 degraded」抹平。
    # 旧实现无条件 ``status = online`` —— AUD-005 让 degraded 也能收到配置后，因通道/
    # runner 组件异常 degraded 的 Runtime 一旦应用任意配置就显示 online，直到下一次
    # 心跳（15s）才回到 degraded，控制台/告警出现最长一个心跳周期的假 online。
    # 现在按**最近一次心跳上报的 components** 复算：组件仍异常就保持 degraded，
    # 收敛 online 只由心跳负责；组件健康的 degraded（例如配置应用失败导致的）可以收敛。
    if runtime.status != "degraded" or not components_unhealthy(runtime.health_components_json):
        # BE7：status 的落库语句本身是条件 UPDATE（rowcount 判定）；此处仍在
        # ``require_config_receipt_runtime`` 取得的 R 行写锁内，因此 rowcount 必为 1，
        # 且不会把已注销的行写回 online。
        revocation_guard.guard_runtime_status(db, runtime_id, status="online", now=now)
    runtime.applied_version_id = version.id
    # M-06：last_good 是**独立指针** —— 「上一个经过健康观察确认良好的版本」。
    # 应用新版本**绝不**直接改写 last_good，否则回滚会回到刚应用坏的版本（实测缺陷）。
    # 唯一例外：该 Runtime 从未应用过任何版本（无「上一良好版本」可用），
    # 此时把当前版本作为唯一可回退基线，避免回滚接口无目标可用。
    if not previous_applied and not runtime.last_good_version_id:
        runtime.last_good_version_id = version.id
    runtime.effective_config_sha256 = sha256 or version.body_sha256
    if applied_body_value is not None:
        runtime.applied_config_json = canonical_json(applied_body_value)
    runtime.last_seen_at = now
    runtime.updated_at = now
    db.add(runtime)

    assignment.applied_version_id = version.id
    # 同上：分配记录的 last_good 与 applied 分离维护。
    if not assignment.last_good_version_id:
        assignment.last_good_version_id = version.id
    assignment.reconcile_status = "in_sync"
    assignment.last_error_code = None
    # MAJOR-1：应用成功即清空失败账本（同一版本重试历史不再影响后续下发）。
    reset_apply_attempts(assignment)
    assignment.last_reconciled_at = now
    assignment.updated_at = now
    db.add(assignment)

    if not version.applied_at:
        version.applied_at = now
    db.add(version)
    db.flush()
    # M-05：版本级 apply_status 是**全部目标 Runtime 的聚合结果**，不是单台上报的投影。
    _refresh_version_status(db, version)
    return version


def target_layers_for_version(
    db: Session, runtime_id: str, version_id: str, *, ensure_defaults: bool = True
) -> tuple[list[config_merge.ConfigLayer], dict[str, Any]] | None:
    """目标版本的**层集**（layer set）与「若应用它」的配置层解析结果。

    R6-BE-fix MAJOR-1：原先 ``effective_config_for_version`` 自己做一遍层替换后，又拿
    :func:`runtime_layers`（**当前**指针层）去 ``apply_runtime_sections`` 组装
    ``profile``，于是目标版本里的 profile 被当前层覆盖/剔除 —— 同模板 v1→v2 且 Runtime
    钉 v1 时，v2 新增/修改/删除 profile 一律被 DryRun 判成「配置无变化」。
    「若应用它」的组织级段必须由**目标层集**决定，这才是应用后设备看到的配置。

    本函数是层集的**唯一**解析点：``config_for_version``（裸配置层）与
    ``effective_config_for_version``（完整生效配置）共用同一次解析（R6-BE-fix MINOR-6：
    旧实现每个调用要解析两遍层集 + 模板/版本查询，canary 逐机观察会放大）。

    返回 ``(target_layers, resolved_body)``；``None`` 表示版本不存在或模板缺失且没有任何
    层能承接该版本（无法计算「若应用它」）。
    """
    version = db.get(ConfigVersion, version_id)
    if version is None:
        return None
    layers = runtime_layers(db, runtime_id, ensure_defaults=ensure_defaults)
    template = db.get(ConfigTemplate, version.template_id)
    target_layers: list[config_merge.ConfigLayer] = []
    replaced = False
    for layer in layers:
        layer_version = db.get(ConfigVersion, layer.version_id) if layer.version_id else None
        if layer_version is not None and layer_version.template_id == version.template_id:
            body = (
                _layer_body(template, version)
                if template is not None
                else json.loads(version.body_json)
            )
            target_layers.append(
                config_merge.ConfigLayer(
                    scope_type=layer.scope_type,
                    scope_id=layer.scope_id,
                    body=body,
                    version_id=version.id,
                    version_no=version.version_no,
                    name=layer.name,
                    precedence=(
                        template_layer_precedence(template)
                        if template is not None else layer.precedence
                    ),
                )
            )
            replaced = True
        else:
            target_layers.append(layer)
    if not replaced:
        if template is None:
            return None
        target_layers.append(
            config_merge.ConfigLayer(
                scope_type=template.scope_type,
                scope_id=template.scope_id,
                body=_layer_body(template, version),
                version_id=version.id,
                version_no=version.version_no,
                name=template.name,
                precedence=template_layer_precedence(template),
            )
        )
    return target_layers, config_merge.resolve_effective_config(target_layers)


def config_for_version(
    db: Session, runtime_id: str, version_id: str, *, ensure_defaults: bool = True
) -> dict[str, Any] | None:
    """某个版本的「若应用它」**配置层**解析结果（其余层按当前 desired 解析）。

    ⚠️ 只含三级继承（模板 body），**不含** ``profile`` / ``channels`` 这类按 Runtime
    注入的组织级段。需要「与设备上报口径一致」的完整生效配置时用
    :func:`effective_config_for_version`（R6-P1-1：拿这份裸 body 取 sha256 会把
    已挂通道的 Runtime 误判成 ``sha_mismatch``）。

    用于 last_good 提升前的主动健康探测（DEF-003）：探的必须是**目标版本**真实的
    Provider 配置，而不是「最新已发布」；探测只看 ``provider`` 段，不需要组织级段。
    """
    resolved = target_layers_for_version(
        db, runtime_id, version_id, ensure_defaults=ensure_defaults
    )
    return None if resolved is None else resolved[1]


def effective_config_for_version(
    db: Session, runtime_id: str, version_id: str, *, ensure_defaults: bool = True
) -> dict[str, Any] | None:
    """某个版本的「若应用它」**完整生效配置**（R6-P1-1 / R6-P2-2 的统一口径）。

    与 :func:`config_for_version` 的唯一区别：最后走 :func:`apply_runtime_sections`
    并入 ``profile`` / ``channels``。因此它的 ``body_sha256`` 与

    - 设备回报的 ``runtime.effective_config_sha256``、
    - ``desired_manifest().sha256``、
    - ``config:reconcile`` / ``drift_service`` 的判据

    完全同源。灰度健康观察、灰度失败差异、DryRun 变更分类都必须用这一份，否则
    「同一份配置两套 sha256」会让已挂通道的机器灰度必然停车、DryRun 恒报 channels
    伪差异（R6-P1-1/P2-2）。

    ⚠️ 组织级段必须由**目标层集**（:func:`target_layers_for_version` 的返回）组装：
    传当前层曾把目标版本的 ``profile`` 覆盖/剔除，造成「profile 变更恒报无变化」的
    回归（R6-BE-fix MAJOR-1）。
    """
    resolved = target_layers_for_version(
        db, runtime_id, version_id, ensure_defaults=ensure_defaults
    )
    if resolved is None:
        return None
    target_layers, body = resolved
    return apply_runtime_sections(db, runtime_id, target_layers, body)


def applied_effective_body(db: Session, runtime_id: str) -> dict[str, Any] | None:
    """「已应用配置」的**生效口径** body（变更分类的基线，R6-P2-2）。

    - 设备回报了 ``applied_config_json``：直接用它 —— 那是设备**真正生效**的内容
      （含下发时的 ``profile`` / ``channels``），真实差异（例如应用后新挂的通道）仍然
      会被比出来；
    - 没有回报：用「已应用版本 + 当前组织级段」重建（:func:`effective_config_for_version`），
      绝不拿裸版本 body 去和完整生效配置比较 —— 那会凭空产生 ``channels`` 差异，
      让「再应用已应用版本」在带通道机器上恒报「需要重启组件」。
    """
    runtime = db.get(Runtime, runtime_id)
    if runtime is None:
        return None
    if runtime.applied_config_json:
        try:
            value = json.loads(runtime.applied_config_json)
        except ValueError:
            value = None
        if isinstance(value, dict):
            return value
    version_id = runtime.applied_version_id or runtime.last_good_version_id
    if not version_id:
        return None
    return effective_config_for_version(db, runtime_id, version_id)


def prepare_last_good_probe(
    db: Session,
    runtime_id: str,
    version_id: str | None = None,
    *,
    reported_by_device: bool = False,
    verify_health: bool = True,
) -> LastGoodProbe | None:
    """在**写事务之外**预检「该版本能否提升为 last_good」（MINOR-04）。

    只读：解析目标版本的真实 body 并探测 Provider 可达性，不写任何行。返回值交给
    :func:`promote_last_good` 的 ``probe`` 参数，避免心跳/HELLO 的写事务里再做网络
    I/O（默认 1500ms、可配到 10s，持写闸期间会阻塞全部写入）。

    ``None`` 表示这条上报不需要探测（Runtime/版本不存在、未发布、迟到确认或指针
    已是目标版本）；``LastGoodProbe.ok is None`` 表示「无需探测」（探测关闭 / 无
    provider / 指针未变），两种「没有失败」都不应被当作探测失败。
    """
    runtime = db.get(Runtime, runtime_id)
    if runtime is None:
        return None
    target = version_id or runtime.applied_version_id
    if not target:
        return None
    version = db.get(ConfigVersion, target)
    if version is None or version.status != "published":
        return None
    if not reported_by_device and runtime.applied_version_id != target:
        return None
    if runtime.last_good_version_id == target:
        return LastGoodProbe(target, None, "unchanged")
    if not (verify_health and provider_health.probe_enabled()):
        return LastGoodProbe(target, None, "probe_disabled")
    body = config_for_version(db, runtime_id, target, ensure_defaults=False) or {}
    provider = body.get("provider") if isinstance(body, dict) else None
    if not (isinstance(provider, dict) and provider.get("base_url")):
        return LastGoodProbe(target, None, "no_provider")
    result = provider_health.probe_provider(provider)
    return LastGoodProbe(target, result.ok, result.detail)


def promote_last_good(
    db: Session,
    runtime_id: str,
    version_id: str | None = None,
    *,
    reported_by_device: bool = False,
    verify_health: bool = True,
    probe: LastGoodProbe | None = None,
) -> str | None:
    """推进 last_good 指针（M-06）。

    只有「健康观察通过」的版本才允许成为 last_good：

    - 设备侧：应用成功后经过观察窗口由 Runtime 自己 ``confirm_healthy()`` 推进，并在
      心跳里上报 ``last_good_version_id``；
    - Console 侧：本函数校验申报值确实是该 Runtime 当前 applied 的已发布版本后落库
      （``reported_by_device=True`` 时跳过 applied 相等校验，因为心跳与本地上报存在
      秒级时序差，但版本必须存在且已发布）。

    DEF-003：设备侧 5s 观察窗只证明「进程没崩」，连不上的 Provider 也会被申报为
    last_good，从而把坏配置固化成回滚基线。因此推进前 Console 必须**主动探测**目标
    版本 Provider 的可达性；探测失败保持上一 last_good、置 ``LAST_GOOD_PROBE_FAILED``
    告警并返回 None。探测本身受 ``provider_health.probe_enabled()`` 控制（E2E/单测
    可显式关闭；生产默认开启）与 TTL 缓存保护（只在指针变化时触发）。

    MINOR-04：热路径（HELLO/心跳）的调用方必须先用 :func:`prepare_last_good_probe`
    在写闸之外算好 ``probe`` 再传进来；只有缺省（管理面/单测直连）才回退到同步探测。
    """
    runtime = db.get(Runtime, runtime_id)
    if runtime is None:
        return None
    target = version_id or runtime.applied_version_id
    if not target:
        return None
    version = db.get(ConfigVersion, target)
    if version is None or version.status != "published":
        return None
    if not reported_by_device and runtime.applied_version_id != target:
        # 迟到的确认：该版本已被下一个版本替换，不能把 last_good 指回旧版本。
        return None
    if runtime.last_good_version_id == target:
        # 指针没变：不重复探测（心跳每次都会上报 last_good，探测只应在变更时发生）。
        return target
    if verify_health and provider_health.probe_enabled():
        # DEF-003：last_good 提升前**主动健康探测**目标版本的 Provider。
        # 设备侧 5s 观察窗只能证明进程没崩：连不上的 Provider 会被固化成回滚基线。
        # MINOR-04：优先用调用方在写闸之外算好的预检结果（ok=None 表示无需探测），
        # 缺省才回退同步探测（管理面/单测直连，不在心跳热路径上）。
        if probe is not None and probe.target == target:
            probe_ok, probe_detail = probe.ok, probe.detail
        else:
            body = config_for_version(db, runtime_id, target) or {}
            provider = body.get("provider") if isinstance(body, dict) else None
            if isinstance(provider, dict) and provider.get("base_url"):
                result = provider_health.probe_provider(provider)
                probe_ok, probe_detail = result.ok, result.detail
            else:
                probe_ok, probe_detail = None, "no_provider"
        if probe_ok is False:
            logger.warning(
                "拒绝提升 last_good: runtime=%s version=%s Provider 健康探测失败: %s",
                runtime_id, target, probe_detail,
            )
            assignment = ensure_assignment(db, runtime_id)
            assignment.last_error_code = "LAST_GOOD_PROBE_FAILED"
            assignment.updated_at = utc_now()
            db.add(assignment)
            db.flush()
            return None
    runtime.last_good_version_id = target
    runtime.updated_at = utc_now()
    db.add(runtime)
    assignment = ensure_assignment(db, runtime_id)
    assignment.last_good_version_id = target
    if assignment.last_error_code == "LAST_GOOD_PROBE_FAILED":
        # 探测恢复后清掉告警码，避免对账页长期挂着已解决的错误。
        assignment.last_error_code = None
    assignment.updated_at = utc_now()
    db.add(assignment)
    db.flush()
    return target



def mark_failed(
    db: Session, runtime_id: str, version_id: str, *, error_code: str, message: str = ""
) -> ConfigVersion | None:
    # MINOR-1：终态闸必须先于任何写库（旧实现先把 assignment 置 failed 再读 runtime，
    # 即便补了 status 判断也会留下「revoked 设备的回执改写了对账账本」的脏写）。
    require_config_receipt_runtime(db, runtime_id)
    version = db.get(ConfigVersion, version_id)
    if version is None:
        return None
    db.add(version)
    assignment = ensure_assignment(db, runtime_id)
    now = utc_now()
    # MAJOR-1（AUD-005 审查 R1）：按 (runtime, desired_version) 记失败次数。
    # 版本变了就重新从 0 开始（新修复版/回滚不受上一版本失败史影响）。
    attempts = apply_attempts_for(assignment, version_id) + 1
    assignment.apply_attempts = attempts
    assignment.apply_attempts_version_id = version_id
    assignment.reconcile_status = "failed"
    assignment.last_error_code = error_code[:64]
    # 退避窗口以「最近一次失败时刻」为起点（plane 用它算下一次允许重推的时间）。
    assignment.last_reconciled_at = now
    assignment.updated_at = now
    db.add(assignment)
    # 闸已在函数入口保证 runtime 存在且非 revoked；status 用**条件 UPDATE** 落库（BE7）：
    # 与心跳/HELLO 同口径的单语句原子写，不再靠 SELECT ... FOR UPDATE 预锁。
    revocation_guard.guard_runtime_status(db, runtime_id, status="degraded", now=now)
    db.flush()
    # M-05：单台失败不直接决定版本终态，交给聚合（部分失败 ⇒ failed）。
    _refresh_version_status(db, version)
    return version


def mark_rolled_back(db: Session, version_id: str) -> None:
    version = db.get(ConfigVersion, version_id)
    if version is None:
        return
    version.apply_status = "rolled_back"
    version.rolled_back_at = utc_now()
    db.add(version)
    db.flush()


def _version_target_runtimes(db: Session, version_id: str) -> list[Runtime]:
    """版本的目标 Runtime 集合：desired 指向该版本的所有 Runtime（下发面）。"""
    return list(
        db.scalars(select(Runtime).where(Runtime.desired_version_id == version_id)).all()
    )


def _failed_target_ids(db: Session, version_id: str, targets: list[Runtime]) -> list[str]:
    """本次下发已判定失败的目标（M-05 聚合用）。

    判定依据是分配记录：``reconcile_status='failed'`` 且带错误码，并且该分配记录的
    desired 仍指向本版本（或尚未写入 desired）。只用 Runtime 行判断会把「上一版本的
    历史失败」误算进当前版本。
    """
    if not targets:
        return []
    ids = [target.id for target in targets]
    rows = db.scalars(
        select(ConfigAssignment).where(
            ConfigAssignment.runtime_id.in_(ids),
            ConfigAssignment.reconcile_status == "failed",
        )
    ).all()
    failed = []
    for row in rows:
        if row.desired_version_id not in {None, version_id}:
            continue
        if not row.last_error_code:
            continue
        failed.append(row.runtime_id)
    return failed


def _evaluate_version_outcome(db: Session, version_id: str) -> str | None:
    """M-05：按**全部目标 Runtime** 聚合版本级应用结果。

    - 全部目标 applied ⇒ ``applied``；
    - 否则只要有目标失败 ⇒ ``failed``（部分失败按策略判失败，需人工/重试推进）；
    - 其余（有人在途/部分已应用）⇒ ``applying``；
    - 没有任何目标（版本未被下发或被回滚后无 desired）⇒ ``None``（保持现状）。
    """
    targets = _version_target_runtimes(db, version_id)
    if not targets:
        return None
    applied = [target for target in targets if target.applied_version_id == version_id]
    if len(applied) == len(targets):
        return "applied"
    if _failed_target_ids(db, version_id, targets):
        return "failed"
    return "applying"


def _refresh_version_status(db: Session, version: ConfigVersion) -> str | None:
    """把聚合结果写回版本（M-05：``_evaluate_version_outcome`` 的返回值不再被丢弃）。"""
    outcome = _evaluate_version_outcome(db, version.id)
    if outcome is None:
        return None
    if version.apply_status == "rolled_back":
        # 已回滚是终态：迟到的回执不得把版本改回 applied/applying。
        return "rolled_back"
    if outcome == "applied":
        if version.apply_status != "applied" or not version.applied_at:
            version.applied_at = utc_now()
        version.apply_status = "applied"
    elif outcome == "failed":
        version.apply_status = "failed"
    else:
        # 已 applied 的版本若因新增目标（如扩容后 desired 指向它）变为部分应用，
        # 状态回落到 applying 是事实描述，而不是状态机倒退。
        version.apply_status = "applying"
    db.add(version)
    db.flush()
    return version.apply_status



def reconcile_view(db: Session, runtime_id: str) -> dict[str, Any]:
    """desired / applied / last_good 对账视图（CFG-007）。"""
    runtime = db.get(Runtime, runtime_id)
    if runtime is None:
        raise ApiError(404, "RUNTIME_NOT_FOUND", "Runtime 不存在")
    # C-02：GET 路径绝不写库 —— 缺失分配记录时按 pending 呈现（不落行）。
    assignment = find_assignment(db, runtime_id)
    has_drift = bool(
        runtime.desired_version_id
        and runtime.applied_version_id != runtime.desired_version_id
    )
    return {
        "runtime_id": runtime_id,
        "desired_version_id": runtime.desired_version_id,
        "applied_version_id": runtime.applied_version_id,
        "last_good_version_id": runtime.last_good_version_id,
        "effective_config_sha256": runtime.effective_config_sha256,
        "reconcile_status": assignment.reconcile_status if assignment is not None else "pending",
        "last_error_code": assignment.last_error_code if assignment is not None else None,
        # MAJOR-1：当前期望版本已确认的应用失败次数（控制台可据此看出「重试是否在退避/已耗尽」）。
        "apply_attempts": apply_attempts_for(assignment, runtime.desired_version_id),
        "apply_attempts_version_id": (
            assignment.apply_attempts_version_id if assignment is not None else None
        ),
        "has_drift": has_drift,
        "last_reconciled_at": assignment.last_reconciled_at if assignment is not None else None,
        "desired_manifest": desired_manifest(db, runtime_id),
        "evaluated_sha256": body_sha256(effective_config(db, runtime_id)),
    }


def diff_bodies(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    return _flat_diff(left, right)


def version_applies_to_runtime(db: Session, runtime_id: str, version_id: str) -> bool:
    version = db.get(ConfigVersion, version_id)
    if version is None:
        return False
    template = db.get(ConfigTemplate, version.template_id)
    if template is None:
        return False
    return _template_applies(db, runtime_id, (template.scope_type, template.scope_id))


def classify_preview(db: Session, runtime_id: str, version_id: str) -> dict[str, Any]:
    """dry-run：只计算变更分类与目标有效配置，不写任何状态。

    R6-P2-2：两侧必须是**同一口径的生效配置** ——

    - ``current`` / ``target``：``effective_config`` / ``effective_config_for_version``
      （均含 ``profile`` 与按归属注入的 ``channels``），因此 ``current_sha256`` /
      ``target_sha256`` 与 ``desired_manifest.sha256``、设备回报值同源；
    - ``previous``（分类基线）：``applied_effective_body`` —— 设备回报优先，没有回报
      就用「已应用版本 + 当前组织级段」重建。

    旧实现拿 ``applied_body``（没有回报时是**裸版本 body**）去比纯配置层解析结果，
    于是带通道的机器「再应用已应用版本」恒报 ``component_restart`` +
    ``changed_paths=["channels"]`` 伪差异（R6 现场 rt-1 / r6-rt-a）。
    """
    version = db.get(ConfigVersion, version_id)
    if version is None:
        raise ApiError(404, "VERSION_NOT_FOUND", "配置版本不存在")
    current = effective_config(db, runtime_id)
    previous = applied_effective_body(db, runtime_id)
    target = effective_config_for_version(db, runtime_id, version_id)
    if target is None:  # 模板缺失且没有任何层承接该版本 → 无法计算「若应用它」
        raise ApiError(409, "VERSION_NOT_APPLICABLE", "该版本不属于此 Runtime 的配置范围")
    classification = config_merge.classify_config_change(previous, target)
    return {
        **classification.as_dict(),
        "current_sha256": body_sha256(current),
        "target_sha256": body_sha256(target),
        "dry_run": True,
    }


def rollback_runtime(
    db: Session, runtime_id: str, target_version_id: str | None
) -> dict[str, Any]:
    """回滚到 last_good（或显式指定的已发布版本）。

    锁序（BE4 起统一，BE7 沿用）：本函数会写 ``fa_config_versions``（``mark_rolled_back`` /
    ``_refresh_version_status``）、``fa_config_assignments`` 与 ``fa_runtimes``
    （``set_desired``），因此**先取 R 行写锁**再动 V/A —— 与回执 / 心跳 / HELLO 的
    「R 第一」同向（否则 V→R 与回执的 R→V 确定性成环，``40P01``）。
    只需行写锁、不需要 ``revoked`` 闸：回滚本身不写 ``status``，注销后的清理/回滚语义不变。
    """
    runtime = revocation_guard.guard_runtime_row(db, runtime_id)
    if runtime is None:
        raise ApiError(404, "RUNTIME_NOT_FOUND", "Runtime 不存在")
    current = runtime.desired_version_id
    target = target_version_id or runtime.last_good_version_id
    if not target:
        raise ApiError(409, "NO_LAST_GOOD", "没有可回滚的 last_good 版本")
    target_version = db.get(ConfigVersion, target)
    if target_version is None:
        raise ApiError(404, "VERSION_NOT_FOUND", "目标版本不存在")
    if target_version.status != "published":
        raise ApiError(409, "VERSION_NOT_PUBLISHED", "回滚目标必须是已发布版本")
    if current and current != target:
        current_version = db.get(ConfigVersion, current)
        if current_version is not None:
            # 回滚目标切片：仍在向该版本的 Runtime 决定它是「部分回滚」还是「全部回滚」。
            remaining = [
                rid for rid in (r.id for r in _version_target_runtimes(db, current_version.id))
                if rid != runtime_id
            ]
            if not remaining:
                mark_rolled_back(db, current_version.id)
            elif current_version.apply_status == "applied":
                _refresh_version_status(db, current_version)
    set_desired(db, runtime_id, target)
    # M-06：回滚只改 desired；last_good 保持指向「真正验证良好的版本」，
    # 待 Runtime 应用并回报后再由 promote_last_good 决定是否推进。
    return {
        "runtime_id": runtime_id,
        "from_version_id": current,
        "target_version_id": target,
        "target_version_no": target_version.version_no,
        "desired_manifest": desired_manifest(db, runtime_id),
    }
