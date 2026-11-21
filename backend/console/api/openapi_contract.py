"""OpenAPI 契约与实机行为对齐（MINOR-11 / INFO-04）。

两个契约口径缺陷：

1. **MINOR-11 · 422 vs 实机 400**：FastAPI 默认给每个 operation 声明 ``422
   Validation Error``，本项目在 ``console/api/errors.py`` 里把 ``RequestValidationError``
   统一映射为 **400 ``VALIDATION_ERROR``**（统一错误封套）。契约声明 422 会让前端/客户端
   按 422 分支处理，而实机永远返回 400。
2. **INFO-04 · 幂等键必填**：``config:apply`` / ``config:rollback`` /
   ``runtime-groups/{id}/publish`` / ``runtime-groups/{id}/canary`` 缺 ``Idempotency-Key``
   时实机直接 400 ``IDEMPOTENCY_KEY_REQUIRED``，但 OpenAPI 里该 header 标的是可选。

处理方式：在生成 OpenAPI 之后做一次**确定性重写**（不改路由签名，因此不会改变任何
运行时行为）：

* 每个 operation 的 ``422`` 响应整块替换为 ``400`` + 统一错误封套 ``ErrorEnvelope``；
* 移除因此不再被引用的 ``HTTPValidationError`` / ``ValidationError`` 组件；
* 对「实机强制幂等键」的 operation，把 ``Idempotency-Key`` header 标为 ``required: true``。

因此契约没有额外依赖，``scripts/export_openapi.py`` 与运行中的 ``/openapi.json`` 走同一条
路径（都调用 ``app.openapi()``），导出物与实机一致。
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI

#: 实机强制 ``Idempotency-Key`` 的 operation：(method, path)。缺键 → 400 IDEMPOTENCY_KEY_REQUIRED。
IDEMPOTENCY_KEY_REQUIRED_OPERATIONS: frozenset[tuple[str, str]] = frozenset(
    {
        ("post", "/api/v1/runtimes/{runtime_id}/config:apply"),
        ("post", "/api/v1/runtimes/{runtime_id}/config:rollback"),
        ("post", "/api/v1/runtime-groups/{group_id}/publish"),
        ("post", "/api/v1/runtime-groups/{group_id}/canary"),
    }
)

IDEMPOTENCY_HEADER_NAME = "idempotency-key"

#: 统一错误封套（见 ``console/api/errors.py::error_payload``）。
ERROR_ENVELOPE_SCHEMA: dict[str, Any] = {
    "title": "ErrorEnvelope",
    "type": "object",
    "properties": {
        "error": {
            "type": "object",
            "properties": {
                "code": {"type": "string"},
                "message": {"type": "string"},
                "details": {"type": "object"},
            },
            "required": ["code", "message"],
        },
        "request_id": {"type": "string"},
    },
    "required": ["error"],
}

VALIDATION_ERROR_DESCRIPTION = (
    "请求参数校验失败（实机返回 400 VALIDATION_ERROR；不再声明 FastAPI 默认的 422）"
)


def align_validation_responses(spec: dict[str, Any]) -> None:
    """把每个 operation 的 ``422`` 换成实机真实的 ``400 VALIDATION_ERROR``（就地修改）。"""
    components = spec.setdefault("components", {}).setdefault("schemas", {})
    components.setdefault("ErrorEnvelope", ERROR_ENVELOPE_SCHEMA)
    for path_item in (spec.get("paths") or {}).values():
        if not isinstance(path_item, dict):
            continue
        for method, operation in path_item.items():
            if not isinstance(operation, dict) or "responses" not in operation:
                continue
            responses = operation["responses"]
            if "422" not in responses:
                continue
            responses.pop("422")
            # 已经声明 400 的 operation 保留原声明（理论上不存在，防御性处理）
            responses.setdefault(
                "400",
                {
                    "description": VALIDATION_ERROR_DESCRIPTION,
                    "content": {
                        "application/json": {
                            "schema": {"$ref": "#/components/schemas/ErrorEnvelope"}
                        }
                    },
                },
            )
    # 422 已不存在 → 这两个组件不再被引用，删掉避免误导客户端生成无效类型。
    for retired in ("HTTPValidationError", "ValidationError"):
        components.pop(retired, None)


def mark_idempotency_key_required(spec: dict[str, Any]) -> None:
    """实机强制幂等键的 operation，契约里把 ``Idempotency-Key`` 标为必填。"""
    for path, path_item in (spec.get("paths") or {}).items():
        if not isinstance(path_item, dict):
            continue
        for method, operation in path_item.items():
            if (method, path) not in IDEMPOTENCY_KEY_REQUIRED_OPERATIONS:
                continue
            if not isinstance(operation, dict):
                continue
            for parameter in operation.get("parameters") or []:
                if str(parameter.get("name", "")).lower() == IDEMPOTENCY_HEADER_NAME:
                    parameter["required"] = True
                    parameter.setdefault("schema", {})
                    parameter["schema"]["minLength"] = 1


def align_spec(spec: dict[str, Any]) -> dict[str, Any]:
    align_validation_responses(spec)
    mark_idempotency_key_required(spec)
    return spec


def install_openapi_alignment(app: FastAPI) -> None:
    """把 ``app.openapi`` 包一层对齐处理（FastAPI 官方支持的自定义契约入口）。"""
    original = app.openapi

    def custom_openapi() -> dict[str, Any]:
        if app.openapi_schema:
            return align_spec(app.openapi_schema)
        return align_spec(original())

    app.openapi = custom_openapi  # type: ignore[method-assign]
