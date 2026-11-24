"""第 4 轮复审遗留快修回归用例（MAJOR-01 + MINOR-01..07）。

- MAJOR-01：``PATCH /provider-presets/{id}`` 必须是**部分更新** —— 不带 ``options``
  时不得因只读派生键 ``capabilities`` 报「未知选项」；``GET → PATCH`` 往返成立；
  单字段 PATCH 不得把未提交字段打回默认值。
- MINOR-01：``discover-models`` 需要 **全局范围** 的 providers:write / configs:write；
  group-scope 的 config_editor 必须 403。
- MINOR-02：SSRF 拒止链路本地 / 云元数据地址（169.254.0.0/16、fe80::/10、元数据域名），
  内网本地模型地址仍然放行。
- MINOR-03：响应体上限流式判定（超限立即中断，不整包读入内存）。
- MINOR-04：3xx 显式分类为 ``PROVIDER_DISCOVERY_UPSTREAM_ERROR``（不落到「不是 JSON」）。
- MINOR-05：``base_url`` 不允许 query / fragment。
- MINOR-06：删除被 Provider / MCP / 通道引用的密钥 → 409 ``SECRET_IN_USE`` 附引用清单。
- MINOR-07：别名冲突文案保留两个原始键名。
"""

from __future__ import annotations

import json

import httpx
import pytest

from tests.confirm_helpers import confirmed
from tests.conftest import ADMIN_PASSWORD, ORIGIN, auth_headers, login

MASTER_KEY = "unit-test-master-key-with-32-characters!!"


def _preset_body(name: str = "r5-preset", **overrides) -> dict:
    body = {
        "name": name,
        "base_url": "http://mock-llm:8090/v1",
        "model_id": "mock-small",
        "provider_kind": "openai_compatible",
        "options": {
            "context_window_tokens": 262144,
            "timeout_ms": 120000,
            "max_tokens": 4096,
            "temperature": 0.7,
            "stream": True,
        },
    }
    body.update(overrides)
    return body


def _create_preset(client, admin_headers, name: str = "r5-preset", **overrides) -> dict:
    response = client.post(
        "/api/v1/provider-presets", json=_preset_body(name, **overrides), headers=admin_headers
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]


def _install_transport(client, transport) -> None:
    client.app.state.provider_discovery_transport = transport


