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
   字段就变成免审批）。**工具定义整体缺失**（``spec is None``，例如 Schema 被上下文
   预算裁掉）一律按 ``privileged`` 处理（MAJOR-N2）。

   **风险级来源 = 服务端权威注册表，不是模型可见的工具 Schema**（MAJOR-N2）：上下文
   预算只决定「模型能看见哪些工具」，审批门控用 :func:`authoritative_risk_level` 解析的
   权威表（内置工具表 + MCP 存储 ``risk_level``），spec 被裁掉不会把 privileged 工具
   降级成免审批；未知工具 ``fail-closed`` 到 ``privileged``。
2. :class:`ToolApprovalPolicy` 决定「本次执行里某个工具是否必须挂起待审批」：
   ``write_authorized=True`` 表示**这一次执行**已经拿到写授权（人已批准整单，或通道显式关闭了
   审批开关），此时不再重复挂起 ``business_write``。**例外（t_a7e0a397 / BLOCKER-1）**：

   - ``privileged``（如内置 ``local_exec``）**每次工具调用都必须人工审批** ——
     既不因「通道关闭审批」直通，也不因「本任务已批准过一次」直通。放行的唯一条件是该
     调用 **在内容上与** ``approved_calls`` 里记录的凭据一致（``call_id`` + 工具名 +
     规范化参数指纹），即「人真正看过并批准的那一次调用」；
   - DryRun（``dry_run``，写被 mock）同样例外：没有真实副作用可审批。

   旧实现用一个**布尔** ``approved_calls`` 表达「人已批准」（该名字如今改指「id → 内容指纹」
   的凭据表），那是**整个 run 的全局开关**：
   一次批准之后，模型在同一次执行的后续轮次里继续发出的新 ``local_exec`` 调用
   （新的 ``call_id``）既不进审批队列也不留回执 —— 实测「1 次批准 → 命令真实执行 3 次」
   （审查报告 BLOCKER-1，P2）。现在收敛为 call_id 集合，审批粒度 = 每次工具调用。

3. :func:`pending_tool_payload` 把待审批的工具调用固化成可持久化/可回执的结构，
   批准后由 Runner 按**原始 call_id 与参数**重放（结果才能回到同一段对话里）。

**审批凭据绑定「那一次调用的内容」，而不是模型可控制的 ``call_id`` 字符串**（R2 MAJOR-N1）：

- 凭据 = ``call_id → approval_digest(工具名, 规范化参数)``（:func:`approval_digest`）。
  ``required_risk`` 只有 ``call_id`` 命中**且本次调用的内容指纹与之相同**时才放行；
  ``call_id`` 相同但参数/工具名变了（典型：已批准的调用在执行前被拒，模型「重试」时复用
  同一个 id 改正参数）→ **重新挂起待审批**，并记一条 WARN（``approved call_id reused
  with different arguments``）。审批人看到的是新参数，实际执行的也只能是新参数。
- **一次性消费**：:meth:`ToolApprovalPolicy.consume_approved` 在重放后把该 ``call_id``
  的凭据标为已消费（Runner 在 ``_replay_approved_calls`` 里对每个重放调用做这件事）。
  语义 = 「一张凭据只换一次执行尝试」：**无论这次执行成功、执行前失败（如 ``workdir``
  非法，属于 ``NO_EFFECT_ERROR_CODES``，效果账本会把条目删掉允许重试）还是被工具拒绝，
  凭据都已被消费**，模型后续再发同一个 ``call_id`` 一律重新挂起，必须再有人批准
  （同参重放记 ``credential was consumed``，换参复用记 ``different arguments``，
  两条 WARN 都可审计）。策略对象是**每请求新建**的，消费不跨请求：下一次批准会带来新凭据。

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

