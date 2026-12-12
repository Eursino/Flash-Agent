"""双方言原子 upsert 构造（v1.1 设计 §5.2）。

SQLite 与 PG 的 ``INSERT ... ON CONFLICT (cols) DO UPDATE SET ...`` 语义相同，差别只在
方言 ``insert`` 构造器。业务代码统一走这里，禁止 ``sqlite_insert`` / ``postgresql.insert``
字面量（静态门禁 ``audit_sqlite_coupling.py --max-business-adapter 0``）。

用法::

    stmt = upsert_statement(
        db,
        MetricSample,
        values={"runtime_id": rid, "bucket_start": bucket, "sample_count": 3},
        index_elements=[MetricSample.runtime_id, MetricSample.bucket_start],
        update=lambda excluded: {"sample_count": MetricSample.sample_count + excluded.sample_count},
    )
    db.execute(stmt)
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from typing import Any

from console.db.dialect import get_profile

__all__ = ["upsert_statement"]


def upsert_statement(
    target: Any,
    model: type[object],
    values: Mapping[str, Any],
    *,
    index_elements: Iterable[Any],
    update: Callable[[Any], Mapping[str, Any]] | None = None,
):
    """构造 ``INSERT ... ON CONFLICT (...) DO UPDATE``（``target`` 为会话/引擎/URL）。

    ``update`` 收到方言 insert 的 ``excluded`` 伪表；不传时用「冲突列以外全部覆盖」，
    与 ``INSERT OR REPLACE`` 的直觉一致。
    """
    profile = get_profile(target)
    statement = profile.insert_statement(model).values(**dict(values))
    excluded = statement.excluded
    index_names = {_column_name(item) for item in index_elements}
    if update is None:
        set_ = {
            name: getattr(excluded, name)
            for name in values
            if _column_name(name) not in index_names
        }
    else:
        set_ = dict(update(excluded))
    if not set_:
        raise ValueError("upsert 的 SET 为空：除冲突键外没有可更新列")
    return statement.on_conflict_do_update(index_elements=list(index_elements), set_=set_)


def _column_name(item: Any) -> str:
    name = getattr(item, "name", None)
    if name is None:
        name = getattr(item, "key", None)
    return str(name if name is not None else item)
