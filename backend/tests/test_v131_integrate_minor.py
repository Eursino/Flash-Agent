"""v1.3.1 INTEGRATE：清账 3 条 secret-ref 审查 MINOR 的回归用例（t_157414cf）。

对应 ``docs/code_review_report_v131_wecom_secret_ref_be_r1.md``：

- **MINOR-2**：删除守卫 / 引用清单必须覆盖 ``settings.bot_secret_ref``（非 FK 引用）。
  修复前 ``GET /secrets/{id}/referrers`` 报「无引用」、``delete_secret`` 放行，删完该
  Runtime 的整份 ``CONFIG_FETCH`` 变成 ``409 CONFIG_INVALID``。
- **MINOR-3**：导出→导入在目标环境缺密钥时不能整包硬 400，应与通道级 ``secret_ref``
  同口径（warning + 置空），通道本身照常导入。
- **MINOR-1**（文档）不涉及行为，见 ``docs/deployment/07_config_secrets.md`` §4.1/§5.4。

（http-catalog 的 MINOR-1 默认值回归在 ``tests/test_v131_http_channel_catalog.py::
test_write_tool_gate_default_is_fail_closed``；MINOR-2/3 为 docstring 与证据口径修正。）
"""

from __future__ import annotations

import json

import pytest

from console.security import secretbox
from tests.confirm_helpers import confirmed

MASTER_KEY = "integrate-minor-master-key-32-chars!!"
SECRET_VALUE = "minor-bot-secret-REAL-VALUE"
NOW = "2026-11-30T00:00:00Z"
REFERRERS_PATH = "/api/v1/secrets/{secret_id}/referrers"


@pytest.fixture()
def master_key(monkeypatch):
    monkeypatch.setenv("FA_MASTER_KEY", MASTER_KEY)
    monkeypatch.delenv("FA_MASTER_KEY_PREVIOUS", raising=False)
    monkeypatch.delenv("FA_MASTER_KEY_VERSION", raising=False)
    secretbox.reset_key_cache()
    yield
    secretbox.reset_key_cache()


def _create_secret(client, headers, name: str = "wecom-bot") -> dict:
    response = client.post(
        "/api/v1/secrets", json={"name": name, "value": SECRET_VALUE}, headers=headers
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]


def _seed_runtime(client) -> str:
    from console.db.models import Runtime

    factory = client.app.state.session_factory
    with factory() as session:
        session.add(
            Runtime(
                id="rt-minor",
                name="rt-minor",
                status="online",
                runtime_version="0.1.0",
                protocol_version="1.0",
                capabilities_json=json.dumps(["wecom_ws"]),
                created_at=NOW,
                updated_at=NOW,
            )
        )
        session.commit()
    return "rt-minor"


def _add_channel_with_ref(client, *, ref: str, name: str = "wecom-ref", ch_id: str = "ch-ref"):
    from console.db.models import Channel

    factory = client.app.state.session_factory
    with factory() as session:
        session.add(
            Channel(
                id=ch_id,
                name=name,
                channel_type="wecom",
                runtime_id="rt-minor",
                settings_json=json.dumps(
                    {"bot_id": f"bot-{ch_id}", "bot_secret_ref": ref}
                ),
                created_at=NOW,
                updated_at=NOW,
            )
        )
        session.commit()


def _set_channel_settings(client, ch_id: str, settings: dict) -> None:
    from console.db.models import Channel

    factory = client.app.state.session_factory
    with factory() as session:
        channel = session.get(Channel, ch_id)
        channel.settings_json = json.dumps(settings)
        session.commit()


def _delete_secret(client, headers, secret_id: str):
    gate = confirmed(
        client, headers, action="secret.delete", target_type="secret", target_id=secret_id
    )
    return client.delete(f"/api/v1/secrets/{secret_id}", headers={**headers, **gate})


# ---------------------------------------------------------------------------
# MINOR-2：引用清单 / 删除守卫覆盖 settings.bot_secret_ref（名称与 id 两种写法）
# ---------------------------------------------------------------------------
def test_referrers_and_delete_guard_cover_channel_settings_ref_by_name(
    client, admin_headers, master_key
):
    _seed_runtime(client)
    secret = _create_secret(client, admin_headers)
    _add_channel_with_ref(client, ref=secret["name"])

    listing = client.get(REFERRERS_PATH.format(secret_id=secret["id"]), headers=admin_headers)
    assert listing.status_code == 200, listing.text
    data = listing.json()["data"]
    assert data["references_count"] == 1, data
    assert data["references"] == [
        {"resource_type": "channel", "resource_id": "ch-ref", "name": "wecom-ref"}
    ]
    assert SECRET_VALUE not in listing.text

    # 同源：查询说被引用 ⇒ 删除必须 409（不再是「无引用可删」）
    denied = _delete_secret(client, admin_headers, secret["id"])
    assert denied.status_code == 409, denied.text
    error = denied.json()["error"]
    assert error["code"] == "SECRET_IN_USE"
    assert error["details"]["references_count"] == 1

    # 解除引用（改通道设置）⇒ 清单变空、删除放行（不误伤可删密钥）
    _set_channel_settings(client, "ch-ref", {"bot_id": "bot-ch-ref", "bot_secret_ref": ""})
    after = client.get(
        REFERRERS_PATH.format(secret_id=secret["id"]), headers=admin_headers
    ).json()["data"]
    assert after == {"secret_id": secret["id"], "references": [], "references_count": 0}
    assert _delete_secret(client, admin_headers, secret["id"]).status_code == 204


