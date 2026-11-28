"""Node / Runtime 注册与管理路由（CM-001~005 的 M1 部分，需求 §7.3）。"""

from __future__ import annotations

import json
import logging
import re
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Header, Query, Request
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from console.api.deps import DbSession, PrincipalDep, client_ip, request_id
from console.api.errors import ApiError
from console.api.responses import ok, page
from console.api.schemas import (
    AuditEventOut,
    DataEnvelope,
    EnrollmentOut,
    NodeCreate,
    NodeOut,
    PageEnvelope,
    RuntimeCreate,
    RuntimeFilterOptionsOut,
    RuntimeLogOut,
    RuntimeOut,
    RuntimePurgeOut,
    RuntimeTagsOut,
    RuntimeTagsUpdate,
    RuntimeTagSummaryOut,
)
from console.db.json import json_text
from console.db.models import (
    AuditEvent,
    ConfigAssignment,
    ConfigVersion,
    ControlMessage,
    DeviceCredential,
    EnrollmentToken,
    MetricSample,
    Node,
    Operation,
    OperationEvent,
    Runtime,
    RuntimeGroup,
    RuntimeGroupMember,
    RuntimeTag,
    SecretBinding,
    TestRun,
)
from console.security.rbac import resolve_node_scope_chain, resolve_runtime_scope_chain
from console.services import (
    confirmation_service,
    deprovision_service,
    node_telemetry_service,
    runtime_service,
)
from console.services.audit_service import NO_PRIOR_VALUE, record_audit
from shared.protocols import enrollment as enrollment_protocol
from shared.protocols.roles import SCOPE_RUNTIME, Permission

router = APIRouter(tags=["fleet"])

logger = logging.getLogger("flashagent.console.api.fleet")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _json_list(raw: str | None) -> list[str]:
    """``*_json`` 列是 TEXT 存储的 JSON 数组；坏值按空集处理，不让 DTO 组装失败。"""
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return [str(item) for item in value] if isinstance(value, list) else []


def _json_model(raw: str | None) -> str | None:
    """从配置 body / ``applied_config_json`` 里取 ``provider.model``。

    坏 JSON、缺字段、空字符串都按「未知模型」处理（返回 None），列表组装不因脏数据失败。
    """
    if not raw:
        return None
    try:
        body = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(body, dict):
        return None
    provider = body.get("provider")
    if not isinstance(provider, dict):
        return None
    model = provider.get("model")
    if isinstance(model, str) and model.strip():
        return model.strip()
    return None


def _model_expression(target):
    """``model`` 维度的**筛选侧**解析表达式（与展示侧同一条优先级）。

    CM-003 R1 审查 MAJOR-1：``model`` 是**单值**维度（「这台机器跑什么模型」）。
    此前筛选用 ``applied == v OR desired == v``（并集）、展示用 ``applied or desired``
    （优先），于是处于漂移态（applied=m-large / desired=m-small，新版本已下发未应用）的
    同一台机器**同时命中两个 model 筛选值**，且筛出来的行回显的是另一个值 —— 与维度语义
    和修复日志自称的口径都不符。

    统一口径 = 「已上报 applied 配置优先，其次期望版本 body」，两侧共用这条优先级：

    - 展示侧：``_json_model(applied_config_json) or _json_model(desired.body_json)``；
    - 筛选侧：本表达式 → ``coalesce(nullif(trim(applied),''), nullif(trim(desired),''))``。

    ``nullif(trim(x), '')`` 与 ``_json_model`` 的 ``strip()`` + 「空串视为未知」同口径，
    避免 ``"  m-x "``/``""`` 这类脏值在两侧得出不同结论。

    「按目标模型（desired）预筛」若将来确有产品需求，必须另开独立参数名（如
    ``desired_model=``）并在契约中明示 —— 不能与单值 ``model`` 混用同一口径。
    """
    applied = json_text(target, Runtime.applied_config_json, "provider", "model")
    desired = json_text(target, ConfigVersion.body_json, "provider", "model")
    return func.coalesce(
        func.nullif(func.trim(applied), ""), func.nullif(func.trim(desired), "")
    )


# --- CM-003 列表筛选/排序 ---
#: 与 ``fa_runtimes.status`` CHECK 约束同口径。
_RUNTIME_STATUSES = ("pending", "online", "degraded", "offline", "revoked")
#: 排序白名单（列映射，而不是把用户输入拼进 SQL）。
_SORT_COLUMNS = {
    "created_at": Runtime.created_at,
    "updated_at": Runtime.updated_at,
    "name": Runtime.name,
    "status": Runtime.status,
    "last_seen_at": Runtime.last_seen_at,
    "runtime_version": Runtime.runtime_version,
    "id": Runtime.id,
    "node_id": Runtime.node_id,
}
_SORT_ALIASES = {"version": "runtime_version", "node": "node_id"}
_TAG_MAX_LEN = 32
_MAX_TAGS_PER_RUNTIME = 20
#: 标签字符集白名单（R1 审查 MINOR m4）：``\w``（字母/数字/下划线，Python3 含 CJK 汉字）
#: 加空格与 ``. : + -``。刻意排除 ``/ , " ' < > \`` 与控制字符：
#:
#: - ``/`` 在 ``DELETE /runtimes/{id}/tags/{tag}`` 上是路径分隔符、``,`` 在 ``?tag=`` 上是
#:   多值分隔符 → 这类标签写进去就**无法寻址/无法筛选**（只能靠整体覆盖删除）；
#: - ``<script>`` 等标记原样入库、原样回传，前端一旦用 ``innerHTML`` 渲染就是存储型 XSS。
#:
#: 写入口径必须与寻址口径一致，所以在写入侧（含标签筛选参数）直接 400。
_TAG_PATTERN = re.compile(r"^[\w .:+\-]+$")


def _multi_values(raw: list[str] | None) -> list[str]:
    """支持重复参数（``?status=a&status=b``）与逗号分隔（``?status=a,b``），去重保序。

    大小写不敏感去重、保留首个写法（标签展示用原写法，比较用 lower）。
    """
    values: list[str] = []
    seen: set[str] = set()
    for item in raw or []:
        for part in str(item).split(","):
            part = part.strip()
            if not part:
                continue
            key = part.lower()
            if key in seen:
                continue
            seen.add(key)
            values.append(part)
    return values


def _escape_like(value: str) -> str:
    """转义 LIKE 通配符，避免用户输入 ``%``/``_`` 变成「全表命中」。"""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _contains(value: str) -> str:
    return f"%{_escape_like(value.lower())}%"


def _prefix_of(value: str) -> str:
    return f"{_escape_like(value.lower())}%"


def _normalize_tags(tags: list[str]) -> list[str]:
    """标签规范化：压空白、字符集白名单、去重（大小写不敏感）、长度/数量校验。

    与迁移里的 ``length(tag) BETWEEN 1 AND 32`` 同口径；校验失败返回 400，而不是
    让 SQLite CHECK 在 flush 时抛出 500。字符集白名单见 ``_TAG_PATTERN``：
    写进去的标签必须能被 ``/tags/{tag}`` 寻址、被 ``?tag=`` 筛选（R1 审查 MINOR m4）。
    """
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in tags or []:
        tag = " ".join(str(raw).split())
        if not tag:
            raise ApiError(400, "INVALID_TAG", "标签不能为空")
        if len(tag) > _TAG_MAX_LEN:
            raise ApiError(
                400, "INVALID_TAG", f"标签长度不能超过 {_TAG_MAX_LEN} 个字符",
                details={"tag": tag[:64]},
            )
        if not _TAG_PATTERN.fullmatch(tag):
            raise ApiError(
                400, "INVALID_TAG",
                "标签只能包含字母、数字、下划线、空格与 . : + -",
                details={"tag": tag[:64], "allowed": r"[\w .:+\-]"},
            )
        key = tag.lower()
        if key in seen:
            continue
        seen.add(key)
        normalized.append(tag)
    if len(normalized) > _MAX_TAGS_PER_RUNTIME:
        raise ApiError(
            400, "TOO_MANY_TAGS", f"单台 Runtime 最多 {_MAX_TAGS_PER_RUNTIME} 个标签",
            details={"max": _MAX_TAGS_PER_RUNTIME},
        )
    return normalized


