"""Node / Runtime 注册与管理路由（CM-001~005 的 M1 部分，需求 §7.3）。"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Query, Request
from sqlalchemy import case, func, or_, select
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
    RuntimeTagsOut,
    RuntimeTagsUpdate,
    RuntimeTagSummaryOut,
)
from console.db.models import (
    AuditEvent,
    ConfigVersion,
    Node,
    Operation,
    OperationEvent,
    Runtime,
    RuntimeGroup,
    RuntimeGroupMember,
    RuntimeTag,
    TestRun,
)
from console.security.rbac import resolve_node_scope_chain, resolve_runtime_scope_chain
from console.services import runtime_service
from console.services.audit_service import NO_PRIOR_VALUE, record_audit
from shared.protocols.roles import SCOPE_RUNTIME, Permission

router = APIRouter(tags=["fleet"])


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
    """标签规范化：压空白、去重（大小写不敏感）、长度/数量校验。

    与迁移里的 ``length(tag) BETWEEN 1 AND 32`` 同口径；校验失败返回 400，而不是
    让 SQLite CHECK 在 flush 时抛出 500。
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
    """把 Runtime 的标签集整体替换为 ``tags``（已规范化），返回 (after, added, removed)。"""
    existing_rows = (
        db.query(RuntimeTag).filter(RuntimeTag.runtime_id == runtime_id).all()
    )
    existing = {row.tag.lower(): row for row in existing_rows}
    desired = {tag.lower(): tag for tag in tags}
    added: list[str] = []
    removed: list[str] = []
    for key, row in existing.items():
        if key not in desired:
            removed.append(row.tag)
            db.delete(row)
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
                # 与 model 筛选同口径：已上报 applied 配置优先，其次期望版本 body。
                "model": _json_model(runtime.applied_config_json)
                or _json_model(desired.body_json if desired is not None else None),
            }
        )
    return payload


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
        query = query.filter(func.lower(Runtime.status).in_(statuses))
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
        # 模型不在 fa_runtimes 上：取「已上报 applied 配置」优先，其次「期望版本 body」。
        # 只在外层 join 一次（runtime→config_version 是多对一，不会放大行数）。
        query = query.outerjoin(
            ConfigVersion, ConfigVersion.id == Runtime.desired_version_id
        )
        applied_model = case(
            (
                func.json_valid(Runtime.applied_config_json) == 1,
                func.json_extract(Runtime.applied_config_json, "$.provider.model"),
            ),
            else_=None,
        )
        desired_model = func.json_extract(ConfigVersion.body_json, "$.provider.model")
        query = query.filter(
            or_(
                *[
                    or_(
                        func.lower(applied_model) == value.lower(),
                        func.lower(desired_model) == value.lower(),
                    )
                    for value in models
                ]
            )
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
        before={"tags": before}, after={"tags": after, "added": added, "removed": removed},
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
    row = (
        db.query(RuntimeTag)
        .filter(
            RuntimeTag.runtime_id == runtime_id,
            func.lower(RuntimeTag.tag) == normalized.lower(),
        )
        .first()
    )
    if row is None:
        raise ApiError(404, "TAG_NOT_FOUND", "该 Runtime 未使用此标签")
    before = _runtime_tags(db, runtime_id)
    db.delete(row)
    db.flush()
    after = _runtime_tags(db, runtime_id)
    record_audit(
        db, action="runtime.tags.delete", target_type="runtime", target_id=runtime_id,
        outcome="success", actor_id=principal.user_id,
        request_id=request_id(request) or None, ip_address=client_ip(request) or None,
        before={"tags": before}, after={"tags": after, "removed": row.tag},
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
    for applied_json, desired_version_id in (
        db.query(Runtime.applied_config_json, Runtime.desired_version_id)
        .filter(Runtime.id.in_(runtime_ids))
        .all()
    ):
        model = _json_model(applied_json)
        if model:
            models.add(model)
        if desired_version_id:
            version_ids.add(desired_version_id)
    if version_ids:
        for (body_json,) in (
            db.query(ConfigVersion.body_json)
            .filter(ConfigVersion.id.in_(version_ids))
            .all()
        ):
            model = _json_model(body_json)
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
    options["nodes"] = [
        {"id": row[0], "name": row[1]}
        for row in db.query(Node.id, Node.name)
        .join(Runtime, Runtime.node_id == Node.id)
        .filter(Runtime.id.in_(runtime_ids))
        .distinct()
        .order_by(Node.name)
        .all()
    ]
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
    return ok(request, _runtime_dict(runtime, db))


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
        },
    )