def test_referrers_match_channel_settings_ref_written_as_secret_id(
    client, admin_headers, master_key
):
    """「从资源插入」路径写的是密钥 id：同样算引用（与 find_secret_by_ref 同口径）。"""
    _seed_runtime(client)
    secret = _create_secret(client, admin_headers, name="wecom-bot-by-id")
    _add_channel_with_ref(client, ref=secret["id"], name="wecom-id-ref", ch_id="ch-id-ref")

    data = client.get(
        REFERRERS_PATH.format(secret_id=secret["id"]), headers=admin_headers
    ).json()["data"]
    assert data["references"] == [
        {"resource_type": "channel", "resource_id": "ch-id-ref", "name": "wecom-id-ref"}
    ]
    assert _delete_secret(client, admin_headers, secret["id"]).status_code == 409


def test_blocked_delete_keeps_config_fetch_valid(client, admin_headers, master_key):
    """删除被拦下之后，该 Runtime 的 CONFIG_FETCH 仍能成功（不会再变 CONFIG_INVALID）。"""
    from tests.test_v131_integrate_combo import _fetch, _seed

    seed = _seed(client.app)  # Runtime + 企微通道(bot_secret_ref) + 已发布版本
    fetched = _fetch(client.app, seed["version_id"])
    assert fetched["secrets"], "引用可解析 ⇒ 下发正常"

    secret_id = None
    from console.db.models import Secret
    from sqlalchemy import select

    with client.app.state.session_factory() as session:
        secret_id = session.scalar(select(Secret.id).where(Secret.name == "wecom-bot"))
    assert secret_id, "种子密钥必须存在"

    denied = _delete_secret(client, admin_headers, secret_id)
    assert denied.status_code == 409, denied.text
    assert denied.json()["error"]["code"] == "SECRET_IN_USE"

    # 引用仍可解析，配置下发不受影响（fail-closed 的源头没被删掉）
    again = _fetch(client.app, seed["version_id"])
    assert again["secrets"] == fetched["secrets"]


# ---------------------------------------------------------------------------
# MINOR-3：导出 → 导入，目标环境缺密钥时 warning + 置空（不硬 400）
# ---------------------------------------------------------------------------
def _bundle_with_channel(*, name: str, bot_id: str, ref: str) -> dict:
    return {
        "export_schema_version": "1.0",
        "channels": [
            {
                "name": name,
                "channel_type": "wecom",
                "settings": {"bot_id": bot_id, "bot_secret_ref": ref},
            }
        ],
    }


def test_import_missing_bot_secret_ref_degrades_to_warning(
    client, admin_headers, master_key
):
    _seed_runtime(client)
    bundle = _bundle_with_channel(
        name="wecom-imported", bot_id="bot-imported", ref="ghost-ref"
    )
    response = client.post(
        "/api/v1/config-import", json={"bundle": bundle}, headers=admin_headers
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["created"]["channels"] == ["wecom-imported"], data
    assert any("ghost-ref" in note for note in data["warnings"]), data["warnings"]

    channels = client.get("/api/v1/channels", headers=admin_headers).json()["items"]
    imported = next(item for item in channels if item["name"] == "wecom-imported")
    assert imported["settings"]["bot_secret_ref"] == "", "缺密钥必须置空，不能留悬空引用"


def test_import_keeps_bot_secret_ref_when_secret_exists(
    client, admin_headers, master_key
):
    """目标环境已有同名密钥时，引用原样保留（宽松口径不吞正常引用）。"""
    _seed_runtime(client)
    _create_secret(client, admin_headers, name="wecom-bot")
    bundle = _bundle_with_channel(
        name="wecom-imported-ok", bot_id="bot-imported-ok", ref="wecom-bot"
    )
    response = client.post(
        "/api/v1/config-import", json={"bundle": bundle}, headers=admin_headers
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["created"]["channels"] == ["wecom-imported-ok"], data
    assert not [note for note in data["warnings"] if "bot_secret_ref" in note], data["warnings"]

    channels = client.get("/api/v1/channels", headers=admin_headers).json()["items"]
    imported = next(item for item in channels if item["name"] == "wecom-imported-ok")
    assert imported["settings"]["bot_secret_ref"] == "wecom-bot"