# ---------------------------------------------------------------------------
# MAJOR-01：PATCH 部分更新语义
# ---------------------------------------------------------------------------
def test_major01_patch_name_only_is_accepted(client, admin_headers):
    """PATCH 只改名：未提交 options → 不得触发额外参数白名单（capabilities 误报）。"""
    created = _create_preset(client, admin_headers, "patch-name-only")
    response = client.patch(
        f"/api/v1/provider-presets/{created['id']}",
        json={"name": "patch-name-only-renamed"},
        headers=admin_headers,
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["name"] == "patch-name-only-renamed"
    # 未提交字段原样保留（不是被打回默认值）
    assert data["base_url"] == "http://mock-llm:8090/v1"
    assert data["model_id"] == "mock-small"
    assert data["options"]["context_window_tokens"] == 262144
    assert data["options"]["timeout_ms"] == 120000
    assert data["options"]["max_tokens"] == 4096


def test_major01_patch_base_url_only_is_accepted(client, admin_headers):
    created = _create_preset(client, admin_headers, "patch-base-url-only")
    response = client.patch(
        f"/api/v1/provider-presets/{created['id']}",
        json={"base_url": "http://other-llm:8080/v1"},
        headers=admin_headers,
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["base_url"] == "http://other-llm:8080/v1"
    assert data["options"]["context_window_tokens"] == 262144


def test_major01_get_then_patch_roundtrip(client, admin_headers):
    """GET 载荷（含 capabilities）原样 PATCH 回去必须 200，且字段一致（创建→PATCH→GET→再 PATCH）。"""
    created = _create_preset(client, admin_headers, "patch-roundtrip")
    detail = client.get(
        f"/api/v1/provider-presets/{created['id']}", headers=admin_headers
    ).json()["data"]
    assert "capabilities" in detail["options"]

    # 第一次往返：GET 的 options（含只读 capabilities）原样提交
    first = client.patch(
        f"/api/v1/provider-presets/{created['id']}",
        json={"options": detail["options"]},
        headers=admin_headers,
    )
    assert first.status_code == 200, first.text

    # 第二次往返：单字段 PATCH 后再 GET，未提交字段与第一次结果一致
    second = client.patch(
        f"/api/v1/provider-presets/{created['id']}",
        json={"options": {"max_tokens": 512}},
        headers=admin_headers,
    )
    assert second.status_code == 200, second.text

    readback = client.get(
        f"/api/v1/provider-presets/{created['id']}", headers=admin_headers
    ).json()["data"]
    assert readback["options"]["max_tokens"] == 512
    for key in ("context_window_tokens", "timeout_ms", "temperature", "stream", "vendor"):
        assert readback["options"][key] == detail["options"][key], key
    assert readback["options"]["capabilities"] == detail["options"]["capabilities"]
    assert readback["capabilities"] == detail["capabilities"]

    # 只读派生键永远不落库（否则又回到"自己产出的载荷自己拒绝"）
    from console.db.models import ProviderPreset

    factory = client.app.state.session_factory
    with factory() as session:
        stored = session.get(ProviderPreset, created["id"])
        stored_options = json.loads(stored.options_json)
    assert "capabilities" not in stored_options
    assert stored_options["context_window_tokens"] == 262144


def test_major01_patch_single_option_keeps_other_fields(client, admin_headers):
    """提交 options 时是浅合并：PATCH 一个 max_tokens 不能把上下文窗口打回默认值。"""
    created = _create_preset(client, admin_headers, "patch-merge-options")
    response = client.patch(
        f"/api/v1/provider-presets/{created['id']}",
        json={"options": {"max_tokens": 2048}},
        headers=admin_headers,
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["options"]["max_tokens"] == 2048
    assert data["options"]["context_window_tokens"] == 262144
    assert data["options"]["timeout_ms"] == 120000


def test_major01_patch_still_rejects_unknown_key(client, admin_headers):
    """部分更新语义不能放松白名单：显式提交未知键仍然 400。"""
    created = _create_preset(client, admin_headers, "patch-unknown-key")
    response = client.patch(
        f"/api/v1/provider-presets/{created['id']}",
        json={"options": {"shell_command": "rm -rf /"}},
        headers=admin_headers,
    )
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "INVALID_PROVIDER_OPTION"
    assert "shell_command" in response.json()["error"]["message"]


# ---------------------------------------------------------------------------
# MINOR-01：require_any 不再 scope-blind
# ---------------------------------------------------------------------------
def test_minor01_group_scope_editor_cannot_discover(client):
    """group-scope 的 config_editor 不能调用全局资源端点（discover-models）。"""
    from console.db.models import Role, User, UserRole
    from console.security.passwords import hash_password
    from shared.protocols.roles import RoleCode

    factory = client.app.state.session_factory
    with factory() as session:
        role = session.query(Role).filter(Role.code == RoleCode.CONFIG_EDITOR.value).one()
        session.add(
            User(
                id="user-group-editor", username="groupeditor", display_name="groupeditor",
                password_hash=hash_password("GroupEditorPassw0rd!2026"), status="active",
                created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
            )
        )
        session.flush()
        session.add(
            UserRole(user_id="user-group-editor", role_id=role.id,
                     scope_type="runtime_group", scope_id="group-under-test")
        )
        session.commit()

    headers = auth_headers(login(client, "groupeditor", "GroupEditorPassw0rd!2026"))
    response = client.post(
        "/api/v1/provider-presets/discover-models",
        json={"base_url": "http://mock-llm:8090/v1"},
        headers=headers,
    )
    assert response.status_code == 403, response.text
    assert "全局" in response.json()["error"]["message"]

    created = client.post(
        "/api/v1/provider-presets",
        json=_preset_body("group-scope-preset"),
        headers=headers,
    )
    assert created.status_code == 403, created.text


# ---------------------------------------------------------------------------
# MINOR-02 / MINOR-05：出站 URL 策略
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "base_url",
    [
        "http://169.254.169.254/latest/meta-data",
        "http://[fe80::1]/v1",
        "http://[::ffff:169.254.169.254]/v1",
        "http://metadata.google.internal/v1",
        "http://169.254.169.254:80/v1",
    ],
)
def test_minor02_metadata_and_link_local_rejected(client, admin_headers, base_url):
    created = client.post(
        "/api/v1/provider-presets",
        json=_preset_body("metadata-host", base_url=base_url),
        headers=admin_headers,
    )
    assert created.status_code == 400, created.text
    assert created.json()["error"]["code"] == "INVALID_URL"

    discovered = client.post(
        "/api/v1/provider-presets/discover-models",
        json={"base_url": base_url},
        headers=admin_headers,
    )
    assert discovered.status_code == 400, discovered.text
    assert discovered.json()["error"]["code"] == "INVALID_URL"


@pytest.mark.parametrize(
    "base_url",
    ["http://127.0.0.1:8080/v1", "http://10.1.2.3:8000/v1", "http://192.168.1.9/v1",
     "http://llama.local:8080/v1"],
)
def test_minor02_local_model_addresses_still_allowed(client, admin_headers, base_url):
    created = _create_preset(client, admin_headers, f"local-{abs(hash(base_url))}", base_url=base_url)
    assert created["base_url"] == base_url.rstrip("/")


@pytest.mark.parametrize(
    "base_url",
    ["http://127.0.0.1:9/v1?x=1", "http://127.0.0.1:9/v1#fragment", "https://api.example.com/v1?a=b"],
)
def test_minor05_query_and_fragment_rejected(client, admin_headers, base_url):
    created = client.post(
        "/api/v1/provider-presets",
        json=_preset_body("query-url", base_url=base_url),
        headers=admin_headers,
    )
    assert created.status_code == 400, created.text
    assert created.json()["error"]["code"] == "INVALID_URL"

    discovered = client.post(
        "/api/v1/provider-presets/discover-models",
        json={"base_url": base_url},
        headers=admin_headers,
    )
    assert discovered.status_code == 400, discovered.text
    assert discovered.json()["error"]["code"] == "INVALID_URL"


# ---------------------------------------------------------------------------
# MINOR-03 / MINOR-04：流式限额与 3xx 分类
# ---------------------------------------------------------------------------
class _ChunkStream(httpx.SyncByteStream):
    """可计数的分块正文：用来证明超限后**没有再继续读**。"""

    def __init__(self, chunk: bytes, chunks: int) -> None:
        self._chunk = chunk
        self._chunks = chunks
        self.yielded = 0

    def __iter__(self):
        for _ in range(self._chunks):
            self.yielded += 1
            yield self._chunk


class _StreamTransport(httpx.BaseTransport):
    def __init__(self, stream: _ChunkStream) -> None:
        self._stream = stream

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=self._stream)


def test_minor03_oversized_body_stops_streaming(client, admin_headers):
    # 2 MiB（32 × 64 KiB），上限 1 MiB → 读到 ~17 块就该中断
    stream = _ChunkStream(b"x" * 65536, chunks=32)
    _install_transport(client, _StreamTransport(stream))
    response = client.post(
        "/api/v1/provider-presets/discover-models",
        json={"base_url": "http://mock-llm:8090/v1"},
        headers=admin_headers,
    )
    assert response.status_code == 502, response.text
    assert response.json()["error"]["code"] == "PROVIDER_DISCOVERY_INCOMPATIBLE"
    assert "超过" in response.json()["error"]["message"]
    assert stream.yielded < 32, f"超限后仍在继续读取：yielded={stream.yielded}"


def test_minor04_redirect_is_classified(client, admin_headers):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "http://elsewhere.example.com/models"})

    _install_transport(client, httpx.MockTransport(handler))
    response = client.post(
        "/api/v1/provider-presets/discover-models",
        json={"base_url": "http://redirect-host:8090/v1"},
        headers=admin_headers,
    )
    assert response.status_code == 502, response.text
    error = response.json()["error"]
    assert error["code"] == "PROVIDER_DISCOVERY_UPSTREAM_ERROR"
    assert "重定向" in error["message"]
    assert "302" in error["message"]
    assert "不是 JSON" not in error["message"]