logger = logging.getLogger(__name__)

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
    """从 ``ToolSpec``（或任何带 ``risk_level``/``read_only`` 的对象）取风险级。

    Mapping（例如 Runner 里没有 spec 时的兜底 ``{"read_only": False}``）同样支持；
    缺失字段一律 fail-closed 到 ``business_write``。

    ``spec is None``（工具**完全找不到定义**）→ fail-closed 到**最高风险**
    ``privileged``：调用方要么给出权威注册表，要么按未声明的高危工具处理
    （MAJOR-N2：上下文预算可能裁掉工具 Schema，绝不能让「看不到定义」= 「只读/业务写」）。
    """
    if spec is None:
        return RISK_PRIVILEGED
    if isinstance(spec, Mapping):
        return normalize_risk_level(
            spec.get("risk_level"), read_only=spec.get("read_only")
        )
    level = getattr(spec, "risk_level", None)
    read_only = getattr(spec, "read_only", None)
    return normalize_risk_level(level, read_only=read_only if read_only is not None else False)


def authoritative_risk_level(
    name: Any,
    *,
    registry: Mapping[str, str] | None = None,
    spec: Any | None = None,
) -> str:
    """**服务端权威**风险级：注册表优先，其次工具定义，缺失一律 ``privileged``。

    MAJOR-N2（security）：审批门控**不得**依赖 ``RunRequest.tool_specs`` ——
    那份列表可能被上下文预算裁剪（``runtime.context_budget.fit_context``），
    工具 Schema 被裁掉后如果按「没有 spec = business_write」处理，写授权上下文
    （审批通过后的重放天然 ``write_authorized=True``）里就会直通执行
    （``local_exec`` 这类 privileged 工具免审批）。

    - ``registry``：服务端构造的「工具名 → 风险级」权威表（内置工具表 + MCP 存储
      ``risk_level``），**不受预算裁剪影响**；
    - 注册表命中但取值非法 → ``privileged``（fail-closed，绝不因脏数据降级）；
    - 注册表未命中 → 用工具定义（``spec``）；
    - 两者都没有（工具未声明/未发现）→ ``privileged``（未知工具一律当高危）。
    """
    key = str(name or "")
    if registry and key in registry:
        raw = str(registry.get(key) or "").strip().lower()
        return raw if raw in RISK_LEVELS else RISK_PRIVILEGED
    if spec is not None:
        return tool_risk_level(spec)
    return RISK_PRIVILEGED



def risk_requires_approval(risk_level: str) -> bool:
    return normalize_risk_level(risk_level) in APPROVAL_REQUIRED_RISKS


