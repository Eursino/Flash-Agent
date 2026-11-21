"""MINOR-11 / INFO-04 回归：OpenAPI 契约必须与实机行为一致。

* MINOR-11：FastAPI 默认给每个 operation 声明 ``422 Validation Error``，但本项目的
  ``RequestValidationError`` 处理器统一返回 **400 ``VALIDATION_ERROR``**（统一错误封套）。
  契约声明 422 会让前端按 422 分支处理，而实机永远 400。
* INFO-04：``config:apply`` / ``config:rollback`` / 分组批量发布 / 灰度创建 实机强制
  ``Idempotency-Key``（缺键 400 ``IDEMPOTENCY_KEY_REQUIRED``），契约却标可选。
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from console.api.openapi_contract import IDEMPOTENCY_KEY_REQUIRED_OPERATIONS


def _operations(spec: dict):
    for path, path_item in spec["paths"].items():
        for method, operation in path_item.items():
            if isinstance(operation, dict) and "responses" in operation:
                yield path, method, operation


def test_no_operation_declares_422(app) -> None:
    spec = app.openapi()
    offenders = [
        f"{method.upper()} {path}"
        for path, method, operation in _operations(spec)
        if "422" in operation["responses"]
    ]
    assert not offenders, f"仍有 operation 声明 422（实机是 400）：{offenders}"
    # 每个声明过请求体的 operation 都必须有 400 校验错误口径
    for path, method, operation in _operations(spec):
        if any(param.get("in") == "body" for param in operation.get("parameters") or []):
            continue
        if "requestBody" in operation:
            assert "400" in operation["responses"], f"{method.upper()} {path} 缺 400 声明"
    schemas = spec["components"]["schemas"]
    assert "ErrorEnvelope" in schemas
    assert "HTTPValidationError" not in schemas
    assert "ValidationError" not in schemas


def test_idempotency_key_is_required_where_enforced(app) -> None:
    spec = app.openapi()
    seen: set[tuple[str, str]] = set()
    for path, method, operation in _operations(spec):
        if (method, path) not in IDEMPOTENCY_KEY_REQUIRED_OPERATIONS:
            continue
        headers = [
            parameter
            for parameter in operation.get("parameters") or []
            if str(parameter.get("name", "")).lower() == "idempotency-key"
        ]
        assert headers, f"{method.upper()} {path} 契约里缺少 Idempotency-Key 参数"
        assert headers[0].get("required") is True, (
            f"{method.upper()} {path} 实机强制 Idempotency-Key，契约却标可选（INFO-04）"
        )
        seen.add((method, path))
    assert seen == set(IDEMPOTENCY_KEY_REQUIRED_OPERATIONS), (
        f"契约里未覆盖的强制幂等端点：{set(IDEMPOTENCY_KEY_REQUIRED_OPERATIONS) - seen}"
    )


def test_live_openapi_endpoint_serves_aligned_spec(client: TestClient) -> None:
    """``GET /openapi.json`` 与 ``app.openapi()`` 必须一致（走同一条对齐路径）。"""
    spec = client.get("/openapi.json")
    assert spec.status_code == 200, spec.text
    body = spec.json()
    rollback = body["paths"]["/api/v1/runtimes/{runtime_id}/config:rollback"]["post"]
    assert "422" not in rollback["responses"]
    assert "400" in rollback["responses"]
    key_param = next(
        parameter for parameter in rollback["parameters"]
        if str(parameter.get("name", "")).lower() == "idempotency-key"
    )
    assert key_param["required"] is True


def test_runtime_validation_error_is_400(client: TestClient, admin_headers) -> None:
    """实机行为与契约一致：非法请求体 → 400 VALIDATION_ERROR（不是 422）。"""
    response = client.post(
        "/api/v1/runtimes/does-not-matter/tests",
        json={"level": "not-a-level"},
        headers={**admin_headers, "Idempotency-Key": "minor11-validation"},
    )
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"