def _runtime_tags(db: Session, runtime_id: str) -> list[str]:
    rows = (
        db.query(RuntimeTag.tag)
        .filter(RuntimeTag.runtime_id == runtime_id)
        .order_by(func.lower(RuntimeTag.tag), RuntimeTag.tag)
        .all()
    )
    return [row[0] for row in rows]


def _replace_runtime_tags(
    db: Session, runtime_id: str, tags: list[str], actor_id: str | None
) -> tuple[list[str], list[str], list[str]]:
    """把 Runtime 的标签集整体替换为 ``tags``（已规范化），返回 (after, added, removed)。

    ``(runtime_id, tag)`` 唯一约束是**区分大小写**的，而 API 语义是大小写不敏感，因此
    历史导入/直连写库可能留下 ``prod`` + ``Prod`` 两行。旧实现以 ``lower(tag)`` 为 dict
    键，重复行会被覆盖 → ``PUT []`` 返回 200 却仍剩一行（R1 审查 MINOR m3）。
    这里按 ``lower(tag)`` **分组**，删除时整组删掉，「清空/替换」才对脏数据也成立。
    """
    existing_rows = (
        db.query(RuntimeTag).filter(RuntimeTag.runtime_id == runtime_id).all()
    )
    existing: dict[str, list[RuntimeTag]] = {}
    for row in existing_rows:
        existing.setdefault(row.tag.lower(), []).append(row)
    desired = {tag.lower(): tag for tag in tags}
    added: list[str] = []
    removed: list[str] = []
    for key, rows in existing.items():
        if key not in desired:
            removed.append(rows[0].tag)
            for row in rows:
                db.delete(row)
        elif len(rows) > 1:
            # 大小写重复行：替换语义 = 每个逻辑标签一行；保留首行并回写请求里的写法，
            # 其余重复行删除（响应因此与请求一致）。先 flush 让 UNIQUE(runtime_id, tag)
            # 腾位，再改写首行写法，避免 DELETE/UPDATE 的执行顺序撞唯一约束。
            for row in rows[1:]:
                db.delete(row)
            db.flush()
            if rows[0].tag != desired[key]:
                rows[0].tag = desired[key]
    now = utc_now()
    for key, tag in desired.items():
        if key in existing:
            continue
        added.append(tag)
        db.add(
            RuntimeTag(
                id=str(uuid.uuid4()),
                runtime_id=runtime_id,
                tag=tag,
                created_by=actor_id,
                created_at=now,
            )
        )
    db.flush()
    return _runtime_tags(db, runtime_id), sorted(added), sorted(removed)



def _nodes_payload(nodes: list[Node], db: Session) -> list[dict]:
    """M-11 / UI-04 批量版（N-08）：一次查询取回所有 Node 承载的 Runtime。

    ``capabilities`` 早已在库内，只是此前未出参；``runtime_ids`` 供 UI 展示与跳转。
    """
    if not nodes:
        return []
    node_ids = [node.id for node in nodes]
    rows = (
        db.query(Runtime.id, Runtime.node_id)
        .filter(Runtime.node_id.in_(node_ids))
        .order_by(Runtime.id)
        .all()
    )
    runtime_ids_by_node: dict[str, list[str]] = {}
    for runtime_id, node_id in rows:
        runtime_ids_by_node.setdefault(node_id, []).append(runtime_id)
    payload: list[dict] = []
    for node in nodes:
        runtime_ids = runtime_ids_by_node.get(node.id, [])
        payload.append(
            NodeOut.model_validate(node).model_dump()
            | {
                "capabilities": _json_list(node.capabilities_json),
                "runtime_count": len(runtime_ids),
                "runtime_ids": runtime_ids,
            }
            # v1.2 OBS N1：docker_tls/degraded/error 来自 node 上报（不在 ORM 列名上，
            # 必须由服务层解析 docker_tls_json 后显式覆盖，否则 response_model 会填默认值）
            | node_telemetry_service.node_docker_tls_view(node)
        )
    return payload


def _node_dict(node: Node, db: Session) -> dict:
    """单对象包装（详情/创建路径），复用批量实现保证列表与详情字段一致。"""
    return _nodes_payload([node], db)[0]


#: 非终态 Operation：这些状态的任务仍在设备上"在途"，重启会造成中断（UI-04 安全提示）。
_OPEN_OPERATION_STATUSES = ("queued", "accepted", "running", "unknown", "reconcile_required")
#: 非终态 TestRun。
_OPEN_TEST_STATUSES = ("queued", "running")


def _runtimes_payload(runtimes: list[Runtime], db: Session) -> list[dict]:
    """M-11 / UI-04/06 批量版（N-08）：固定 5 次聚合查询，与页大小无关。

    旧实现每行 5 次查询（``page_size=100`` ⇒ 500+ 次），SQLite 本地尚可，但属可预期扩展瓶颈。
    ``in_flight_tasks`` 仍是实时统计（重启前必须确认的安全信息），只是改为一次分组计数。
    """
    if not runtimes:
        return []
    runtime_ids = [runtime.id for runtime in runtimes]

    group_rows = (
        db.query(RuntimeGroupMember.runtime_id, RuntimeGroupMember.group_id)
        .filter(RuntimeGroupMember.runtime_id.in_(runtime_ids))
        .order_by(RuntimeGroupMember.group_id)
        .all()
    )
    group_ids_by_runtime: dict[str, list[str]] = {}
    for runtime_id, group_id in group_rows:
        group_ids_by_runtime.setdefault(runtime_id, []).append(group_id)

    version_ids = {runtime.desired_version_id for runtime in runtimes if runtime.desired_version_id}
    versions: dict[str, ConfigVersion] = {}
    if version_ids:
        versions = {
            version.id: version
            for version in db.query(ConfigVersion).filter(ConfigVersion.id.in_(version_ids)).all()
        }

    operation_counts = dict(
        db.query(Operation.runtime_id, func.count(Operation.id))
        .filter(
            Operation.runtime_id.in_(runtime_ids),
            Operation.status.in_(_OPEN_OPERATION_STATUSES),
        )
        .group_by(Operation.runtime_id)
        .all()
    )
    test_counts = dict(
        db.query(TestRun.runtime_id, func.count(TestRun.id))
        .filter(
            TestRun.runtime_id.in_(runtime_ids),
            TestRun.status.in_(_OPEN_TEST_STATUSES),
        )
        .group_by(TestRun.runtime_id)
        .all()
    )
    # CM-006：一次取回本页所有标签（固定第 6 次查询），按标签名排序保证展示稳定。
    tag_rows = (
        db.query(RuntimeTag.runtime_id, RuntimeTag.tag)
        .filter(RuntimeTag.runtime_id.in_(runtime_ids))
        .order_by(func.lower(RuntimeTag.tag), RuntimeTag.tag)
        .all()
    )
    tags_by_runtime: dict[str, list[str]] = {}
    for runtime_id, tag in tag_rows:
        tags_by_runtime.setdefault(runtime_id, []).append(tag)

    payload: list[dict] = []
    for runtime in runtimes:
        desired = versions.get(runtime.desired_version_id) if runtime.desired_version_id else None
        # DEF-013（口径统一）：「是否已应用期望版本」以**版本指针**为锚 ——
        # ``applied_version_id == desired_version_id`` 与 Runtime 在 HELLO/心跳里上报的
        # applied_version_id 同源，也正是 ``reconcile_view.has_drift`` /
        # ``effective_config_detail.in_sync`` 的指针判定口径。
        #
        # 旧实现拿 ``runtime.effective_config_sha256``（设备**有效配置**哈希：三级继承
        # 合并 + ``channels`` 运行态资源）直接比 ``desired.body_sha256``（**版本 body
        # 快照**哈希）：只要存在通道就永远不等，fleet 列表恒 ``pending``，而同口径的
        # drift 扫描（``applied_hash_mismatch``/``effective_changed_since_apply``）与
        # ``in_sync`` 都已经是 false —— 两个结论互相矛盾（DEF-013 实测）。
        #
        # 内容级一致性（哈希不符 = 内容漂移）仍由 drift 扫描单列，不在列表状态里重复
        # 判定：它是「内容是否与你以为的一致」，与「这个版本应用了没有」是两个问题，
        # 混在一起既不准也不便宜（列表里逐台重算三级合并会回到 N+1）。
        applied = bool(
            desired is not None
            and runtime.applied_version_id
            and runtime.applied_version_id == desired.id
        )
        if desired is None:
            config_status = "unmanaged"
        elif applied:
            config_status = "applied"
        elif desired.apply_status == "failed":
            config_status = "failed"
        else:
            config_status = "pending"
        payload.append(
            RuntimeOut.model_validate(runtime).model_dump()
            | {
                "capabilities": _json_list(runtime.capabilities_json),
                "group_ids": group_ids_by_runtime.get(runtime.id, []),
                "effective_config_sha256": runtime.effective_config_sha256,
                "config_status": config_status,
                "in_flight_tasks": operation_counts.get(runtime.id, 0)
                + test_counts.get(runtime.id, 0),
                "tags": tags_by_runtime.get(runtime.id, []),
                # 与 ``?model=`` 筛选同**一条**优先级（R1 审查 MAJOR-1）：已上报 applied
                # 配置优先，其次期望版本 body；筛选侧用 ``_model_expression()`` 复刻同一
                # 优先级（含 trim + 空串视为未知），保证「回显值 == 筛选值」。
                "model": _json_model(runtime.applied_config_json)
                or _json_model(desired.body_json if desired is not None else None),
            }
        )
    return payload