def test_minor04_redirect_not_followed(client, admin_headers):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(301, headers={"location": "http://metadata.google.internal/"})

    _install_transport(client, httpx.MockTransport(handler))
    client.post(
        "/api/v1/provider-presets/discover-models",
        json={"base_url": "http://redirect-host:8090/v1"},
        headers=admin_headers,
    )
    # 只发出 1 次请求：重定向目标一个字节都不碰
    assert len(seen) == 1


# ---------------------------------------------------------------------------
# MINOR-06：被引用的密钥不得静默解绑
# ---------------------------------------------------------------------------
def test_minor06_secret_referenced_by_provider_cannot_be_deleted(
    client, admin_headers, monkeypatch
):
    monkeypatch.setenv("FA_MASTER_KEY", MASTER_KEY)
    from console.security import secretbox

    secretbox.reset_key_cache()
    secret = client.post(
        "/api/v1/secrets", json={"name": "r5.provider.key", "value": "zk9"},
        headers=admin_headers,
    )
    assert secret.status_code == 201, secret.text
    secret_id = secret.json()["data"]["id"]

    preset = _create_preset(client, admin_headers, "secret-referenced", secret_ref_id=secret_id)

    gate = confirmed(client, admin_headers, action="secret.delete", target_type="secret",
                     target_id=secret_id)
    denied = client.delete(f"/api/v1/secrets/{secret_id}",
                           headers={**admin_headers, **gate})
    assert denied.status_code == 409, denied.text
    error = denied.json()["error"]
    assert error["code"] == "SECRET_IN_USE"
    references = error["details"]["references"]
    assert {"resource_type": "provider", "resource_id": preset["id"],
            "name": "secret-referenced"} in references

    # 解除引用后可删除（不是永久锁死）
    unlinked = client.patch(
        f"/api/v1/provider-presets/{preset['id']}",
        json={"secret_ref_id": None},
        headers=admin_headers,
    )
    assert unlinked.status_code == 200, unlinked.text
    assert unlinked.json()["data"]["secret_configured"] is False
    gate2 = confirmed(client, admin_headers, action="secret.delete", target_type="secret",
                      target_id=secret_id)
    assert client.delete(f"/api/v1/secrets/{secret_id}",
                         headers={**admin_headers, **gate2}).status_code == 204


# ---------------------------------------------------------------------------
# MINOR-07：别名冲突文案定位到两个原始键名
# ---------------------------------------------------------------------------
def test_minor07_alias_conflict_message_names_both_keys(client, admin_headers):
    response = client.post(
        "/api/v1/provider-presets",
        json=_preset_body(
            "alias-conflict-msg",
            options={"context_window": 65536, "context_window_tokens": 32768},
        ),
        headers=admin_headers,
    )
    assert response.status_code == 400, response.text
    error = response.json()["error"]
    assert error["code"] == "INVALID_PROVIDER_OPTION"
    message = error["message"]
    assert "冲突" in message
    assert "'context_window'" in message
    assert "'context_window_tokens'" in message
    assert "65536" in message and "32768" in message


def test_minor07_admin_login_still_works(client):
    """守住夹具本身（避免上面新增的登录用户影响 admin 会话）。"""
    assert login(client, "admin", ADMIN_PASSWORD)
    assert ORIGIN
