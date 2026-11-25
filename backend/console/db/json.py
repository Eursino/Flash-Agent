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

import json as _json
from typing import Any

from sqlalchemy import JSON, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.types import TypeDecorator

from console.db.dialect import get_profile

#: 双方言 JSON 列类型（SQLite → TEXT；PG → jsonb）。
JSONDoc = JSON().with_variant(JSONB(), "postgresql")

__all__ = ["JSONDoc", "JSONText", "json_text", "json_type_check", "json_valid"]


def json_text(target: Any, column: Any, *path: str):
    """JSON 路径 → 文本表达式（``target`` 可以是 URL / Engine / Connection / Session）。

    ``json_text(session, FaRuntime.applied_config_json, "model", "name")`` 在两侧等价：
    SQLite ``json_extract(col, '$.model.name')``、PG ``col -> 'model' ->> 'name'``。
    """
    return get_profile(target).json_text(column, *path)


def json_valid(target: Any, column: Any):
    """「列内容是可做路径取值的 JSON」布尔表达式（SQLite ``json_valid``；PG 恒真）。

    与 :func:`json_text` 配对使用：``case((json_valid(s, col), json_text(s, col, ...)))``。
    """
    return get_profile(target).json_valid(column)


class JSONText(TypeDecorator[str]):
    """v1.0 JSON 列的双方言列类型：SQLite = ``TEXT``（逐字节等价），PG = ``jsonb``。

    为什么不是 :data:`JSONDoc`
    --------------------------
    v1.0 的 22 个 JSON 列在业务层是**字符串**（``json.dumps`` 写入、``json.loads`` 读出），
    ``JSON``/``JSONB`` 原生类型会把字符串再序列化一次（双重编码），SQLite 侧语义就变了。
    这里用 ``TypeDecorator`` 只改**绑定/取回**的转换，不改业务契约：

    - 绑定：SQLite 原样透传（v1.0 行为逐字不变）；PG 先 ``json.loads`` 成 Python 对象，
      再交给 SQLAlchemy 的 ``JSONB`` 处理器（psycopg 需要 ``Jsonb`` 适配器，
      「dict 直接绑」会 ``cannot adapt type 'dict'``）；
    - 取回：SQLite 原样返回字符串；PG 把 jsonb 反序列化出的 dict/list 重新
      ``json.dumps``（紧凑分隔符、不转义中文）成字符串，业务层继续按 JSON 文本消费；
    - DDL：SQLite → ``TEXT``（``test_db_schema`` 逐字节护栏不受影响）；PG → ``jsonb``
      （与迁移 0001–0011 的 PG 分支一致，``jsonb_typeof`` CHECK 继续兜底形状）。

    W3-5 PG 全量矩阵暴露：ORM 声明 ``Text`` 时 PG 语句带 ``::VARCHAR`` 绑定，
    写 jsonb 列直接 ``DatatypeMismatch``（列 is of type jsonb but expression is of type
    character varying）。此类型让「同一份 ORM 声明」在两个方言都写对。
    """

    impl = Text
    cache_ok = True

    def load_dialect_impl(self, dialect):  # noqa: ANN001, ANN201 - SQLAlchemy 钩子
        if dialect.name == "postgresql":
            return dialect.type_descriptor(JSONB())
        return dialect.type_descriptor(Text())

    def bind_processor(self, dialect):  # noqa: ANN001, ANN201
        """SQLite 不需要处理；PG 用 ``Jsonb`` 适配器（``None`` 必须是 SQL NULL）。

        注意 **不要**复用 ``JSONB`` 自带的绑定处理器：它会把 ``None`` 包成
        ``Jsonb(None)``（jsonb 字面量 ``null``），而 v1.0 的 JSON 列大多可空，
        ``CHECK (col IS NULL OR jsonb_typeof(col)='object')`` 会直接拒绝写入。
        """
        if dialect.name != "postgresql":
            return None
        from psycopg.types.json import Jsonb

        def process(value: object) -> object:
            if value is None:
                return None
            if isinstance(value, bytes):
                value = value.decode("utf-8")
            if isinstance(value, str):
                value = _json.loads(value)
            return Jsonb(value)

        return process

    def result_processor(self, dialect, coltype):  # noqa: ANN001, ANN201
        if dialect.name != "postgresql":
            return None

        def process(value: object) -> object:
            if isinstance(value, (dict, list)):
                # 与 json.dumps 默认分隔符一致（SQLite 侧存的就是业务 json.dumps 文本），
                # 避免 PG 读回时把 `"k": 1` 变成 `"k":1` 而破坏既有断言/审计摘要。
                return _json.dumps(value, ensure_ascii=False)
            return value

        return process


def json_type_check(
    target: Any, column: str, *, allow_array: bool = False
) -> str:
    """JSON 列 CHECK 的方言渲染（迁移/DDL 用，见设计 §5.4 列级语义表）。"""
    return get_profile(target).json_type_check(column, allow_array=allow_array)
