"""``revoked`` 终态的**原子**写闸：行锁把注销做成数据库不变量（v1.2 W4-R2-FIX-BE3）。

背景（审查 MINOR-1，``code_review_report_v12_w4_r2_fix_be2_r1.md`` §7）
--------------------------------------------------------------------
P1-1 / BE2 的终态闸是 **check-then-write**：

1. 回执事务读 ``status``（读到 ``online``）；
2. 注销事务 ``UPDATE ... SET status='revoked'`` 并 **commit**；
3. 回执事务继续把 ``status`` 写回 ``online`` / ``degraded`` 并 commit → 终态被覆盖。

同样的窗口也在心跳（P1-1 的 read-then-write）、HELLO 与断连收尾上：读与写不是同一个
原子动作，注销 commit 只要落在中间就能被覆盖。

收口方式
--------
- :func:`lock_runtime_for_write` / :func:`lock_node_for_write`：``SELECT ... FOR UPDATE``
  行锁 + ``populate_existing``，**锁持有到本事务 commit**：

  - 注销先提交 → 本事务的 ``FOR UPDATE`` 阻塞到它提交，随后读到**已提交的
    ``revoked``** → 403，事务回滚、零写入（顺序语义与 BE2 一致）；
  - 本事务先加锁 → 注销事务的 ``UPDATE`` 阻塞到本事务提交，再写入 ``revoked``
    —— 终态由**后提交的注销**赢得；回执只能先落地、不可能覆盖 ``revoked``。

  ``populate_existing`` 保证拿到锁下的**当前行**，不会复用会话身份映射里的旧
  ``status``（否则仍是 check-then-write）。

- :func:`update_device_status_if_not_revoked`：**条件 UPDATE + rowcount 判定**
  （``UPDATE ... WHERE id=:id AND status <> 'revoked'``），给「行可能已不存在」的幂等
  收尾路径用；``rowcount == 0`` 表示注销已生效（或行已删）→ 调用方忽略该次写。

方言
----
v1.1 D1=A 起 PostgreSQL 是唯一发布后端（``console.db.dialect`` 只注册 PG，
``sqlite://`` fail-closed），因此行锁即 PG 行级锁；卡面「PG/SQLite 双方言一致」在
v1.1 后收敛为「单一 PG 语义」，不需要 SQLite 写闸特例。本模块只用 SQLAlchemy 方言
中立 API，不判断方言（``tests/test_pg_only_runtime.py`` 静态门禁）。
"""

from __future__ import annotations

from typing import Any, Literal, overload

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from console.api.errors import ApiError
from console.db.models import Node, Runtime

#: device_type → (模型, 404 码, 404 文案, 403 码, 403 文案)
_DEVICE_SPECS: dict[str, tuple[Any, str, str, str, str]] = {
    "runtime": (
        Runtime,
        "RUNTIME_NOT_FOUND",
        "Runtime 不存在",
        "RUNTIME_REVOKED",
        "Runtime 已注销，拒绝写库",
    ),
    "node": (
        Node,
        "NODE_NOT_FOUND",
        "Node 不存在",
        "NODE_REVOKED",
        "Node 已注销，拒绝写库",
    ),
}


@overload
def _lock_device_for_write(
    db: Session, *, device_type: str, device_id: str, allow_revoked: Literal[False] = False
) -> Runtime | Node: ...


@overload
def _lock_device_for_write(
    db: Session, *, device_type: str, device_id: str, allow_revoked: Literal[True]
) -> Runtime | Node | None: ...


def _lock_device_for_write(
    db: Session, *, device_type: str, device_id: str, allow_revoked: bool = False
) -> Runtime | Node | None:
    """行锁 + ``revoked`` 终态闸（内部通用实现，对外用两个类型化包装）。

    - 设备不存在 → 404（与各入口既有码一致）；
    - ``status == 'revoked'`` → 403 ``RUNTIME_REVOKED`` / ``NODE_REVOKED``；
      调用方必须让异常冒泡（事务回滚 → 零写入）；
    - ``allow_revoked=True`` → 已注销时返回 ``None`` 而不抛错（幂等收尾路径）。

    返回的是**持锁的会话内对象**（``populate_existing`` 已刷新为锁下当前行），调用方
    后续对 ``status`` 等列的写入都在同一事务、同一行锁内，commit 前无人能插入注销。
    """
    try:
        model, missing_code, missing_message, revoked_code, revoked_message = _DEVICE_SPECS[
            device_type
        ]
    except KeyError as exc:  # pragma: no cover - 调用点只有 runtime/node
        raise ValueError(f"未知设备类型 {device_type!r}") from exc

    stmt = (
        select(model)
        .where(model.id == device_id)
        .with_for_update()
        # 关键：锁下重读，丢弃身份映射里可能陈旧的 status（否则仍是 check-then-write）。
        .execution_options(populate_existing=True)
    )
    device = db.execute(stmt).scalar_one_or_none()
    if device is None:
        raise ApiError(404, missing_code, missing_message)
    if device.status == "revoked":
        if allow_revoked:
            return None
        raise ApiError(403, revoked_code, revoked_message)
    return device


@overload
def lock_runtime_for_write(
    db: Session, runtime_id: str, *, allow_revoked: Literal[False] = False
) -> Runtime: ...


@overload
def lock_runtime_for_write(
    db: Session, runtime_id: str, *, allow_revoked: Literal[True]
) -> Runtime | None: ...


def lock_runtime_for_write(
    db: Session, runtime_id: str, *, allow_revoked: bool = False
) -> Runtime | None:
    """Runtime 行锁 + 终态闸（默认 revoked → 403）。"""
    return _lock_device_for_write(
        db, device_type="runtime", device_id=runtime_id, allow_revoked=allow_revoked
    )


@overload
def lock_node_for_write(
    db: Session, node_id: str, *, allow_revoked: Literal[False] = False
) -> Node: ...


@overload
def lock_node_for_write(
    db: Session, node_id: str, *, allow_revoked: Literal[True]
) -> Node | None: ...


def lock_node_for_write(
    db: Session, node_id: str, *, allow_revoked: bool = False
) -> Node | None:
    """Node 行锁 + 终态闸（默认 revoked → 403）。"""
    return _lock_device_for_write(
        db, device_type="node", device_id=node_id, allow_revoked=allow_revoked
    )


def update_device_status_if_not_revoked(
    db: Session, *, device_type: str, device_id: str, status: str, now: str
) -> bool:
    """**条件 UPDATE**：``status <> 'revoked'`` 才写，按 ``rowcount`` 判定是否写入。

    给断连收尾这类**幂等且允许行已删**的路径用：注销 commit 与本事务交错时，
    注销先行 → ``rowcount == 0`` → 本次写被忽略（终态保持 ``revoked``）；
    本事务先行 → 行锁持有到 commit，注销随后覆盖 → 终态仍是 ``revoked``。
    """
    try:
        model = _DEVICE_SPECS[device_type][0]
    except KeyError as exc:  # pragma: no cover - 调用点只有 runtime/node
        raise ValueError(f"未知设备类型 {device_type!r}") from exc
    result = db.execute(
        update(model)
        .where(model.id == device_id, model.status != "revoked")
        .values(status=status, updated_at=now)
        # 条件 UPDATE 的结果以 rowcount 为准；会话里若有同 id 实例，让它失效而不是
        # 用 Python 端条件推断（synchronize_session='fetch'/'evaluate' 都可能漏判）。
        .execution_options(synchronize_session=False)
    )
    return bool(result.rowcount)