def _node_runtime_id(db: Session, node_id: str) -> str | None:
    """该 Node 上登记的 Runtime（取最早创建的一台）。

    R6-BE-fix MINOR-4：Node 部署命令里的 ``FA_NODE_RUNTIME_CONTAINER`` 必须与 Runtime
    命令的 ``--name``（``fa-runtime-<id8>``）逐字一致，已知 ``runtime_id`` 时按同一规则
    派生；否则照抄两条命令会让 Node 的精确名查找 404。
    """
    runtime = db.scalars(
        select(Runtime)
        .where(Runtime.node_id == node_id)
        .order_by(Runtime.created_at, Runtime.id)
    ).first()
    return runtime.id if runtime is not None else None


def _runtime_dict(runtime: Runtime, db: Session) -> dict:
    """单对象包装（详情/创建路径）。"""
    return _runtimes_payload([runtime], db)[0]



# 结构性 scope 过滤统一由 console.security.rbac 提供（B-02），
# 路由只负责应用，避免「逐端点手写」导致的列表/详情结论不一致。
from console.security.rbac import visible_node_ids, visible_runtime_ids  # noqa: E402


# --- nodes ---
@router.get("/nodes", response_model=PageEnvelope[NodeOut], summary="Node 列表")
def list_nodes(
    request: Request,
    db: DbSession,
    principal: PrincipalDep,
    page_no: int = Query(1, alias="page", ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    principal.require(Permission.NODES_READ)
    query = db.query(Node)
    allowed = visible_node_ids(db, principal)
    if allowed is not None:
        query = query.filter(Node.id.in_(allowed or ["__none__"]))
    query = query.order_by(Node.created_at)
    total = query.count()
    items = query.offset((page_no - 1) * page_size).limit(page_size).all()
    return page(request, _nodes_payload(items, db), total=total,
                page_no=page_no, page_size=page_size)


@router.post("/nodes", response_model=DataEnvelope[NodeOut], status_code=201, summary="预登记 Node")
def create_node(payload: NodeCreate, request: Request, db: DbSession, principal: PrincipalDep):
    principal.require_global(Permission.NODES_WRITE)
    if db.query(Node).filter(Node.name == payload.name).first() is not None:
        raise ApiError(409, "NODE_NAME_TAKEN", "Node 名称已存在")
    now = utc_now()
    node = Node(
        id=str(uuid.uuid4()),
        name=payload.name,
        host_label=payload.host_label,
        status="pending",
        version="",
        protocol_version="",
        capabilities_json="[]",
        created_at=now,
        updated_at=now,
    )
    db.add(node)
    db.flush()
    record_audit(
        db, action="node.create", target_type="node", target_id=node.id, outcome="success",
        actor_id=principal.user_id, request_id=request_id(request) or None,
        ip_address=client_ip(request) or None, after={"name": node.name},
        before=NO_PRIOR_VALUE,
    )
    return ok(request, _node_dict(node, db))


@router.get("/nodes/{node_id}", response_model=DataEnvelope[NodeOut], summary="Node 状态")
def get_node(node_id: str, request: Request, db: DbSession, principal: PrincipalDep):
    principal.require(Permission.NODES_READ)
    node = db.get(Node, node_id)
    if node is None:
        raise ApiError(404, "NODE_NOT_FOUND", "Node 不存在")
    principal.require_scoped(Permission.NODES_READ, resolve_node_scope_chain(db, node_id))
    return ok(request, _node_dict(node, db))


# --- runtimes ---
@router.get("/runtimes", response_model=PageEnvelope[RuntimeOut], summary="Runtime 列表（筛选/排序/检索）")
def list_runtimes(
    request: Request,
    db: DbSession,
    principal: PrincipalDep,
    page_no: int = Query(1, alias="page", ge=1),
    page_size: int = Query(20, ge=1, le=100),
    status: list[str] | None = Query(None, description="状态，可重复或逗号分隔（OR）"),
    group_id: list[str] | None = Query(None, alias="group_id", description="分组 ID（OR）"),
    node_id: list[str] | None = Query(None, alias="node_id", description="Node ID（OR）"),
    model: list[str] | None = Query(None, description="模型名（精确，大小写不敏感；OR）"),
    version: list[str] | None = Query(None, description="Runtime 版本（子串）或版本 ID 前缀"),
    keyword: str | None = Query(None, description="名称/ID 关键词（子串，大小写不敏感）"),
    q: str | None = Query(None, description="keyword 的别名"),
    name: str | None = Query(None, description="keyword 的别名（兼容旧调用）"),
    tag: list[str] | None = Query(None, description="标签（AND：必须同时具备）"),
    sort_by: str | None = Query(None, description="排序字段：created_at/updated_at/name/status/last_seen_at/runtime_version/id/node_id"),
    sort_order: str | None = Query(None, description="asc|desc（默认 asc）"),
    sort: str | None = Query(None, description="sort_by 的别名，前缀 '-' 表示降序（如 sort=-created_at）"),
    include_revoked: bool = Query(
        False,
        description="是否包含已注销（status=revoked）的 Runtime；默认 false（软删除终态不进列表）",
    ),
):
    """CM-003：服务端筛选/排序/关键词检索 + 分页。

    设计要点：

    - 各维度之间 **AND**，同维度多值之间 **OR**；标签是唯一例外（多个 tag 必须全部具备，
      语义 = 「同时带 prod 和 canary 的机器」）。
    - ``total`` 是**筛选后**的总数（不是当前页条数）：前端据此翻页；跨页检索因此可用
      （关键词命中第 3 页的机器时，第 1 页就能搜到）。
    - 排序字段走白名单映射，非法值 400 而不是拼进 SQL；翻页有 ``id`` 兜底排序，重复
      ``created_at`` 时顺序稳定、不会漏条/重复。
    - 所有筛选在 SQL 层完成（不是取全表在 Python 里过滤），50 台与 5 万台是同一条查询路径。
    - **软删除默认不可见**（v1.1.1 D1）：``DELETE /runtimes/{id}`` 是软注销
      （``status='revoked'``，行保留可审计），已注销机器默认不进出列表，否则客户端只能
      看到一堆「已注销」的死机器。管理审计要回看时用 ``include_revoked=true``；显式
      ``?status=revoked`` 同样视为查看意图（筛选即授权可见），二者互不依赖。
    """
    principal.require(Permission.RUNTIMES_READ)
    statuses = [value.lower() for value in _multi_values(status)]
    for value in statuses:
        if value not in _RUNTIME_STATUSES:
            raise ApiError(
                400, "INVALID_FILTER_VALUE", f"未知的 Runtime 状态：{value}",
                details={"field": "status", "allowed": list(_RUNTIME_STATUSES)},
            )
    groups = _multi_values(group_id)
    nodes = _multi_values(node_id)
    models = _multi_values(model)
    versions = _multi_values(version)
    tags = _normalize_tags(_multi_values(tag))
    keyword_value = (keyword or q or name or "").strip()

    sort_value = (sort_by or sort or "created_at").strip()
    order_value = (sort_order or "").strip().lower()
    if sort_value.startswith("-"):
        sort_value = sort_value[1:].strip()
        if not order_value:
            order_value = "desc"
    sort_value = _SORT_ALIASES.get(sort_value, sort_value)
    if sort_value not in _SORT_COLUMNS:
        raise ApiError(
            400, "INVALID_SORT_FIELD", f"不支持的排序字段：{sort_value}",
            details={"allowed": sorted(_SORT_COLUMNS)},
        )
    if order_value not in ("", "asc", "desc"):
        raise ApiError(
            400, "INVALID_SORT_ORDER", f"不支持的排序方向：{order_value}",
            details={"allowed": ["asc", "desc"]},
        )

    query = db.query(Runtime)
    allowed = visible_runtime_ids(db, principal)
    if allowed is not None:
        query = query.filter(Runtime.id.in_(allowed or ["__none__"]))
    if statuses:
        # ``statuses`` 已小写并通过白名单校验，因此直接比较列值（而不是 ``lower(status)``），
        # 让既有 ``idx_runtime_status(status, last_seen_at)`` 真正生效（R1 审查 MINOR m6：
        # 包一层 lower() 会让该索引失效，退化成全表扫描）。
        query = query.filter(Runtime.status.in_(statuses))
    if not include_revoked and "revoked" not in statuses:
        # v1.1.1 D1：``DELETE /runtimes/{id}`` 是软注销（``status='revoked'`` 终态），
        # 行保留只为审计可追溯 —— 列表默认把它排除，否则客户端永远看得到「已注销」的死机器
        # （人类反馈 D1：新注册 Runtime 删不掉、恒显示已注销）。
        # 想查看已注销：``include_revoked=true``（与其它筛选并存），或显式 ``?status=revoked``
        # （筛选即查看意图，管理审计常用这个入口）；两者都不改变 DELETE 的软注销语义。
        query = query.filter(Runtime.status != "revoked")
    if nodes:
        query = query.filter(Runtime.node_id.in_(nodes))
    if groups:
        query = query.filter(
            Runtime.id.in_(
                select(RuntimeGroupMember.runtime_id).where(
                    RuntimeGroupMember.group_id.in_(groups)
                )
            )
        )
    if tags:
        # AND 语义：按 runtime 分组后要求不同标签数 == 请求标签数。
        # 标签是大小写不敏感语义，库内保留原写法，因此比较用 ``lower(tag)``；
        # 该形态由迁移 ``0009`` 的表达式索引 ``idx_runtime_tags_tag_lower(lower(tag),
        # runtime_id)`` 支撑（``idx_runtime_tags_tag`` 只对区分大小写的前缀/等值比较有效）。
        tag_subquery = (
            select(RuntimeTag.runtime_id)
            .where(func.lower(RuntimeTag.tag).in_([value.lower() for value in tags]))
            .group_by(RuntimeTag.runtime_id)
            .having(func.count(func.distinct(func.lower(RuntimeTag.tag))) == len(tags))
        )
        query = query.filter(Runtime.id.in_(tag_subquery))
    if versions:
        version_clauses = []
        for value in versions:
            version_clauses.append(
                func.lower(Runtime.runtime_version).like(_contains(value), escape="\\")
            )
            # UI 展示的是版本 ID 短码，因此允许用前缀定位「期望/实际版本」。
            version_clauses.append(
                func.lower(Runtime.desired_version_id).like(_prefix_of(value), escape="\\")
            )
            version_clauses.append(
                func.lower(Runtime.applied_version_id).like(_prefix_of(value), escape="\\")
            )
        query = query.filter(or_(*version_clauses))
    if models:
        # 模型不在 fa_runtimes 上：解析口径 = 「已上报 applied 配置优先，其次期望版本 body」。
        # 与展示侧同一条优先级（``_model_expression`` / ``_runtimes_payload``），所以
        # 「筛选值 == 回显值」，一台机器只属于一个 model（R1 审查 MAJOR-1）。
        # 只在外层 join 一次（runtime→config_version 是多对一，不会放大行数）。
        query = query.outerjoin(
            ConfigVersion, ConfigVersion.id == Runtime.desired_version_id
        )
        query = query.filter(
            func.lower(_model_expression(db)).in_([value.lower() for value in models])
        )
    if keyword_value:
        pattern = _contains(keyword_value)
        query = query.filter(
            or_(
                func.lower(Runtime.name).like(pattern, escape="\\"),
                func.lower(Runtime.id).like(pattern, escape="\\"),
            )
        )

    total = query.count()
    column = _SORT_COLUMNS[sort_value]
    ordering = column.desc() if order_value == "desc" else column.asc()
    items = (
        query.order_by(ordering, Runtime.id.asc())
        .offset((page_no - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return page(request, _runtimes_payload(items, db), total=total,
                page_no=page_no, page_size=page_size)



@router.post("/runtimes", response_model=DataEnvelope[RuntimeOut], status_code=201,
             summary="预登记 Runtime")
def create_runtime(
    payload: RuntimeCreate, request: Request, db: DbSession, principal: PrincipalDep
):
    principal.require_global(Permission.RUNTIMES_WRITE)
    if payload.node_id and db.get(Node, payload.node_id) is None:
        raise ApiError(400, "NODE_NOT_FOUND", "指定的 Node 不存在")
    if db.query(Runtime).filter(Runtime.name == payload.name).first() is not None:
        raise ApiError(409, "RUNTIME_NAME_TAKEN", "Runtime 名称已存在")
    now = utc_now()
    runtime = Runtime(
        id=str(uuid.uuid4()),
        node_id=payload.node_id,
        name=payload.name,
        status="pending",
        runtime_version="",
        protocol_version="",
        capabilities_json="[]",
        created_at=now,
        updated_at=now,
    )
    db.add(runtime)
    db.flush()
    record_audit(
        db, action="runtime.create", target_type="runtime", target_id=runtime.id,
        outcome="success", actor_id=principal.user_id,
        request_id=request_id(request) or None, ip_address=client_ip(request) or None,
        after={"name": runtime.name, "node_id": runtime.node_id},
        before=NO_PRIOR_VALUE,
    )
    return ok(request, _runtime_dict(runtime, db))


@router.get("/runtimes/{runtime_id}", response_model=DataEnvelope[RuntimeOut], summary="Runtime 详情")
def get_runtime(runtime_id: str, request: Request, db: DbSession, principal: PrincipalDep):
    principal.require(Permission.RUNTIMES_READ)
    runtime = db.get(Runtime, runtime_id)
    if runtime is None:
        raise ApiError(404, "RUNTIME_NOT_FOUND", "Runtime 不存在")
    principal.require_scoped(Permission.RUNTIMES_READ, resolve_runtime_scope_chain(db, runtime_id))
    return ok(request, _runtime_dict(runtime, db))


# --- CM-006 tags ---
@router.get("/runtimes/{runtime_id}/tags", response_model=DataEnvelope[RuntimeTagsOut],
            summary="Runtime 标签")
def get_runtime_tags(runtime_id: str, request: Request, db: DbSession,
                     principal: PrincipalDep):
    principal.require(Permission.RUNTIMES_READ)
    if db.get(Runtime, runtime_id) is None:
        raise ApiError(404, "RUNTIME_NOT_FOUND", "Runtime 不存在")
    principal.require_scoped(Permission.RUNTIMES_READ, resolve_runtime_scope_chain(db, runtime_id))
    return ok(request, {"runtime_id": runtime_id, "tags": _runtime_tags(db, runtime_id)})


@router.put("/runtimes/{runtime_id}/tags", response_model=DataEnvelope[RuntimeTagsOut],
            summary="覆盖 Runtime 标签（幂等）")
def replace_runtime_tags(
    runtime_id: str,
    payload: RuntimeTagsUpdate,
    request: Request,
    db: DbSession,
    principal: PrincipalDep,
):
    """把标签整体替换为请求集合：已存在的保留、缺的删除、新的添加。

    PUT 而非 PATCH：标签是集合语义，整体替换让重试幂等（同一请求重放结果一致），
    也避免「增量添加」在并发下出现重复/竞态。
    """
    principal.require(Permission.RUNTIMES_WRITE)
    if db.get(Runtime, runtime_id) is None:
        raise ApiError(404, "RUNTIME_NOT_FOUND", "Runtime 不存在")
    principal.require_scoped(Permission.RUNTIMES_WRITE, resolve_runtime_scope_chain(db, runtime_id))
    tags = _normalize_tags(payload.tags)
    before = _runtime_tags(db, runtime_id)
    after, added, removed = _replace_runtime_tags(db, runtime_id, tags, principal.user_id)
    record_audit(
        db, action="runtime.tags.update", target_type="runtime", target_id=runtime_id,
        outcome="success", actor_id=principal.user_id,
        request_id=request_id(request) or None, ip_address=client_ip(request) or None,
        # SEC-005：before/after 只落哈希，可读事实走 ``detail``（否则「谁加了哪个标签」
        # 无法从 sha256 还原 —— R1 审查 MINOR m1）。
        before={"tags": before}, after={"tags": after, "added": added, "removed": removed},
        detail={"added": added, "removed": removed, "tags_after": after},
    )
    return ok(request, {"runtime_id": runtime_id, "tags": after})


@router.delete("/runtimes/{runtime_id}/tags/{tag}", response_model=DataEnvelope[RuntimeTagsOut],
               summary="删除单个标签")
def delete_runtime_tag(runtime_id: str, tag: str, request: Request, db: DbSession,
                       principal: PrincipalDep):
    principal.require(Permission.RUNTIMES_WRITE)
    if db.get(Runtime, runtime_id) is None:
        raise ApiError(404, "RUNTIME_NOT_FOUND", "Runtime 不存在")
    principal.require_scoped(Permission.RUNTIMES_WRITE, resolve_runtime_scope_chain(db, runtime_id))
    normalized = _normalize_tags([tag])[0]
    # 大小写重复行（脏数据）整组删除：只删一行会让「删了却还在」（R1 审查 MINOR m3）。
    rows = (
        db.query(RuntimeTag)
        .filter(
            RuntimeTag.runtime_id == runtime_id,
            func.lower(RuntimeTag.tag) == normalized.lower(),
        )
        .all()
    )
    if not rows:
        raise ApiError(404, "TAG_NOT_FOUND", "该 Runtime 未使用此标签")
    before = _runtime_tags(db, runtime_id)
    removed = sorted({row.tag for row in rows})
    for row in rows:
        db.delete(row)
    db.flush()
    after = _runtime_tags(db, runtime_id)
    record_audit(
        db, action="runtime.tags.delete", target_type="runtime", target_id=runtime_id,
        outcome="success", actor_id=principal.user_id,
        request_id=request_id(request) or None, ip_address=client_ip(request) or None,
        before={"tags": before}, after={"tags": after, "removed": removed},
        detail={"removed": removed, "tags_after": after},
    )
    return ok(request, {"runtime_id": runtime_id, "tags": after})


@router.get("/runtime-tags", response_model=PageEnvelope[RuntimeTagSummaryOut],
            summary="标签词表（含使用计数）")
def list_runtime_tags(
    request: Request,
    db: DbSession,
    principal: PrincipalDep,
    page_no: int = Query(1, alias="page", ge=1),
    page_size: int = Query(50, ge=1, le=100),
):
    """按标签聚合：供 UI 下拉与「同标签机器数」展示；只统计可见 Runtime。"""
    principal.require(Permission.RUNTIMES_READ)
    display = func.min(RuntimeTag.tag)
    query = db.query(
        func.lower(RuntimeTag.tag).label("tag_key"),
        display.label("tag"),
        func.count(func.distinct(RuntimeTag.runtime_id)).label("runtime_count"),
    )
    allowed = visible_runtime_ids(db, principal)
    if allowed is not None:
        query = query.join(Runtime, Runtime.id == RuntimeTag.runtime_id).filter(
            Runtime.id.in_(allowed or ["__none__"])
        )
    rows = query.group_by(func.lower(RuntimeTag.tag)).order_by(func.lower(RuntimeTag.tag)).all()
    total = len(rows)
    window = rows[(page_no - 1) * page_size : (page_no - 1) * page_size + page_size]
    return page(
        request,
        [{"tag": row.tag, "runtime_count": row.runtime_count} for row in window],
        total=total,
        page_no=page_no,
        page_size=page_size,
    )


@router.get("/runtime-filter-options", response_model=DataEnvelope[RuntimeFilterOptionsOut],
            summary="Runtime 列表筛选选项（状态/模型/版本/标签/分组/节点）")
def runtime_filter_options(request: Request, db: DbSession, principal: PrincipalDep):
    """筛选下拉的数据源：只统计当前主体可见的 Runtime，避免下拉里出现越权对象。"""
    principal.require(Permission.RUNTIMES_READ)
    allowed = visible_runtime_ids(db, principal)
    ids_query = select(Runtime.id)
    if allowed is not None:
        ids_query = ids_query.where(Runtime.id.in_(allowed or ["__none__"]))
    runtime_ids = [row[0] for row in db.execute(ids_query).all()]
    options: dict[str, list] = {
        "statuses": list(_RUNTIME_STATUSES),
        "models": [],
        "versions": [],
        "tags": [],
        "groups": [],
        "nodes": [],
    }
    if not runtime_ids:
        return ok(request, options)

    versions = [
        row[0]
        for row in db.query(Runtime.runtime_version)
        .filter(Runtime.id.in_(runtime_ids), Runtime.runtime_version != "")
        .distinct()
        .order_by(Runtime.runtime_version)
        .all()
    ]
    options["versions"] = versions

    models: set[str] = set()
    version_ids: set[str] = set()
    runtime_rows = (
        db.query(Runtime.applied_config_json, Runtime.desired_version_id)
        .filter(Runtime.id.in_(runtime_ids))
        .all()
    )
    for applied_json, desired_version_id in runtime_rows:
        if desired_version_id:
            version_ids.add(desired_version_id)
    desired_models: dict[str, str | None] = {}
    if version_ids:
        for version_id, body_json in (
            db.query(ConfigVersion.id, ConfigVersion.body_json)
            .filter(ConfigVersion.id.in_(version_ids))
            .all()
        ):
            desired_models[version_id] = _json_model(body_json)
    for applied_json, desired_version_id in runtime_rows:
        # 与 ``?model=`` 筛选/列表回显同一条优先级（R1 审查 MAJOR-1）：applied 优先，
        # 其次期望版本 body。下拉里出现的每个值都能筛到「回显该值」的机器；
        # 不再把 applied/desired 两个值都塞进选项（否则漂移机器会出现在两个模型下）。
        model = _json_model(applied_json) or desired_models.get(desired_version_id or "")
        if model:
            models.add(model)
    options["models"] = sorted(models, key=str.lower)

    tag_rows = (
        db.query(func.min(RuntimeTag.tag).label("tag"),
                 func.count(func.distinct(RuntimeTag.runtime_id)).label("runtime_count"))
        .filter(RuntimeTag.runtime_id.in_(runtime_ids))
        .group_by(func.lower(RuntimeTag.tag))
        .order_by(func.lower(RuntimeTag.tag))
        .all()
    )
    options["tags"] = [{"tag": row.tag, "runtime_count": row.runtime_count} for row in tag_rows]

    options["groups"] = [
        {"id": row[0], "name": row[1]}
        for row in db.query(RuntimeGroup.id, RuntimeGroup.name)
        .join(RuntimeGroupMember, RuntimeGroupMember.group_id == RuntimeGroup.id)
        .filter(RuntimeGroupMember.runtime_id.in_(runtime_ids))
        .distinct()
        .order_by(RuntimeGroup.name)
        .all()
    ]
    # SEC-002 同口径（R1 审查 MINOR m5）：Node **名称**属于 ``nodes:read`` 的资源，
    # 只有 ``runtimes:read`` 的主体（如 TESTER）不得经筛选下拉读到它 ——
    # ``GET /nodes`` 对它是 403，这里却回名称，等于绕过 ``nodes:read``。
    # 无 ``nodes:read`` 时不回任何 Node 选项（仍可按已在 ``RuntimeOut.node_id`` 暴露的 id 筛选）。
    options["nodes"] = []
    if principal.has_permission(Permission.NODES_READ):
        node_query = (
            db.query(Node.id, Node.name)
            .join(Runtime, Runtime.node_id == Node.id)
            .filter(Runtime.id.in_(runtime_ids))
        )
        # 再按 Node 可见范围收窄（scope 用户只看得到自己 Node 的名称）。
        allowed_nodes = visible_node_ids(db, principal)
        if allowed_nodes is not None:
            node_query = node_query.filter(Node.id.in_(allowed_nodes or ["__none__"]))
        options["nodes"] = [
            {"id": row[0], "name": row[1]}
            for row in node_query.distinct().order_by(Node.name).all()
        ]
    # ``groups`` 的读权限就是 ``runtimes:read``（``GET /runtime-groups`` 同权限），
    # 与上面的 Node 越权面不同，不再单独裁剪。
    return ok(request, options)




@router.get("/runtimes/{runtime_id}/logs", response_model=PageEnvelope[RuntimeLogOut],
            summary="Runtime 日志/事件摘要")
def runtime_logs(
    runtime_id: str,
    request: Request,
    db: DbSession,
    principal: PrincipalDep,
    limit: int = Query(50, ge=1, le=200),
    before: str | None = Query(None, max_length=40, description="只返回该时间点之前的事件"),
    level: str | None = Query(None, pattern="^(debug|info|warn|error)$"),
):
    """M-08 / UI-16：Runtime 的脱敏日志摘要。

    数据来源只有**已持久化的事件表**——``fa_audit_events``（按 target=runtime 命中）与
    ``fa_operation_events``（该 Runtime 的 Operation 阶段流转）；不读取设备文件、
    不返回请求正文、配置内容或任何凭据。若后续接入真实 stdout 采集，同结构扩展即可。
    """
    principal.require(Permission.RUNTIMES_READ)
    runtime = db.get(Runtime, runtime_id)
    if runtime is None:
        raise ApiError(404, "RUNTIME_NOT_FOUND", "Runtime 不存在")
    principal.require_scoped(Permission.RUNTIMES_READ, resolve_runtime_scope_chain(db, runtime_id))

    entries: list[dict] = []
    audit_query = db.query(AuditEvent).filter(
        AuditEvent.target_type == "runtime", AuditEvent.target_id == runtime_id
    )
    if before:
        audit_query = audit_query.filter(AuditEvent.created_at < before)
    for event in audit_query.order_by(AuditEvent.created_at.desc()).limit(limit).all():
        entries.append(
            {
                "ts": event.created_at,
                "level": "error" if event.outcome in {"failure", "denied"} else "info",
                # 只拼接动作与结果，绝不回显 detail_json（可能含路径/配置摘要）
                "message": f"{event.action} -> {event.outcome}",
                "runtime_id": runtime_id,
                "source": "audit",
                "operation_id": None,
            }
        )
    operation_query = (
        db.query(OperationEvent, Operation.id)
        .join(Operation, Operation.id == OperationEvent.operation_id)
        .filter(Operation.runtime_id == runtime_id)
    )
    if before:
        operation_query = operation_query.filter(OperationEvent.created_at < before)
    for event, operation_id in (
        operation_query.order_by(OperationEvent.created_at.desc()).limit(limit).all()
    ):
        entries.append(
            {
                "ts": event.created_at,
                "level": "error" if event.status in {"failed", "timed_out", "unknown"} else "info",
                "message": f"{event.phase}/{event.status}: {event.message or ''}".strip(),
                "runtime_id": runtime_id,
                "source": "operation",
                "operation_id": operation_id,
            }
        )
    entries.sort(key=lambda item: item["ts"], reverse=True)
    if level:
        entries = [item for item in entries if item["level"] == level]
    entries = entries[:limit]
    payload = [RuntimeLogOut(**entry).model_dump() for entry in entries]
    # 事件流不做全量 count（会与 before/limit 语义冲突），total 即本页条数。
    return page(request, payload, total=len(payload), page_no=1, page_size=len(payload) or limit)


@router.delete("/runtimes/{runtime_id}", response_model=DataEnvelope[RuntimeOut], summary="注销 Runtime")
def revoke_runtime(runtime_id: str, request: Request, db: DbSession, principal: PrincipalDep):
    principal.require(Permission.RUNTIMES_WRITE)
    runtime = db.get(Runtime, runtime_id)
    if runtime is None:
        raise ApiError(404, "RUNTIME_NOT_FOUND", "Runtime 不存在")
    principal.require_scoped(Permission.RUNTIMES_WRITE, resolve_runtime_scope_chain(db, runtime_id))
    now = utc_now()
    before_state = {
        "status": runtime.status,
        "name": runtime.name,
        "node_id": runtime.node_id,
        "applied_version_id": runtime.applied_version_id,
    }
    runtime.status = "revoked"
    runtime.updated_at = now
    db.add(runtime)
    # CM-007：注销后撤销全部有效凭证与未使用注册令牌，不能再接入
    from console.db.models import DeviceCredential, EnrollmentToken

    credentials = db.query(DeviceCredential).filter(
        DeviceCredential.device_type == "runtime",
        DeviceCredential.device_id == runtime_id,
        DeviceCredential.status.in_(["active", "rotating"]),
    ).all()
    for credential in credentials:
        credential.status = "revoked"
        credential.revoked_at = now
        db.add(credential)
    tokens = db.query(EnrollmentToken).filter(
        EnrollmentToken.device_type == "runtime",
        EnrollmentToken.target_id == runtime_id,
        EnrollmentToken.revoked_at.is_(None),
    ).all()
    for token in tokens:
        token.revoked_at = now
        db.add(token)
    db.flush()
    record_audit(
        db, action="runtime.revoke", target_type="runtime", target_id=runtime.id,
        outcome="success", actor_id=principal.user_id,
        request_id=request_id(request) or None, ip_address=client_ip(request) or None,
        # SEC-005：注销 = 在线态 → 已注销，且凭证/注册令牌一并作废。
        before=before_state,
        after={
            "status": runtime.status,
            "revoked_credentials": len(credentials),
            "revoked_enrollment_tokens": len(tokens),
        },
        detail={"revoked_credentials": len(credentials), "revoked_enrollment_tokens": len(tokens)},
    )
    payload = _runtime_dict(runtime, db)
    # P1-1（v1.2 W4-R2）：注销是终态 + 控制通道随注销失效。
    # 先显式提交（依赖层还会再 commit 一次，幂等）：断连收尾里的 ``mark_device_offline``
    # 用独立会话读库，必须能看到已提交的 ``revoked``，否则会把状态写回 offline。
    db.commit()
    hub = getattr(request.app.state, "hub", None)
    if hub is not None:
        try:
            hub.request_disconnect("runtime", runtime_id, reason="Runtime 已注销")
        except Exception:  # pragma: no cover - 断连失败不能让注销 500
            logger.warning("revoke control disconnect failed runtime=%s", runtime_id)
    return ok(request, payload)


#: D1（v1.1.1）：允许**物理删除**的 Runtime 状态 —— 只有「待注册」与「已注销」。
#: 在线/离线/降级的机器必须先注销（撤销凭证与注册令牌）再删除：直接删掉一台还在跑的
#: 机器会让 Node/控制面继续把它当有效设备，而 Console 侧已无记录可对账。
_RUNTIME_PURGEABLE_STATUSES = ("pending", "revoked")


@router.post(
    "/runtimes/{runtime_id}:purge",
    response_model=DataEnvelope[RuntimePurgeOut],
    summary="物理删除 Runtime（仅待注册/已注销）",
)
def purge_runtime(
    runtime_id: str,
    request: Request,
    db: DbSession,
    principal: PrincipalDep,
    force: bool = Query(
        False,
        description="强制物理删除（容器可能未清理；仅系统管理员 + 二次确认，单独审计）",
    ),
    confirmation_id: str | None = Header(default=None, alias="X-Confirmation-Id"),
    confirm_token: str | None = Header(default=None, alias="X-Confirm-Token"),
):
    """D1（v1.1.1）：把「删不掉的机器」真正从列表里移除。

    根因：``DELETE /runtimes/{id}`` 的语义一直是**软注销**（``status='revoked'`` + 撤销
    凭证/注册令牌），系统里从来没有第二条路径做物理删除；而 ``revoked`` 在状态机里是
    终态 —— 于是预登记（pending）的机器一注销就永远留在列表里显示「已注销」，只能手工
    改库清理。本端点补上物理删除，且只接受 ``pending`` / ``revoked`` 两种状态。

    语义边界：

    - 有**在途** Operation / TestRun 时 409 ``RUNTIME_BUSY``（先等工作收敛，避免删掉
      一半状态让设备与 Console 对不上）；
    - 连带清理该 Runtime 独有的从属行（操作/测试/指标/期望配置/分组/标签/凭证/注册
      令牌/密钥绑定/控制消息去重记录），计数进响应与审计；
    - **审计行不删**（``fa_audit_events`` 用 ``target_id`` 记账、无外键），保留可追溯性。

    v1.2 F1 W2-6（D8-2）：**孤儿容器**。如果操作账本显示这台 Runtime 的受管容器可能还在
    （最近的 provision 成功/结果不确定，且其后没有成功的 deprovision），删库就等于
    「Console 没有记录、机器还在跑」—— 409 ``RUNTIME_CONTAINER_PRESENT``，要求先
    ``POST /runtimes/{id}:deprovision``（或按 ``manual_command`` 人工清理）。
    ``force=true`` 是超管出口：必须 system_admin + 二次确认，并单独审计
    ``runtime.purge_force``。
    """
    principal.require(Permission.RUNTIMES_WRITE)
    runtime = db.get(Runtime, runtime_id)
    if runtime is None:
        raise ApiError(404, "RUNTIME_NOT_FOUND", "Runtime 不存在")
    principal.require_scoped(
        Permission.RUNTIMES_WRITE, resolve_runtime_scope_chain(db, runtime_id)
    )
    if runtime.status not in _RUNTIME_PURGEABLE_STATUSES:
        raise ApiError(
            409,
            "RUNTIME_NOT_PURGEABLE",
            f"Runtime 当前状态 {runtime.status} 不可删除：仅 pending（待注册）/ revoked（已注销）"
            " 可删除；运行中的机器请先注销",
            details={"status": runtime.status, "allowed": list(_RUNTIME_PURGEABLE_STATUSES)},
        )
    open_operations = (
        db.query(Operation)
        .filter(
            Operation.runtime_id == runtime_id,
            Operation.status.in_(_OPEN_OPERATION_STATUSES),
        )
        .count()
    )
    open_tests = (
        db.query(TestRun)
        .filter(TestRun.runtime_id == runtime_id, TestRun.status.in_(_OPEN_TEST_STATUSES))
        .count()
    )
    if open_operations or open_tests:
        raise ApiError(
            409,
            "RUNTIME_BUSY",
            f"Runtime 仍有在途任务（operations={open_operations}, tests={open_tests}），"
            "请等待收敛后再删除",
            details={"open_operations": open_operations, "open_tests": open_tests},
        )

    # --- v1.2 F1 W2-6（D8-2）：孤儿容器闸 -----------------------------------
    # Console 没有「同步问 Node 一句」的 RPC，容器存在性用操作账本推断（见
    # ``deprovision_service.container_state`` 模块 docstring）：只有「provision 到位且
    # 其后没有成功 deprovision」才拒绝，人工部署 / 从未 provisioning 的机器保持 v1.1 行为。
    state = deprovision_service.container_state(db, runtime_id)
    confirmation = None
    if state.may_exist and not force:
        raise ApiError(
            409,
            "RUNTIME_CONTAINER_PRESENT",
            "该 Runtime 的受管容器可能仍在运行：请先 POST /runtimes/{id}:deprovision 清理"
            "（默认保留卷），确认已在目标主机清理后再用 force=true 物理删除",
            details={
                "container_presence": state.presence,
                "container_name": state.container_name,
                "provision_operation_id": state.provision_operation_id,
                "manual_command": deprovision_service.manual_command(runtime_id),
            },
        )
    if force:
        # 超管 + 二次确认（D8）：制造孤儿容器要有人为后果负责，且摘要绑定当前判定。
        deprovision_service.ensure_force_purge_allowed(principal)
        confirmation = confirmation_service.enforce(
            db, principal=principal, action="runtime.purge_force", target_type="runtime",
            target_id=runtime_id,
            intent={
                "force": True,
                "container_presence": state.presence,
                "container_name": state.container_name,
            },
            confirmation_id=confirmation_id, token=confirm_token,
            request_id=request_id(request) or None,
            ip_address=client_ip(request) or None,
        )

    before_state = {
        "name": runtime.name,
        "status": runtime.status,
        "node_id": runtime.node_id,
        "applied_version_id": runtime.applied_version_id,
        "desired_version_id": runtime.desired_version_id,
    }
    released: dict[str, int] = {}
    # 外键顺序：OperationEvent（RESTRICT → Operation）先于 Operation。
    released["operation_events"] = (
        db.query(OperationEvent)
        .filter(
            OperationEvent.operation_id.in_(
                select(Operation.id).where(Operation.runtime_id == runtime_id)
            )
        )
        .delete(synchronize_session=False)
    )
    released["operations"] = (
        db.query(Operation)
        .filter(Operation.runtime_id == runtime_id)
        .delete(synchronize_session=False)
    )
    released["test_runs"] = (
        db.query(TestRun).filter(TestRun.runtime_id == runtime_id)
        .delete(synchronize_session=False)
    )
    released["metric_samples"] = (
        db.query(MetricSample).filter(MetricSample.runtime_id == runtime_id)
        .delete(synchronize_session=False)
    )
    released["config_assignments"] = (
        db.query(ConfigAssignment)
        .filter(ConfigAssignment.runtime_id == runtime_id)
        .delete(synchronize_session=False)
    )
    released["group_memberships"] = (
        db.query(RuntimeGroupMember)
        .filter(RuntimeGroupMember.runtime_id == runtime_id)
        .delete(synchronize_session=False)
    )
    released["tags"] = (
        db.query(RuntimeTag).filter(RuntimeTag.runtime_id == runtime_id)
        .delete(synchronize_session=False)
    )
    released["credentials"] = (
        db.query(DeviceCredential)
        .filter(
            DeviceCredential.device_type == "runtime",
            DeviceCredential.device_id == runtime_id,
        )
        .delete(synchronize_session=False)
    )
    released["enrollment_tokens"] = (
        db.query(EnrollmentToken)
        .filter(
            EnrollmentToken.device_type == "runtime",
            EnrollmentToken.target_id == runtime_id,
        )
        .delete(synchronize_session=False)
    )
    released["secret_bindings"] = (
        db.query(SecretBinding)
        .filter(
            SecretBinding.resource_type == "runtime",
            SecretBinding.resource_id == runtime_id,
        )
        .delete(synchronize_session=False)
    )
    released["control_messages"] = (
        db.query(ControlMessage)
        .filter(
            ControlMessage.device_type == "runtime",
            ControlMessage.device_id == runtime_id,
        )
        .delete(synchronize_session=False)
    )
    db.delete(runtime)
    db.flush()
    # 二次确认凭据一次性使用：删除确实落库后再标记 consumed（失败路径不占凭据）。
    if confirmation is not None:
        confirmation_service.consume(
            db, confirmation, principal=principal,
            request_id=request_id(request) or None, ip_address=client_ip(request) or None,
        )
    record_audit(
        db, action="runtime.purge", target_type="runtime", target_id=runtime_id,
        outcome="success", actor_id=principal.user_id,
        request_id=request_id(request) or None, ip_address=client_ip(request) or None,
        # SEC-005：物理删除 = 有这条 Runtime → 已不存在（连带从属行计数一并留痕）。
        before={**before_state, "container_presence": state.presence},
        after={"deleted": True, "released": released, "forced": bool(force),
               "container_presence": state.presence},
        detail={
            "released": released,
            "container_presence": state.presence,
            "container_name": state.container_name,
            "forced": bool(force),
            "confirmation": (
                confirmation_service.audit_detail(confirmation)
                if confirmation is not None else None
            ),
        },
    )
    if force:
        # 设计 §6.3：force 路径必须**单独**留一条审计（可被「孤儿容器」事后追责检索）。
        record_audit(
            db, action="runtime.purge_force", target_type="runtime", target_id=runtime_id,
            outcome="success", actor_id=principal.user_id,
            request_id=request_id(request) or None, ip_address=client_ip(request) or None,
            # SEC-005：强制删除前「容器可能存在」→ 删除后「Console 无记录但容器未清理」。
            before={
                "container_presence": state.presence,
                "container_name": state.container_name,
                "provision_operation_id": state.provision_operation_id,
            },
            after={
                "runtime_deleted": True,
                "container_presence": state.presence,
                "container_removed": False,
                "orphan_container_possible": state.may_exist,
            },
            detail={
                "container_presence": state.presence,
                "container_name": state.container_name,
                "manual_command": deprovision_service.manual_command(runtime_id),
                "confirmation": (
                    confirmation_service.audit_detail(confirmation)
                    if confirmation is not None else None
                ),
            },
        )
    return ok(
        request,
        {
            "id": runtime_id,
            "name": before_state["name"],
            "status_before": before_state["status"],
            "deleted": True,
            "released": released,
            "container_presence": state.presence,
            "forced": bool(force),
        },
    )


@router.post(
    "/nodes/{node_id}/enrollment",
    response_model=DataEnvelope[EnrollmentOut],
    status_code=201,
    summary="签发 Node 一次性注册凭证",
)
def issue_node_enrollment(
    node_id: str,
    request: Request,
    db: DbSession,
    principal: PrincipalDep,
    ttl_seconds: int = Query(3600, ge=60, le=86400),
):
    principal.require_global(Permission.NODES_WRITE)
    settings = request.app.state.settings
    node = db.get(Node, node_id)
    if node is None:
        raise ApiError(404, "NODE_NOT_FOUND", "Node 不存在")
    issued = runtime_service.issue_enrollment_token(
        db,
        device_type="node",
        target_id=node_id,
        ttl_seconds=ttl_seconds,
        created_by=principal.user_id,
    )
    record_audit(
        db, action="node.enrollment.issue", target_type="node", target_id=node_id,
        outcome="success", actor_id=principal.user_id,
        request_id=request_id(request) or None, ip_address=client_ip(request) or None,
        # SEC-005：签发注册令牌 = 无令牌 → 有一枚待消费令牌（节点状态不变）。
        before={"issued": False, "node_status": node.status},
        after={
            "issued": True,
            "token_id": issued.token_id,
            "expires_at": issued.expires_at,
            "ttl_seconds": ttl_seconds,
        },
        detail={"token_id": issued.token_id, "expires_at": issued.expires_at,
                "ttl_seconds": ttl_seconds},
    )
    return ok(
        request,
        {
            "token_id": issued.token_id,
            "enrollment_token": issued.raw_token,
            "expires_at": issued.expires_at,
            "device_type": "node",
            "target_id": node_id,
            # R6-P3-2：可直接复制执行的部署命令（服务端构造，见 shared/protocols/enrollment.py）。
            # 令牌随命令内联，只在本响应出现一次；审计/日志只记 token_id（下方 detail 不变）。
            "deployment": enrollment_protocol.node_deployment_command(
                node_id=node_id,
                node_name=node.name,
                enrollment_token=issued.raw_token,
                console_url=settings.deployment_console_url,
                image=settings.deployment_node_image,
                network=settings.deployment_network,
                runtime_container=settings.deployment_runtime_container,
                runtime_id=_node_runtime_id(db, node_id),
                expires_at=issued.expires_at,
            ).as_dict(),
        },
    )


@router.post(
    "/runtimes/{runtime_id}/enrollment",
    response_model=DataEnvelope[EnrollmentOut],
    status_code=201,
    summary="签发一次性注册凭证",
)
def issue_enrollment(
    runtime_id: str,
    request: Request,
    db: DbSession,
    principal: PrincipalDep,
    ttl_seconds: int = Query(3600, ge=60, le=86400),
):
    principal.require(Permission.RUNTIMES_WRITE)
    settings = request.app.state.settings
    runtime = db.get(Runtime, runtime_id)
    if runtime is None:
        raise ApiError(404, "RUNTIME_NOT_FOUND", "Runtime 不存在")
    principal.require_scoped(Permission.RUNTIMES_WRITE, resolve_runtime_scope_chain(db, runtime_id))
    if runtime.status == "revoked":
        raise ApiError(409, "RUNTIME_REVOKED", "Runtime 已注销；重新接入需重新授权注册")
    issued = runtime_service.issue_enrollment_token(
        db,
        device_type="runtime",
        target_id=runtime_id,
        ttl_seconds=ttl_seconds,
        created_by=principal.user_id,
    )
    record_audit(
        db, action="runtime.enrollment.issue", target_type="runtime", target_id=runtime_id,
        outcome="success", actor_id=principal.user_id,
        request_id=request_id(request) or None, ip_address=client_ip(request) or None,
        # SEC-005：签发注册令牌 = 无令牌 → 有一枚待消费令牌（Runtime 状态不变）。
        before={"issued": False, "runtime_status": runtime.status},
        after={
            "issued": True,
            "token_id": issued.token_id,
            "expires_at": issued.expires_at,
            "ttl_seconds": ttl_seconds,
        },
        detail={"token_id": issued.token_id, "expires_at": issued.expires_at,
                "ttl_seconds": ttl_seconds},
    )
    return ok(
        request,
        {
            "token_id": issued.token_id,
            "enrollment_token": issued.raw_token,
            "expires_at": issued.expires_at,
            "device_type": "runtime",
            "target_id": runtime_id,
            # R6-P3-2：可直接复制执行的部署命令（服务端构造，见 shared/protocols/enrollment.py）。
            # 令牌随命令内联，只在本响应出现一次；审计/日志只记 token_id（下方 detail 不变）。
            "deployment": enrollment_protocol.runtime_deployment_command(
                runtime_id=runtime_id,
                runtime_name=runtime.name,
                enrollment_token=issued.raw_token,
                console_url=settings.deployment_console_url,
                image=settings.deployment_runtime_image,
                network=settings.deployment_network,
                node_id=runtime.node_id,
                provider_base_url=settings.provider_base_url,
                provider_model=settings.provider_model,
                expires_at=issued.expires_at,
            ).as_dict(),
        },
    )
