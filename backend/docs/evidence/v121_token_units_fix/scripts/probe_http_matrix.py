"""证伪探针（t_9bd98757 / MAJOR-1）：3 个写接口 × 3 个审查输入的真实状态码。

只在 ``before``（9f76b16）与 ``after``（修复分支）两棵树上跑同一份文件，打印状态码矩阵；
本文件**不做断言**（基线上必然红），结论见工程日志。
"""

from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient

MALFORMED = ["²", "1²", "9" * 4301]


def _full_config(**provider_fields):
    from shared.protocols.config_schema import default_runtime_config

    body = default_runtime_config()
    body["provider"].update(provider_fields)
    return body


def _preset(raw):
    return {
        "name": f"probe-{uuid.uuid4().hex[:8]}",
        "base_url": "http://mock-llm:8090/v1",
        "model_id": "mock-small",
        "provider_kind": "openai_compatible",
        "options": {"max_tokens": raw},
    }


@pytest.fixture()
def client(seeded):
    with TestClient(seeded, base_url="http://testserver", raise_server_exceptions=False) as c:
        yield c


def test_probe_matrix(client, admin_headers):
    tpl = client.post(
        "/api/v1/config-templates",
        json={
            "name": f"probe-tpl-{uuid.uuid4().hex[:8]}",
            "scope_type": "global",
            "scope_id": "",
            "body": _full_config(),
        },
        headers=admin_headers,
    )
    template_id = tpl.json()["data"]["id"]
    rows = []
    for raw in MALFORMED:
        label = raw if len(raw) < 6 else f"{raw[:4]}…({len(raw)} 位)"
        cv = client.post(
            "/api/v1/config-versions",
            json={"template_id": template_id, "body": _full_config(max_tokens=raw), "change_summary": "probe"},
            headers=admin_headers,
        )
        ct = client.post(
            "/api/v1/config-templates",
            json={
                "name": f"probe-tpl-{uuid.uuid4().hex[:8]}",
                "scope_type": "global",
                "scope_id": "",
                "body": _full_config(max_tokens=raw),
            },
            headers=admin_headers,
        )
        pp = client.post("/api/v1/provider-presets", json=_preset(raw), headers=admin_headers)
        rows.append((label, cv.status_code, ct.status_code, pp.status_code))

    print("\nPROBE M1  (input, /config-versions, /config-templates, /provider-presets)")
    for row in rows:
        print("PROBE M1 ", row)
    print("PROBE M1 500_count =", sum(1 for row in rows for code in row[1:] if code == 500))


def test_probe_runtime_side():
    from runtime import startup_validation

    for raw in MALFORMED:
        label = raw if len(raw) < 6 else f"{raw[:4]}…({len(raw)} 位)"
        body = _full_config(max_tokens=raw)
        for name, fn in (("config_errors", startup_validation.config_errors), ("schema_errors", startup_validation.schema_errors)):
            try:
                result = fn(body)
                print(f"PROBE M1R {label} {name} -> {len(result)} errors")
            except Exception as exc:  # noqa: BLE001
                print(f"PROBE M1R {label} {name} -> RAISED {type(exc).__name__}: {str(exc)[:60]}")
