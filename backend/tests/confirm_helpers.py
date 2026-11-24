"""SEC-007 测试辅助：发起并确认一条高风险操作凭据。

用法::

    headers = confirmed(client, admin_headers, action="secret.rotate",
                        target_type="secret", target_id=sid,
                        intent={"value": "new-value"})
    client.post(f"/api/v1/secrets/{sid}/rotate", json={"value": "new-value"},
                headers={**admin_headers, **headers})

``intent`` 必须与随后执行请求体的**同形**摘要输入一致，否则网关会以
``CONFIRMATION_INTENT_MISMATCH`` 拒绝（这正是闸门要防的偷换）。
"""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient

CONFIRMATIONS = "/api/v1/confirmations"


def issue(
    client: TestClient,
    headers: dict[str, str],
    *,
    action: str,
    target_type: str,
    target_id: str,
    intent: Any = None,
    reason: str = "SEC-007 测试",
    ttl_seconds: int | None = None,
) -> dict[str, Any]:
    """POST /confirmations，返回创建响应里的 data（含一次性 confirm_token）。"""
    body: dict[str, Any] = {
        "action": action,
        "target_type": target_type,
        "target_id": target_id,
        "intent": intent or {},
        "reason": reason,
    }
    if ttl_seconds is not None:
        body["ttl_seconds"] = ttl_seconds
    response = client.post(CONFIRMATIONS, json=body, headers=headers)
    assert response.status_code == 201, response.text
    data = response.json()["data"]
    assert data["confirm_token"], "创建响应必须回显一次性 confirm_token"
    return data


def confirm(
    client: TestClient,
    headers: dict[str, str],
    confirmation_id: str,
    *,
    token: str | None = None,
    expect: int = 200,
) -> dict[str, Any]:
    payload = {"token": token} if token is not None else {}
    response = client.post(
        f"{CONFIRMATIONS}/{confirmation_id}/confirm", json=payload, headers=headers
    )
    assert response.status_code == expect, response.text
    return response.json().get("data", {})


def use_headers(confirmation: dict[str, Any]) -> dict[str, str]:
    return {
        "X-Confirmation-Id": confirmation["id"],
        "X-Confirm-Token": confirmation["confirm_token"],
    }


def confirmed(
    client: TestClient,
    headers: dict[str, str],
    *,
    action: str,
    target_type: str,
    target_id: str,
    intent: Any = None,
) -> dict[str, str]:
    """发起 + 本人二次确认，返回可直接附在受保护请求上的两个 header。"""
    data = issue(client, headers, action=action, target_type=target_type,
                 target_id=target_id, intent=intent)
    confirm(client, headers, data["id"], token=data["confirm_token"])
    return use_headers(data)
