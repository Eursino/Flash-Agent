"""JSON 列类型与路径表达式（双方言，v1.1 设计 §4.1/§5.4）。

业务代码**不判断方言**：``json_text`` 统一走方言 profile（SQLite ``json_extract`` /
PG ``->>``），``JSONDoc`` 是「SQLite 渲染成 TEXT、PG 渲染成 JSONB」的列类型。

为什么还需要 ``JSONDoc``
------------------------
v1.0 的 16 个 JSON 列都是 ``TEXT`` + ``CHECK (json_valid(col))``。迁移到 PG 后：
SQLite 侧 DDL 必须保持逐字节等价（``test_db_schema`` 门禁），PG 侧必须是 ``jsonb``
+ ``CHECK (jsonb_typeof(col) = 'object'|'array')``。``JSON().with_variant(JSONB(),
"postgresql")`` 让同一份 ORM 声明在两侧渲染出各自的正确 DDL。

迁移侧的 CHECK 文本由 ``profile.json_type_check(column)`` 生成（SQLite →
``json_valid``，PG → ``jsonb_typeof``）；列本身仍由 W3-3 的迁移改建。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import JSON
from sqlalchemy.dialects.postgresql import JSONB

from console.db.dialect import get_profile

#: 双方言 JSON 列类型（SQLite → TEXT；PG → jsonb）。
JSONDoc = JSON().with_variant(JSONB(), "postgresql")

__all__ = ["JSONDoc", "json_text", "json_type_check"]


def json_text(target: Any, column: Any, *path: str):
    """JSON 路径 → 文本表达式（``target`` 可以是 URL / Engine / Connection / Session）。

    ``json_text(session, FaRuntime.applied_config_json, "model", "name")`` 在两侧等价：
    SQLite ``json_extract(col, '$.model.name')``、PG ``col -> 'model' ->> 'name'``。
    """
    return get_profile(target).json_text(column, *path)


def json_type_check(
    target: Any, column: str, *, allow_array: bool = False
) -> str:
    """JSON 列 CHECK 的方言渲染（迁移/DDL 用，见设计 §5.4 列级语义表）。"""
    return get_profile(target).json_type_check(column, allow_array=allow_array)