def _canonical_arguments(value: Any) -> Any:
    """把工具参数归一成**可稳定序列化**的结构（嵌套 Mapping/序列递归处理）。

    模型发出的参数是 JSON 值；非 JSON 值一律 ``str()`` 兜底，保证指纹永远算得出来
    （算不出来就等于「无法校验内容」→ 只能靠调用方，绝不可接受）。
    """
    if isinstance(value, Mapping):
        return {str(key): _canonical_arguments(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_canonical_arguments(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def approval_digest(name: Any, arguments: Any) -> str:
    """审批凭据的内容指纹：**工具名 + 规范化参数**（键序/空白无关）。

    同一份参数无论键序怎么排、是否带空白，指纹都相同（``sort_keys`` + 紧凑分隔符）；
    工具名或任一参数值变了 → 指纹必变。审批放行只认「指纹相同」，不认 ``call_id`` 字符串
    （R2 MAJOR-N1：``call_id`` 由模型控制，可被复用换参）。
    """
    payload = {
        "name": str(name or ""),
        "arguments": _canonical_arguments(arguments if arguments is not None else {}),
    }
    canonical = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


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

    ``auto_approve_tools``（t_ad5ccbad）：管理员在**生效配置**里显式打开免审批的工具
    （当前仅 ``local_exec``，经 ``tools.local_exec.auto_approve=true`` 配置）。它只
    放宽「执行前审批挂起」这一步，不改变风险级、不改变审计落盘、不改变其它 privileged
    工具；集合由服务端从配置派生，请求体无法声明。

    凭据另有「一次性」语义（``consume_approved``）：重放后凭据立即失效，模型后续再发
    同一个 ``call_id``（同参或换参）都必须重新审批。``call_id`` 只是索引，凭据内容绑定
    「工具名 + 规范化参数」（``approval_digest`` / 审批单范围指纹二选一命中即算批准）。
    调用入参统一走 :func:`canonical_call` 规范化（R3/R4：校验与执行同一口径）。
    """

    def __init__(
        self,
        *,
        write_authorized: bool = False,
        require_for: Iterable[str] = APPROVAL_REQUIRED_RISKS,
        approved_calls: Mapping[str, str] | None = None,
        authorized_calls: Iterable[Mapping[str, Any]] | None = None,
        dry_run: bool = False,
        privileged_always: bool = True,
        auto_approve_tools: Iterable[str] | None = None,
    ) -> None:
        self.write_authorized = bool(write_authorized)
        self.require_for = frozenset(normalize_risk_level(item) for item in require_for)
        # t_ad5ccbad：**服务端配置派生**的免审批工具名集合（当前仅 ``local_exec``）。
        # 只由 ``runtime.service._prepare`` 按生效配置 ``tools.local_exec.auto_approve``
        # 构造；请求体没有任何字段能写入这里 —— 否则等于「调用方自证免审批」，
        # 与 R1/R2 的 BLOCKER 同效。名称为空/非字符串一律丢弃（fail-closed）。
        self.auto_approve_tools: frozenset[str] = frozenset(
            str(item).strip()
            for item in (auto_approve_tools or ())
            if str(item or "").strip()
        )
        # MAJOR-1（审批范围）：``authorized_calls`` = 审批单**明确列出**的那几次调用。
        # R3 MAJOR-N1（调和后唯一口径）：入参在这里立即规范化成 ``{name, call_id,
        # arguments}``，校验边界与执行边界看到的是同一份调用；无法规范化的一律不进
        # 授权集合（fail-closed：宁可重新挂起，也不让可疑类型靠序列化兜底免审）。
        self.authorized_calls: list[dict[str, Any]] = []
        for index, item in enumerate(authorized_calls or []):
            try:
                self.authorized_calls.append(canonical_call(item))
            except CallFingerprintError as exc:
                logger.warning(
                    "已批准调用无法规范化，不进入审批范围：index=%s error=%s", index, exc
                )
        #: 审批单范围指纹（工具名 + call_id + 规范化参数）—— ``allows_call`` 的唯一口径。
        self._authorized_fingerprints = frozenset(
            fingerprint
            for fingerprint in (
                try_call_fingerprint(item) for item in self.authorized_calls
            )
            if fingerprint
        )
        #: ``call_id → 该 id 下所有已批准调用指纹``（一次性消费按 id 精确到内容）。
        self._fingerprints_by_call_id: dict[str, set[str]] = {}
        for item in self.authorized_calls:
            if item["call_id"]:
                self._fingerprints_by_call_id.setdefault(item["call_id"], set()).add(
                    call_fingerprint(item)
                )
        #: BLOCKER-1 + R2 MAJOR-N1：``call_id → approval_digest(工具名, 规范化参数)``。
        #: 显式传入的摘要优先（既有调用方）；审批单列出的调用按同一口径派生 ——
        #: ``call_id`` 命中但内容变了 → 重新挂起（不能「复用已批准的 id 换参数」）。
        self.approved_calls: dict[str, str] = {
            str(call_id): str(digest)
            for call_id, digest in (approved_calls or {}).items()
            if str(call_id or "").strip() and str(digest or "").strip()
        }
        for item in self.authorized_calls:
            if item["call_id"]:
                self.approved_calls.setdefault(
                    item["call_id"], approval_digest(item["name"], item["arguments"])
                )
        #: 已被重放消费掉的凭据（一次性，见 :meth:`consume_approved`）。
        #: ``consumed_call_ids`` 供审计/回执；指纹集合覆盖「无 call_id」的调用。
        self.consumed_call_ids: set[str] = set()
        self._consumed_fingerprints: set[str] = set()
        self.dry_run = bool(dry_run)
        self.privileged_always = bool(privileged_always)

    @property
    def scoped(self) -> bool:
        """本次执行是否处于「审批单范围」模式（批准后重放）。"""
        return bool(self.authorized_calls)

    def allows_call(self, call: Any) -> bool:
        """该调用是否**就是**审批单里列出的那一次（工具 + call_id + 规范化参数）。

        只回答「在审批范围内」；凭据是否已被消费由 :meth:`required_risk` 判定。
        无法规范化的调用 → ``False``（fail-closed）。
        """
        fingerprint = try_call_fingerprint(call)
        return fingerprint is not None and fingerprint in self._authorized_fingerprints

    def _holds_approval(
        self,
        *,
        call_id: str,
        name: Any,
        arguments: Any,
        fingerprint: str | None,
    ) -> bool:
        """该调用是否持有**未消费**的审批凭据（内容绑定 + 一次性）。

        两条凭据来源共用同一判定，任一命中即视为「人批准过这一条内容」：

        - ``approved_calls``（``call_id → approval_digest(工具名, 参数)``）；
        - 审批单范围指纹（含 ``call_id``，R4 单一规范化）。

        不通过时按原因留 WARN（换参复用 / 已消费重放），便于事后审计追查。
        """
        if call_id and call_id in self.approved_calls:
            stored = self.approved_calls[call_id]
            current = approval_digest(name, arguments)
            if stored != current:
                logger.warning(
                    "approved call_id reused with different arguments: "
                    "call_id=%s tool=%s approved_digest=%s current_digest=%s "
                    "-> approval required again",
                    call_id,
                    name,
                    stored[:12],
                    current[:12],
                )
                return False
            if call_id in self.consumed_call_ids:
                logger.warning(
                    "approved call_id reused after its approval credential was "
                    "consumed: call_id=%s tool=%s -> approval required again",
                    call_id,
                    name,
                )
                return False
            return True
        if fingerprint is not None and fingerprint in self._authorized_fingerprints:
            if fingerprint in self._consumed_fingerprints:
                logger.warning(
                    "approved call reused after its approval credential was "
                    "consumed: call_id=%s tool=%s -> approval required again",
                    call_id,
                    name,
                )
                return False
            return True
        return False

    def required_risk(
        self,
        spec: Any,
        call: Any | None = None,
        *,
        call_id: str | None = None,
        name: Any = None,
        arguments: Any = None,
        risk_level: str | None = None,
    ) -> str | None:
        """该工具调用是否必须在执行前挂起？返回需要审批的风险级，或 ``None``（直通）。

        两种调用形态等价（R4 调和后以**规范化调用**为准，字段形态保留给既有调用方）：

        - ``required_risk(spec, call)``：``call`` 是工具调用（``ToolCall`` / Mapping，
          别名键 ``tool_name``/``call_id``/``args`` 同样识别）；
        - ``required_risk(spec, call_id=..., name=..., arguments=...)``：按字段给出。

        ``risk_level``（MAJOR-N2）：调用方给出的**权威风险级**（服务端注册表解析结果）。
        给了就用它，``spec`` 只在缺失时兜底 —— 上下文预算裁剪 ``tool_specs`` 不会改变
        审批门控。不给则退回工具定义，定义缺失 → ``privileged``（fail-closed）。

        ``privileged``（``privileged_always``）只有「人批准过这一条内容」且凭据**未被
        消费**时才直通；范围模式（``scoped``）下未列出的调用一律重新挂起。
        """
        if risk_level is not None:
            text_level = str(risk_level).strip().lower()
            # 权威取值非法 → fail-closed 最高风险（不因脏数据降级为 business_write）
            level = text_level if text_level in RISK_LEVELS else RISK_PRIVILEGED
        else:
            level = tool_risk_level(spec)
        if level not in self.require_for:
            return None
        canonical: dict[str, Any] | None = None
        if call is not None:
            try:
                canonical = canonical_call(call)
            except CallFingerprintError as exc:
                # 不可规范化的调用不可信：既不在审批范围、也签不出凭据 → 一律挂起。
                logger.warning("工具调用无法规范化，按未批准处理：%s", exc)
                return level
            call_name = canonical["name"]
            bare_call_id = canonical["call_id"]
            call_arguments = canonical["arguments"]
            fingerprint = call_fingerprint(canonical)
        else:
            call_name = "" if name is None else str(name)
            bare_call_id = str(call_id or "").strip()
            call_arguments = arguments if arguments is not None else {}
            fingerprint = None
        # t_ad5ccbad：管理员显式打开免审批开关的工具（仅 ``local_exec``）直接放行。
        # 该集合只来自服务端生效配置，**不是**请求体声明；其它 privileged 工具
        # （``http_request_write`` 等）不在此集合内，仍按原逻辑挂起。
        if call_name and call_name in self.auto_approve_tools:
            return None
        if self._holds_approval(
            call_id=bare_call_id,
            name=call_name,
            arguments=call_arguments,
            fingerprint=fingerprint,
        ):
            return None
        if level == RISK_PRIVILEGED and self.privileged_always:
            if self.dry_run:
                return None
            return level
        if self.scoped:
            return level
        if self.write_authorized:
            return None
        return level

    def consume_approved(self, call: Any) -> bool:
        """一次性消费审批凭据（重放后调用，返回是否真的消费掉）。

        ``call`` 可以是 ``call_id`` 字符串（按 id 核销），也可以是**调用本身**
        （``ToolCall`` / 规范形态 ``{name, call_id, arguments}``，按内容指纹精确核销，
        连没有 ``call_id`` 的调用也不会漏）。语义见模块文档：一张凭据只换**一次执行
        尝试**。无论重放结果如何（成功 / 执行前失败 / 被拒），凭据都不再有效 —— 模型
        后续再发同一个 ``call_id`` 必须重新审批。凭据本身留在 ``approved_calls`` /
        审批范围内（仅供审计区分「同参重放」与「换参复用」），放行判定同时看
        ``consumed_call_ids`` 与 ``_consumed_fingerprints``。
        """
        key = ""
        fingerprint: str | None = None
        if isinstance(call, str):
            key = call.strip()
        else:
            try:
                canonical = canonical_call(call)
            except CallFingerprintError:
                return False
            key = canonical["call_id"]
            fingerprint = call_fingerprint(canonical)
        if not key and fingerprint is None:
            return False
        consumed = False
        if key and key in self.approved_calls and key not in self.consumed_call_ids:
            self.consumed_call_ids.add(key)
            consumed = True
        for known in self._fingerprints_by_call_id.get(key, ()):
            if known not in self._consumed_fingerprints:
                self._consumed_fingerprints.add(known)
                consumed = True
        if (
            fingerprint is not None
            and fingerprint not in self._consumed_fingerprints
            and fingerprint in self._authorized_fingerprints
        ):
            self._consumed_fingerprints.add(fingerprint)
            consumed = True
        return consumed

    def describe(self) -> dict[str, Any]:
        return {
            "write_authorized": self.write_authorized,
            "require_for": sorted(self.require_for),
            "write_authorized": self.write_authorized,
            "require_for": sorted(self.require_for),
            "privileged_always": self.privileged_always,
            "approved_call_ids": sorted(self.approved_calls),
            "consumed_call_ids": sorted(self.consumed_call_ids),
            "dry_run": self.dry_run,
            "scoped": self.scoped,
            "auto_approve_tools": sorted(self.auto_approve_tools),
            "authorized_tools": [str(item.get("name") or "") for item in self.authorized_calls],
        }


def pending_tool_payload(
    call: Any,
    risk_level: str,
    *,
    spec: Any | None = None,
    reasoning_content: str | None = None,
    source: str | None = None,
) -> dict[str, Any]:
    """把一次待审批的工具调用固化成可持久化结构（批准后按原样重放）。

    ``id`` 必须保留：Runner 重放时用它把工具结果回填到同一段对话的
    ``tool_call_id`` 上，模型才能把「批准后真实写入的结果」当成工具输出继续作答
    （AUD-001 闭环的关键）。

    ``reasoning_content``（可选）：DeepSeek 等思考模式要求把上一轮 assistant 的
    ``reasoning_content`` 原样回传，否则重放轮可能 400。审批单只做**透传**
    （不参与指纹/审批语义），空值不落键，避免污染既有回执契约。

    ``source``（可选，MINOR-2）：调用来自哪里 —— ``text_fallback`` 表示这是模型写在
    ``content`` 文本里的调用、由兜底解析器认出来的。审批人看到后知道「这是文本解析
    来的、不是模型原生 tool_calls」，避免把文档示例当成真实调用去批。它同样**不参与**
    指纹与审批语义。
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
    if reasoning_content:
        payload["reasoning_content"] = str(reasoning_content)
    if source:
        payload["source"] = str(source)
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
    "approval_digest",
    "approval_signing_key",
    "authoritative_risk_level",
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
