"""工具风险级审批（审计 AUD-001/002/003 + 需求 §2.4「工具分级」）。

**为什么需要本模块**：旧实现的写审批闸门是**文本关键词启发式**
（``runtime.channels.wecom.is_write_task`` 匹配「创建/修改/删除/write…」），
于是「帮我把合同模板 B 同步到知识库」这种措辞**直接执行、不产生审批**（AUD-003），
而真正的写动作（MCP 工具的副作用）反而没有任何闸门（AUD-001 批准后无工具调用）。
本模块把「是否需要审批」改成工具**元数据驱动**：

1. MCP ``tools/list`` 的 ``_meta.risk_level``（mock-mcp 已返回）经
   :func:`normalize_risk_level` 归一为三档：
   - ``read_only``：只读，直通执行，不产生审批；
   - ``business_write``：业务写，**执行前**必须人工审批；
   - ``privileged``：高危（删除/授权/资金…），同样必须人工审批，且不因审批关闭而直通。
   缺失/未知取值一律按 ``business_write`` 处理（fail-closed，绝不因为 MCP 少写一个
   字段就变成免审批）。
2. :class:`ToolApprovalPolicy` 决定「本次执行里某个工具是否必须挂起待审批」：
   ``write_authorized=True`` 表示本次执行已经拿到写授权（人已批准，或通道显式关闭了
   审批开关），此时不再重复挂起；否则 ``business_write``/``privileged`` 一律挂起。
3. :func:`pending_tool_payload` 把待审批的工具调用固化成可持久化/可回执的结构，
   批准后由 Runner 按**原始 call_id 与参数**重放（结果才能回到同一段对话里）。

关键词启发式仍保留，但只作为**无工具场景兜底**（见
``runtime/service.py::_channel_runner`` 与 ``runtime/channels/wecom.py`` 的文档）。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
import os
import secrets
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

logger = logging.getLogger("flashagent.runtime.approvals")

RISK_READ_ONLY = "read_only"
RISK_BUSINESS_WRITE = "business_write"
RISK_PRIVILEGED = "privileged"

RISK_LEVELS: tuple[str, ...] = (RISK_READ_ONLY, RISK_BUSINESS_WRITE, RISK_PRIVILEGED)

#: 需要人工审批的风险级（需求 §2.4：只读直通，业务写/高危必须人类确认）。
APPROVAL_REQUIRED_RISKS: tuple[str, ...] = (RISK_BUSINESS_WRITE, RISK_PRIVILEGED)

#: 风险级高低序（审批项回执里展示「最高风险级」用）。
RISK_ORDER: dict[str, int] = {RISK_READ_ONLY: 0, RISK_BUSINESS_WRITE: 1, RISK_PRIVILEGED: 2}


def normalize_risk_level(value: Any, *, read_only: bool | None = None) -> str:
    """把 MCP 返回的风险级归一成三档。

    - 显式 ``read_only``/``business_write``/``privileged`` → 原样（大小写/空白容错）；
    - 缺失或未知取值 → 按 ``read_only`` 布尔兜底：只读=true → ``read_only``，
      否则 ``business_write``（**fail-closed**：写工具不会因为缺字段而免审批）。
    """
    text = str(value or "").strip().lower()
    if text in RISK_LEVELS:
        return text
    if read_only is True:
        return RISK_READ_ONLY
    return RISK_BUSINESS_WRITE


def resolve_declared_risk(*, risk_value: Any, read_only: bool | None) -> str:
    """按 MCP ``tools/list`` 的**声明**解析工具风险级（fail-closed，BLOCKER-1）。

    旧实现在 ``_meta.read_only``/``annotations.readOnlyHint`` **都缺失**时按
    ``read_only=True`` 兜底，于是没有任何元数据的破坏性工具被判「只读」→ 免审批
    直接执行（审查 P18 亲跑复现）。这里改成按「声明了没有」而不是「声明了什么」
    兜底：

    - 显式 ``risk_level``/``riskLevel`` 可信 → 原样归一；
    - 只声明 ``read_only``（或缺省 false）→ 只读 / 业务写；
    - **完全没有元数据（既无 risk_level 也无任何只读声明）→ ``privileged``（最高
      风险）**：未知工具一律走审批，绝不因为服务端少写一个字段就变成免审批。
    """
    text = str(risk_value or "").strip().lower()
    if text in RISK_LEVELS:
        return text
    if read_only is None:
        return RISK_PRIVILEGED
    return RISK_READ_ONLY if read_only else RISK_BUSINESS_WRITE


def tool_risk_level(spec: Any) -> str:
    """从 ``ToolSpec``（或任何带 ``risk_level``/``read_only`` 的对象）取风险级。"""
    level = getattr(spec, "risk_level", None)
    read_only = getattr(spec, "read_only", None)
    return normalize_risk_level(level, read_only=read_only if read_only is not None else False)


def risk_requires_approval(risk_level: str) -> bool:
    return normalize_risk_level(risk_level) in APPROVAL_REQUIRED_RISKS


def highest_risk(levels: Iterable[str]) -> str:
    """取一组风险级里最高的那个（空集合 → ``read_only``）。"""
    best = RISK_READ_ONLY
    for level in levels:
        candidate = normalize_risk_level(level)
        if RISK_ORDER.get(candidate, 0) > RISK_ORDER.get(best, 0):
            best = candidate
    return best


class ToolApprovalPolicy:
    """风险级驱动审批策略（替换关键词启发式，AUD-003）。

    两种「已授权」语义**必须分开**（MAJOR-1）：

    - ``write_authorized=True``：**整体**免审批（通道配置显式关闭审批 / Dry Run）。
      只有这两条产品路径可以整体放行。
    - ``authorized_calls=[...]``：**审批单范围**内的免审批（批准后的重放）。审批范围
      严格等于审批单明确列出的那次工具调用（工具名 + call_id + 参数指纹）；模型在
      后续轮次请求的**未列出**工具（哪怕同任务）一律重新挂起，绝不因为「任务已批准
      过」就扩大到整个任务。

    两者同时存在时以范围为准（scope 优先，更严格）。
    """

    def __init__(
        self,
        *,
        write_authorized: bool = False,
        require_for: Iterable[str] = APPROVAL_REQUIRED_RISKS,
        authorized_calls: Iterable[Mapping[str, Any]] | None = None,
    ) -> None:
        self.write_authorized = bool(write_authorized)
        self.require_for = frozenset(normalize_risk_level(item) for item in require_for)
        self.authorized_calls: list[dict[str, Any]] = [
            dict(item) for item in (authorized_calls or []) if isinstance(item, Mapping)
        ]
        # 无法规范化的「已批准调用」一律不进授权集合（fail-closed）：宁可重新挂起，
        # 也绝不让一个类型可疑的调用因为序列化兜底而免审执行。
        self._authorized_fingerprints = frozenset(
            fingerprint
            for fingerprint in (
                try_call_fingerprint(item) for item in self.authorized_calls
            )
            if fingerprint
        )

    @property
    def scoped(self) -> bool:
        """本次执行是否处于「审批单范围」模式（批准后重放）。"""
        return bool(self.authorized_calls)

    def allows_call(self, call: Any) -> bool:
        """该调用是否**就是**审批单里列出的那一次（工具 + call_id + 规范化参数）。"""
        fingerprint = try_call_fingerprint(call)
        return fingerprint is not None and fingerprint in self._authorized_fingerprints

    def required_risk(self, spec: Any, call: Any | None = None) -> str | None:
        """该工具是否必须在执行前挂起？返回需要审批的风险级，或 ``None``（直通）。"""
        level = tool_risk_level(spec)
        if level not in self.require_for:
            return None
        if self.scoped:
            # 审批范围 = 审批单列出的具体调用；未列出 → 重新挂起（不看 write_authorized）。
            if call is not None and self.allows_call(call):
                return None
            return level
        if self.write_authorized:
            return None
        return level

    def describe(self) -> dict[str, Any]:
        return {
            "write_authorized": self.write_authorized,
            "require_for": sorted(self.require_for),
            "scoped": self.scoped,
            "authorized_tools": [str(item.get("name") or "") for item in self.authorized_calls],
        }


def pending_tool_payload(
    call: Any, risk_level: str, *, spec: Any | None = None
) -> dict[str, Any]:
    """把一次待审批的工具调用固化成可持久化结构（批准后按原样重放）。

    ``id`` 必须保留：Runner 重放时用它把工具结果回填到同一段对话的
    ``tool_call_id`` 上，模型才能把「批准后真实写入的结果」当成工具输出继续作答
    （AUD-001 闭环的关键）。
    """
    name = getattr(call, "name", None) or (call.get("name") if isinstance(call, dict) else "") or ""
    call_id = getattr(call, "id", None) or (call.get("id") if isinstance(call, dict) else "") or ""
    arguments = getattr(call, "arguments", None)
    if arguments is None and isinstance(call, dict):
        arguments = call.get("arguments")
    payload: dict[str, Any] = {
        "id": str(call_id or ""),
        "name": str(name),
        "arguments": dict(arguments or {}),
        "risk_level": normalize_risk_level(risk_level),
    }
    if spec is not None:
        payload["description"] = str(getattr(spec, "description", "") or "")[:500]
    return payload


def describe_risk(level: str) -> str:
    """风险级的中文说明（回执文案用，用户能看懂为什么要审批）。"""
    return {
        RISK_READ_ONLY: "只读",
        RISK_BUSINESS_WRITE: "业务写（会改变业务数据）",
        RISK_PRIVILEGED: "高危（需人工确认）",
    }.get(normalize_risk_level(level), "业务写（会改变业务数据）")


# ---------------------------------------------------------------------------
# 审批凭据绑定（MINOR-1）：``approved_tool_calls`` 不得被内网调用方自造
# ---------------------------------------------------------------------------
#: 审批凭据签名密钥（跨进程部署时由运维显式配置；未配置则用**本进程随机密钥**，
#: 外部调用方即使持有 Runtime 内网令牌也无法伪造——凭据只能在进程内由审批状态机签发）。
APPROVAL_SIGNING_KEY_ENV = "FA_APPROVAL_SIGNING_KEY"
_EPHEMERAL_SIGNING_KEY: bytes | None = None


def approval_signing_key() -> bytes:
    """审批凭据签名密钥。

    **刻意不派生自 ``FA_RUNTIME_INTERNAL_TOKEN``**：否则令牌泄露即可伪造已批准调用，
    MINOR-1 的缺陷依旧成立。未配置密钥时用每进程随机密钥（fail-closed）：
    只有本进程内的审批状态机（``ApprovalStore.decide`` → ``WeComChannel.approve``）
    能签发，跨进程部署需要显式配置同一个 ``FA_APPROVAL_SIGNING_KEY``。
    """
    global _EPHEMERAL_SIGNING_KEY
    configured = str(os.environ.get(APPROVAL_SIGNING_KEY_ENV) or "").strip()
    if configured:
        return configured.encode("utf-8")
    if _EPHEMERAL_SIGNING_KEY is None:
        _EPHEMERAL_SIGNING_KEY = secrets.token_bytes(32)
    return _EPHEMERAL_SIGNING_KEY


# ---------------------------------------------------------------------------
# 调用指纹与审批凭据（MINOR-1 / R2 MAJOR-N1）：规范化必须彻底，否则等效写法可绕过绑定
# ---------------------------------------------------------------------------
#: 字段别名：审批单（Runtime 自己固化）与请求体（调用方/Console）可能用不同键名表达
#: **同一语义**。别名必须归一到同一个规范形态，否则「换个键名」就能让指纹/凭据失配
#: （安全侧表现为误拦，反向则可能让不同动作撞同一指纹）。
_NAME_KEYS: tuple[str, ...] = ("name", "tool_name")
_ID_KEYS: tuple[str, ...] = ("id", "call_id", "tool_call_id")
_ARGUMENT_KEYS: tuple[str, ...] = ("arguments", "args")
#: 嵌套深度上限：参数是 JSON，正常业务不会超过；超限一律拒绝（fail-closed）。
_MAX_CANONICAL_DEPTH = 32


class CallFingerprintError(ValueError):
    """工具调用无法规范化（类型不可信/别名冲突/嵌套异常）→ 绑定校验必须 fail-closed。

    「无法规范化」绝不允许退化成「看起来不同但放行」：审批范围判定按「不是审批单里的
    调用」处理（重新挂起），凭据校验直接判失败（403）。
    """


def strict_bool(value: Any) -> bool | None:
    """严格布尔判定（R2 MINOR-N2）：只有真正的 ``True``/``False`` 才算声明。

    ``"false"``、``"0"``、``1``、``0``、``None`` 等一律视为**未声明**（``None``），
    由调用方按 fail-closed 处理。旧实现用 ``bool(...)`` 强转，于是 MCP 声明
    ``"_meta": {"read_only": "false"}``（字符串）会被当成「只读」→ 免审批执行。
    """
    if value is True or value is False:
        return value
    return None


def _declared_field(call: Mapping[str, Any], keys: Sequence[str], label: str) -> Any:
    """在别名键里取唯一值；多个别名同时给出且不一致 → 冲突（fail-closed）。"""
    found: list[tuple[str, Any]] = []
    for key in keys:
        if key not in call:
            continue
        value = call.get(key)
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        found.append((key, value))
    if not found:
        return None
    first_key, first = found[0]
    for key, value in found[1:]:
        if value != first:
            raise CallFingerprintError(
                f"{label}字段别名冲突：{first_key}={first!r} 与 {key}={value!r}"
            )
    return first


def _canonical_value(value: Any, *, depth: int = 0) -> Any:
    """把参数值规范化成**类型确定**的 JSON 形态（嵌套逐层展开）。

    - 字典：键必须是字符串，递归展开后按名字排序（JSON 序列化时 ``sort_keys`` 生效）；
    - 列表/元组：递归展开；
    - 数字统一（``1.0`` → ``1``）但**不跨类型合并**（``100`` ≠ ``"100"`` ≠ ``True``）；
    - ``NaN``/``Infinity``、``Decimal``/``set``/``bytes`` 等无法可靠序列化的类型 →
      :class:`CallFingerprintError`（fail-closed，绝不 ``default=str`` 强转成同一指纹）。
    """
    if depth > _MAX_CANONICAL_DEPTH:
        raise CallFingerprintError("工具参数嵌套过深（疑似递归/攻击）")
    if value is None or isinstance(value, str):
        return value
    # bool 必须在 int 之前判断（Python 里 True 是 int 的子类）
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            raise CallFingerprintError("工具参数含 NaN/Infinity，无法规范化")
        return int(value) if value.is_integer() else value
    if isinstance(value, Mapping):
        canonical: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise CallFingerprintError(f"参数字典的键必须是字符串：{key!r}")
            canonical[key] = _canonical_value(item, depth=depth + 1)
        return canonical
    if isinstance(value, (list, tuple)):
        return [_canonical_value(item, depth=depth + 1) for item in value]
    raise CallFingerprintError(f"工具参数含不可规范化类型：{type(value).__name__}")


def canonical_call(call: Any) -> dict[str, Any]:
    """把一次工具调用规范化成唯一形态：``{name, call_id, arguments}``。

    别名归一（``tool_name``/``call_id``/``args``…）+ 参数规范化，二者缺一都会被
    「换个写法」绕过（R2 MAJOR-N1：真实写、无审批记录）。
    """
    if isinstance(call, Mapping):
        name = _declared_field(call, _NAME_KEYS, "工具名")
        call_id = _declared_field(call, _ID_KEYS, "call_id")
        raw_arguments = _declared_field(call, _ARGUMENT_KEYS, "参数")
    else:
        name = getattr(call, "name", None)
        call_id = getattr(call, "id", None)
        raw_arguments = getattr(call, "arguments", None)
    if raw_arguments is None:
        raw_arguments = {}
    if not isinstance(raw_arguments, Mapping):
        raise CallFingerprintError(
            f"工具参数必须是对象：{type(raw_arguments).__name__}"
        )
    return {
        "name": "" if name is None else str(name),
        "call_id": "" if call_id is None else str(call_id),
        "arguments": _canonical_value(dict(raw_arguments)),
    }


def canonical_calls(calls: Iterable[Any]) -> list[dict[str, Any]]:
    """把一批「已获批准的调用」规范化成唯一形态（**校验与执行同一口径**）。

    R3 MAJOR-N1（安全）：规范化若只落在指纹计算（校验边界），执行边界仍按原始键名
    取值，同一份请求就会有**两种解释** —— ``args`` 别名校验通过、执行端 ``arguments``
    取到 ``None`` → 以空参数真实写；``tool_call_id`` 别名让执行端合成 ``approved-N``
    作幂等键 → 同一审批单 + 同一凭据可重复真实写。因此边界处只保留规范形态
    （``{name, call_id, arguments}``），下游不得再读原始键名。

    任何无法规范化的条目（非 Mapping / 别名冲突 / 参数类型不可序列化 / 嵌套过深）
    一律抛 :class:`CallFingerprintError`（fail-closed），调用方据此拒绝整个请求，
    绝不允许「裸拷贝后放行」。
    """
    canonical: list[dict[str, Any]] = []
    for index, call in enumerate(calls):
        if not isinstance(call, Mapping):
            raise CallFingerprintError(
                f"第 {index} 条已批准调用不是对象：{type(call).__name__}"
            )
        canonical.append(canonical_call(call))
    return canonical


def call_fingerprint(call: Any) -> str:
    """一次工具调用的指纹（工具名 + call_id + 规范化参数）。

    审批范围与凭据都绑定它；规范化失败时抛 :class:`CallFingerprintError`，
    由调用方按 fail-closed 处理（不允许 ``default=str`` 之类的强转兜底）。
    """
    canonical = json.dumps(
        canonical_call(call),
        sort_keys=True,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def try_call_fingerprint(call: Any) -> str | None:
    """规范化失败时返回 ``None``（调用方据此拒绝/重新挂起，而不是放行）。"""
    try:
        return call_fingerprint(call)
    except CallFingerprintError as exc:
        logger.warning("工具调用无法规范化，按未绑定处理：%s", exc)
        return None


def _credential_message(approval_id: str, calls: Iterable[Mapping[str, Any]]) -> bytes:
    ordered = sorted(call_fingerprint(call) for call in calls)
    canonical = json.dumps(
        {"approval_id": str(approval_id or ""), "calls": ordered},
        sort_keys=True,
        ensure_ascii=False,
    )
    return canonical.encode("utf-8")


def issue_approval_credential(
    approval_id: str, calls: Iterable[Mapping[str, Any]], *, secret: bytes | None = None
) -> str:
    """签发审批凭据（HMAC-SHA256：审批单号 + 这批调用的指纹序列）。

    只由审批状态机在「人已批准」时签发；Runtime 执行前必须校验，因此**内网令牌持有者
    无法再自造「已批准调用」**（P21）。调用无法规范化时抛 :class:`CallFingerprintError`
    ——签不出凭据也就无法被免审执行（fail-closed）。
    """
    key = secret if secret is not None else approval_signing_key()
    return hmac.new(key, _credential_message(approval_id, calls), hashlib.sha256).hexdigest()


def verify_approval_credential(
    approval_id: str,
    calls: Iterable[Mapping[str, Any]],
    credential: str,
    *,
    secret: bytes | None = None,
) -> bool:
    """校验审批凭据：审批单号非空、调用非空、HMAC 与工具/参数指纹一一对应。

    任何无法规范化的调用 → ``False``（fail-closed）：宁可拒绝/重新挂起，也绝不
    因为「序列化兜底」把未审批的调用放行。
    """
    items = [call for call in calls if isinstance(call, Mapping)]
    if not str(approval_id or "").strip() or not items:
        return False
    presented = str(credential or "").strip()
    if not presented:
        return False
    try:
        expected = issue_approval_credential(approval_id, items, secret=secret)
    except CallFingerprintError as exc:
        logger.warning("审批凭据校验失败（调用无法规范化）：%s", exc)
        return False
    return hmac.compare_digest(expected, presented)


__all__ = [
    "APPROVAL_REQUIRED_RISKS",
    "APPROVAL_SIGNING_KEY_ENV",
    "RISK_BUSINESS_WRITE",
    "RISK_LEVELS",
    "RISK_ORDER",
    "RISK_PRIVILEGED",
    "RISK_READ_ONLY",
    "CallFingerprintError",
    "ToolApprovalPolicy",
    "approval_signing_key",
    "call_fingerprint",
    "canonical_call",
    "canonical_calls",
    "describe_risk",
    "highest_risk",
    "issue_approval_credential",
    "normalize_risk_level",
    "pending_tool_payload",
    "resolve_declared_risk",
    "risk_requires_approval",
    "strict_bool",
    "tool_risk_level",
    "try_call_fingerprint",
    "verify_approval_credential",
]
