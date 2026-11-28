"""``revoked`` 终态的**条件 UPDATE 原子写闸**（v1.2 W4-R2-FIX-BE7，结构消环）。

为什么放弃 ``SELECT ... FOR UPDATE`` 路线（人类裁决 B）
-----------------------------------------------------
BE3 用 ``SELECT ... FOR UPDATE`` 把注销做成「行锁不变量」，BE4/BE5/BE6 再靠**显式锁序
统一**去消灭随之而来的死锁环。但这条路线有一个**无法用显式锁序穷举覆盖**的锁源：

PostgreSQL 在插入/更新子行的外键列时，会对**父行**取 ``FOR KEY SHARE``（持有到事务
结束）。``FOR KEY SHARE`` 与 ``FOR UPDATE`` **冲突**，而它的取得顺序由**子行**的插入
顺序决定 —— ``fa_runtime_group_members`` / ``fa_config_assignments`` 的主键是 uuid4，
于是 ``canary_service.add_members`` 一次批量插子行时对 ``fa_runtimes`` 的隐式行锁是
**随机排列**，与任何「显式 id 升序」都不共全序（BE6 R1 审查 MAJOR-1：真实入口首次
尝试即 ``40P01``；BE5 R1 Q1/Q2 是它的显式锁版本）。

条件 UPDATE 为什么**结构上**无环
--------------------------------
1. 本模块不再发任何 ``SELECT ... FOR UPDATE``（全仓唯一显式行锁实现点就在这里）。
   ``fa_runtimes`` / ``fa_nodes`` 的行锁只剩两种强度：

   - ``FOR NO KEY UPDATE`` —— 普通 ``UPDATE``（``status`` 不是主键/唯一键列）自动取得；
   - ``FOR KEY SHARE`` —— 子表外键检查的隐式锁。

   PostgreSQL 行锁矩阵里 **这两种互不冲突**（``KEY SHARE`` 只与 ``FOR UPDATE`` 冲突）。
   所以 R↔R、R↔N 的**行级等待边彻底消失**：``add_members`` 的隐式外键锁不再可能挡在
   任何写 R 的事务前面，反之亦然 —— 这是「放弃 FOR UPDATE」换来的结构性质，而不是
   又一条需要维护的锁序。

2. 剩下的跨表边（R ↔ A ``fa_config_assignments`` / V ``fa_config_versions`` /
   N ``fa_nodes``）由**唯一的取得顺序**保证无环：

   **任何写 A/V/N 的事务，必须在第一笔这类写之前先持有它要写的 R 行的写锁**
   （:func:`guard_runtime_write` / :func:`guard_runtime_status` /
   :func:`guard_runtime_rows`：一条 ``UPDATE ... WHERE id=? AND status <> 'revoked'``，
   锁随 UPDATE 一起取得、持有到 commit）。多目标一律 **``runtime_id`` 升序**。

   于是每个事务的取得序列都是「R（升序）→ A/V/N」，全仓所有事务共享同一个全序
   ⇒ 等待图不可能有环（反证：取环上最大的 R 键 ``r*``，其持有者只可能在等更大的 R
   键或 A/V/N，而 A/V/N 的持有者都已先持有自己的 R 键 —— 矛盾）。

3. ``plane._sweep_offline`` 是全仓唯一同时写 N 与 R 的事务，它的 flush 顺序是
   ``fa_nodes`` → ``fa_runtimes``（BE6 审查 P7 实测），即 **N → R**；全仓**没有**先写
   R 再写 N 的路径，所以 N↔R 之间不存在反向边。

终态语义（与 BE3 的行锁逐条等价）
--------------------------------
- 「注销先提交」：本事务的 ``UPDATE ... WHERE status <> 'revoked'`` 在 READ COMMITTED
  下遇到并发更新过的行会**重新判定 WHERE**，因此读到已提交的 ``revoked`` →
  ``rowcount == 0`` → 抛 403 ``RUNTIME_REVOKED`` / ``NODE_REVOKED``，调用方让异常冒泡
  → 事务回滚 → **零写入**；
- 「本事务先提交」：本事务的 ``UPDATE`` 已持有该行写锁到 commit，注销的 ``UPDATE`` 阻塞，
  随后覆盖为 ``revoked`` —— 终态仍由注销赢得，任何在途回执/心跳/HELLO 都不可能把
  ``revoked`` 写回 online/degraded。

两种交错下的终态与 BE3 的 ``FOR UPDATE`` 完全一致，区别只在**锁强度**（NO KEY UPDATE
而不是 FOR UPDATE），而这正是消环所需。

方言
----
v1.1 D1=A 起 PostgreSQL 是唯一发布后端（``console.db.dialect`` 只注册 PG，
``sqlite://`` fail-closed），因此本模块只用 SQLAlchemy 方言中立 API，不判断方言
（``tests/test_pg_only_runtime.py`` 静态门禁）。
"""

from __future__ import annotations

from typing import Any, Iterable, Literal, overload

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


def _device_spec(device_type: str) -> tuple[Any, str, str, str, str]:
    try:
        return _DEVICE_SPECS[device_type]
    except KeyError as exc:  # pragma: no cover - 调用点只有 runtime/node
        raise ValueError(f"未知设备类型 {device_type!r}") from exc


def _reload_row(db: Session, model: Any, device_id: str) -> Runtime | Node | None:
    """锁下重读：``populate_existing`` 丢弃身份映射里可能陈旧的列。

    这既是「行不存在 → 404」的判定依据，也是「已注销 → 403」时把会话内对象刷新为
    **当前行**的手段（否则调用方/审计还会读到陈旧的 ``online``）。
    """
    return db.execute(
        select(model)
        .where(model.id == device_id)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()


def _guard_row(
    db: Session, *, device_type: str, device_id: str, allow_revoked: bool = False
) -> Runtime | Node | None:
    """条件 UPDATE 触锁 + ``revoked`` 终态闸（不改变任何列值）。

    语句：``UPDATE <t> SET status = status WHERE id = ? AND status <> 'revoked'``。

    - ``rowcount == 0`` ⇒ 行已注销或已物理删除 → 锁下重读区分 404 / 403；
    - ``rowcount == 1`` ⇒ 本事务已持有该行 ``FOR NO KEY UPDATE`` 锁到 commit，
      返回的是锁下当前行（``populate_existing`` 已刷新）。

    「只加锁不写值」的语句形式是刻意的：``status`` 不是主键/唯一键列，PG 取的是
    ``FOR NO KEY UPDATE`` 而不是 ``FOR UPDATE`` —— 与子表外键检查的 ``FOR KEY SHARE``
    兼容，因此本闸不会与任何「批量插子行」的事务互相阻塞（结构消环的前提）。
    """
    model, missing_code, missing_message, revoked_code, revoked_message = _device_spec(
        device_type
    )
    result = db.execute(
        update(model)
        .where(model.id == device_id, model.status != "revoked")
        .values(status=model.status)
        # 条件 UPDATE 的结果以 rowcount 为准；会话内同 id 实例由下面的锁下重读刷新，
        # 不用 Python 端条件推断（synchronize_session 的 evaluate/fetch 都可能漏判）。
        .execution_options(synchronize_session=False)
    )
    row = _reload_row(db, model, device_id)
    if result.rowcount == 0:
        if row is None:
            raise ApiError(404, missing_code, missing_message)
        if allow_revoked:
            return None
        raise ApiError(403, revoked_code, revoked_message)
    return row


@overload
def guard_device_write(
    db: Session, *, device_type: str, device_id: str, allow_revoked: Literal[False] = False
) -> Runtime | Node: ...


@overload
def guard_device_write(
    db: Session, *, device_type: str, device_id: str, allow_revoked: Literal[True]
) -> Runtime | Node | None: ...


def guard_device_write(
    db: Session, *, device_type: str, device_id: str, allow_revoked: bool = False
) -> Runtime | Node | None:
    """设备行写闸：条件 UPDATE 触锁 + ``revoked`` 终态判断（内部通用实现）。

    - 设备不存在 → 404（与各入口既有码一致）；
    - ``status == 'revoked'`` → 403（``RUNTIME_REVOKED`` / ``NODE_REVOKED``），调用方必须
      让异常冒泡（事务回滚 → 零写入）；
    - ``allow_revoked=True`` → 已注销时返回 ``None`` 而不抛错（幂等收尾路径）。

    返回的是**持锁的会话内对象**（锁下重读过），调用方后续对 ``status`` 等列的写入都在
    同一事务、同一行锁内，commit 前无人能插入注销。
    """
    return _guard_row(
        db, device_type=device_type, device_id=device_id, allow_revoked=allow_revoked
    )


@overload
def guard_runtime_write(
    db: Session, runtime_id: str, *, allow_revoked: Literal[False] = False
) -> Runtime: ...


@overload
def guard_runtime_write(
    db: Session, runtime_id: str, *, allow_revoked: Literal[True]
) -> Runtime | None: ...


def guard_runtime_write(
    db: Session, runtime_id: str, *, allow_revoked: bool = False
) -> Runtime | None:
    """Runtime 行写闸（条件 UPDATE 触锁 + 默认 ``revoked`` → 403）。

    回执 / 心跳 / HELLO 等「读后计算再写」的入口用它：闸在最前，之后所有读都在锁内、
    所有写都在同一事务，注销无法插进中间。
    """
    return guard_device_write(
        db, device_type="runtime", device_id=runtime_id, allow_revoked=allow_revoked
    )


def guard_runtime_row(db: Session, runtime_id: str) -> Runtime | None:
    """Runtime 行**写锁**（不判 ``revoked``，行不存在返回 ``None``）。

    给「本事务要改 Runtime 的非 status 列」的路径用（``set_desired`` / ``hold_desired`` /
    ``rollback_runtime`` / ``drift_service.correct``）：这些路径的 flush 顺序是 A→R，
    与回执的 R→A 反向，必须在写 A 之前先把 R 行锁拿到手（统一全序的最小元素）。
    """
    model = Runtime
    result = db.execute(
        update(model)
        .where(model.id == runtime_id)
        .values(status=model.status)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount == 0:
        return None
    return _reload_row(db, model, runtime_id)


@overload
def guard_node_write(
    db: Session, node_id: str, *, allow_revoked: Literal[False] = False
) -> Node: ...


@overload
def guard_node_write(
    db: Session, node_id: str, *, allow_revoked: Literal[True]
) -> Node | None: ...


def guard_node_write(
    db: Session, node_id: str, *, allow_revoked: bool = False
) -> Node | None:
    """Node 行写闸（条件 UPDATE 触锁 + 默认 ``revoked`` → 403）。"""
    return guard_device_write(
        db, device_type="node", device_id=node_id, allow_revoked=allow_revoked
    )


def guard_runtime_rows(db: Session, runtime_ids: Iterable[str]) -> list[Runtime]:
    """多目标事务的统一加锁顺序：**按 ``runtime_id`` 升序**逐个取 R 行写锁。

    ``publish_version`` / ``create_canary`` / ``batch_publish`` / ``_expand_next_batch``
    都会在同一个事务里对多台 Runtime 写 A/R。**必须排序**：两次覆盖面重叠的事务若按
    各自业务顺序（发布按模板范围、灰度按成员 ``name`` 序）逐台取锁，就会互为对方的环
    （R↔R ``40P01``）。排序后它们共享同一个全序。

    行锁本身就是这些行随后的写入锁（这些路径本来就要 UPDATE 每一行），所以这里只是把
    加锁时刻提前到事务起点，不放大锁足迹。不存在的行跳过（``None``），由调用方后续的
    写入路径按既有语义报错。
    """
    locked: list[Runtime] = []
    for runtime_id in sorted({rid for rid in runtime_ids if rid}):
        row = guard_runtime_row(db, runtime_id)
        if row is not None:
            locked.append(row)
    return locked


def guard_device_status(
    db: Session, *, device_type: str, device_id: str, status: str, now: str
) -> Runtime | Node:
    """**条件 UPDATE 写 status**（设备通用）：``rowcount == 0`` → 404 / 403。

    见 :func:`guard_runtime_status`。
    """
    model, missing_code, missing_message, revoked_code, revoked_message = _device_spec(
        device_type
    )
    result = db.execute(
        update(model)
        .where(model.id == device_id, model.status != "revoked")
        .values(status=status, updated_at=now)
        .execution_options(synchronize_session=False)
    )
    row = _reload_row(db, model, device_id)
    if result.rowcount == 0:
        if row is None:
            raise ApiError(404, missing_code, missing_message)
        raise ApiError(403, revoked_code, revoked_message)
    return row


def guard_runtime_status(
    db: Session, runtime_id: str, *, status: str, now: str
) -> Runtime:
    """**条件 UPDATE 写 status**：``SET status=?, updated_at=? WHERE id=? AND status<>'revoked'``。

    这是「写 ``fa_runtimes.status``」路径的唯一合法写法（BE7 卡面要求）：单语句原子，
    ``rowcount == 0`` → 403/404，不再 ``SELECT ... FOR UPDATE`` 预锁。

    调用点通常先走一次 :func:`guard_runtime_write`（闸 + 锁），再按锁内读到的值算出
    ``status`` 后调用本函数把值写下去 —— 两次语句都在同一把行锁内，``rowcount`` 必为 1；
    这样既保住「闸在最前」的读一致性，也让 status 的落库语句本身是条件 UPDATE
    （审计/变异检查都以它为承重点）。

    注意：本函数会**锁下重读**返回行（``populate_existing``），因此必须在给该行赋其它
    待写属性**之前**调用（否则会话里未 flush 的改动会被重读覆盖）。
    """
    return guard_device_status(
        db, device_type="runtime", device_id=runtime_id, status=status, now=now
    )


def guard_node_status(db: Session, node_id: str, *, status: str, now: str) -> Node:
    """Node 版 :func:`guard_runtime_status`（``NODE_REVOKED`` 口径）。"""
    return guard_device_status(
        db, device_type="node", device_id=node_id, status=status, now=now
    )


def update_device_status_if_not_revoked(
    db: Session, *, device_type: str, device_id: str, status: str, now: str
) -> bool:
    """**条件 UPDATE**：``status <> 'revoked'`` 才写，按 ``rowcount`` 判定是否写入。

    给断连收尾这类**幂等且允许行已删**的路径用：注销 commit 与本事务交错时，
    注销先行 → ``rowcount == 0`` → 本次写被忽略（终态保持 ``revoked``）；
    本事务先行 → 行锁持有到 commit，注销随后覆盖 → 终态仍是 ``revoked``。
    """
    model = _device_spec(device_type)[0]
    result = db.execute(
        update(model)
        .where(model.id == device_id, model.status != "revoked")
        .values(status=status, updated_at=now)
        .execution_options(synchronize_session=False)
    )
    return bool(result.rowcount)
