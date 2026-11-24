"""DEF-PV001-01：测试中心带密钥端点 401 —— 密钥解析口径与 Bearer 注入。

覆盖三层，避免「生产接了、测试没接」再次分叉：

1. ``runtime.provider_credentials.resolve_provider_api_key``：统一解析顺序
   （config 明文 → 显式注入 → api_key_ref → env → none）与失败回落；
2. ``runtime.secret_client.ConsoleSecretResolver``：设备身份取值、TTL 缓存、
   拒绝/不可达时的结构化错误（错误文本不含明文）；
3. ``RuntimeTestExecutor`` L2/L4 **真实 HTTP**：``api_key_ref`` 解析出的值真的以
   ``Authorization: Bearer`` 发到端点；无密钥端点不发该头（不回归）。

Console 侧配套用例见同文件后半段：设备凭据鉴权、只放行生效配置里引用过的引用名、
审计不含明文、响应 no-store。
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from sqlalchemy import select

from console.db.models import ConfigVersion, Runtime, Secret  # noqa: F401 - 建表依赖
from console.security import secretbox
from runtime import provider_credentials as creds
from runtime.config_store import RuntimeStateStore
from runtime.secret_client import ConsoleSecretResolver, SecretResolveError
from runtime.test_executor import RuntimeTestExecutor

MASTER_KEY = "pv001-master-key-with-32-characters!!"


# ---------------------------------------------------------------------------
# 1) 统一解析口径
# ---------------------------------------------------------------------------


class _Recorder:
    def __init__(self, value: str = "", error: Exception | None = None) -> None:
        self.value = value
        self.error = error
        self.calls: list[str] = []

    async def __call__(self, ref: str) -> str:
        self.calls.append(ref)
        if self.error is not None:
            raise self.error
        return self.value


@pytest.mark.asyncio
async def test_plaintext_config_wins_and_skips_secret_lookup():
    lookup = _Recorder("from-secret")
    value, source = await creds.resolve_provider_api_key(
        {"api_key": "inline", "api_key_ref": "ref-1"}, secret_lookup=lookup
    )
    assert (value, source) == ("inline", creds.SOURCE_CONFIG)
    assert lookup.calls == []


@pytest.mark.asyncio
async def test_api_key_ref_resolved_through_secret_management():
    lookup = _Recorder("sk-from-console")
    value, source = await creds.resolve_provider_api_key(
        {"base_url": "http://x/v1", "model": "m", "api_key_ref": "pv-key"},
        secret_lookup=lookup,
        environ={"FA_PROVIDER_API_KEY": "env-key"},
    )
    # 引用优先于 env：用户在配置里明确声明的引用不能被容器 env 悄悄覆盖
    assert (value, source) == ("sk-from-console", creds.SOURCE_SECRET_REF)
    assert lookup.calls == ["pv-key"]


@pytest.mark.asyncio
async def test_secret_ref_failure_falls_back_to_env():
    lookup = _Recorder(error=SecretResolveError("RESOLVE_REJECTED: HTTP 403"))
    value, source = await creds.resolve_provider_api_key(
        {"api_key_ref": "pv-key"}, secret_lookup=lookup, environ={"FA_PROVIDER_API_KEY": "env-key"}
    )
    assert (value, source) == ("env-key", creds.SOURCE_ENV)


@pytest.mark.asyncio
async def test_no_key_mode_returns_empty_and_none_source():
    lookup = _Recorder("ignored")
    value, source = await creds.resolve_provider_api_key(
        {"base_url": "http://local/v1", "model": "m"}, secret_lookup=lookup, environ={}
    )
    assert (value, source) == ("", creds.SOURCE_NONE)
    assert lookup.calls == []  # 没有引用就不该去找 Console


@pytest.mark.asyncio
async def test_injected_key_used_when_config_has_no_plaintext():
    value, source = await creds.resolve_provider_api_key(
        {"base_url": "http://x/v1", "model": "m"},
        injected_api_key="injected",
        secret_lookup=_Recorder("from-secret"),
    )
    assert (value, source) == ("injected", creds.SOURCE_INJECTED)


def test_describe_api_key_source_has_no_value():
    snapshot = creds.describe_api_key_source(
        {"api_key_ref": "pv-key"}, creds.SOURCE_SECRET_REF, resolved=True
    )
    assert snapshot == {
        "source": creds.SOURCE_SECRET_REF,
        "api_key_ref": "pv-key",
        "resolved": True,
        "configured": True,
    }
    assert "sk-" not in json.dumps(snapshot)


# ---------------------------------------------------------------------------
# 2) Runtime 侧 SecretRef 客户端
# ---------------------------------------------------------------------------


def _resolver_with(handler, **kwargs) -> tuple[ConsoleSecretResolver, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    def factory(*, timeout: float):
        return httpx.AsyncClient(transport=httpx.MockTransport(wrapped), timeout=timeout)

    resolver = ConsoleSecretResolver(
        console_url="http://console:18000/",
        runtime_id="rt-1",
        credential="cred-abc",
        client_factory=factory,
        **kwargs,
    )
    return resolver, seen


@pytest.mark.asyncio
async def test_secret_client_requests_with_device_credential_and_caches():
    resolver, seen = _resolver_with(
        lambda request: httpx.Response(200, json={"data": {"secrets": {"pv-key": "sk-1"},
                                                         "unresolved": []}})
    )
    assert await resolver.resolve("pv-key") == "sk-1"
    # 第二次命中内存缓存：不再打 Console
    assert await resolver.resolve("pv-key") == "sk-1"
    assert len(seen) == 1
    request = seen[0]
    assert request.url.path == "/api/v1/runtimes/self/provider-secrets:resolve"
    assert request.headers["X-Device-Credential"] == "cred-abc"
    assert json.loads(request.content) == {"refs": ["pv-key"]}


@pytest.mark.asyncio
async def test_secret_client_rejection_is_structured_and_valueless():
    resolver, _ = _resolver_with(
        lambda request: httpx.Response(
            403, json={"error": {"code": "DEVICE_CREDENTIAL_REQUIRED", "message": "no"}}
        )
    )
    with pytest.raises(SecretResolveError) as excinfo:
        await resolver.resolve("pv-key")
    assert "HTTP 403" in str(excinfo.value)
    assert "DEVICE_CREDENTIAL_REQUIRED" in str(excinfo.value)
    assert "sk-" not in str(excinfo.value)


@pytest.mark.asyncio
async def test_secret_client_without_credential_never_calls_console():
    calls: list[httpx.Request] = []

    def factory(*, timeout: float):
        return httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: calls.append(request) or httpx.Response(200))
        )

    resolver = ConsoleSecretResolver(console_url="http://console:18000", client_factory=factory)
    with pytest.raises(SecretResolveError):
        await resolver.resolve("pv-key")
    assert calls == []


@pytest.mark.asyncio
async def test_secret_client_unresolved_ref_raises():
    resolver, _ = _resolver_with(
        lambda request: httpx.Response(200, json={"data": {"secrets": {}, "unresolved": ["pv-key"]}})
    )
    with pytest.raises(SecretResolveError) as excinfo:
        await resolver.resolve("pv-key")
    assert "SECRET_REF_UNAVAILABLE" in str(excinfo.value)


# ---------------------------------------------------------------------------
# 3) 测试中心 L2/L4：真实 HTTP，断言 Bearer 真的注入
# ---------------------------------------------------------------------------


class _StubProvider:
    """最小 OpenAI 兼容端点：记录 Authorization，流式返回固定回答。"""

    def __init__(self, *, require_bearer: str | None) -> None:
        self.require_bearer = require_bearer
        self.authorizations: list[str | None] = []
        self.paths: list[str] = []
        stub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args, **kwargs):  # noqa: D401 - 静默
                return

            def do_POST(self):  # noqa: N802 - http.server 契约
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                try:
                    request_body = json.loads(raw or b"{}")
                except ValueError:
                    request_body = {}
                stub.paths.append(self.path)
                auth = self.headers.get("Authorization")
                stub.authorizations.append(auth)
                if stub.require_bearer is not None and auth != f"Bearer {stub.require_bearer}":
                    body = json.dumps(
                        {"error": {"type": "authentication_error", "message": "missing or wrong API key"}}
                    ).encode()
                    self.send_response(401)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if not request_body.get("stream"):
                    # L2 直连形态：非流式 JSON 响应
                    body = json.dumps({
                        "model": "stub",
                        "choices": [{"message": {"role": "assistant", "content": "pong"},
                                     "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 3, "completion_tokens": 1},
                    }).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                frames = [
                    {
                        "choices": [{"delta": {"content": "pong"}, "finish_reason": "stop"}],
                        "model": "stub",
                    }
                ]
                payload = "".join(f"data: {json.dumps(item)}\n\n" for item in frames) + "data: [DONE]\n\n"
                body = payload.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}/v1"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):  # noqa: ANN002, ANN003
        self._server.shutdown()
        self._server.server_close()


def _store_with_provider(tmp_path, provider: dict) -> RuntimeStateStore:
    store = RuntimeStateStore(tmp_path / "state")
    store._config = {
        "applied": {
            "version_id": "v-1",
            "body": {"provider": provider, "runner": {"mode": "fast_tool"}},
            "sha256": "deadbeef",
        }
    }
    return store


@pytest.mark.asyncio
async def test_l2_sends_bearer_resolved_from_api_key_ref(tmp_path):
    with _StubProvider(require_bearer="sk-ref-key") as stub:
        store = _store_with_provider(
            tmp_path, {"base_url": stub.url, "model": "stub-model", "api_key_ref": "pv-key"}
        )
        lookup = _Recorder("sk-ref-key")
        executor = RuntimeTestExecutor(store, secret_lookup=lookup)

        result = await executor.run({"level": "provider", "timeout_seconds": 10})

        assert result["passed"] is True, result
        assert lookup.calls == ["pv-key"]
        assert stub.authorizations == ["Bearer sk-ref-key"]
        assert result["provider_auth"]["source"] == creds.SOURCE_SECRET_REF
        assert "sk-ref-key" not in json.dumps(result, ensure_ascii=False)


@pytest.mark.asyncio
async def test_l4_sends_bearer_resolved_from_api_key_ref(tmp_path):
    with _StubProvider(require_bearer="sk-ref-key") as stub:
        store = _store_with_provider(
            tmp_path, {"base_url": stub.url, "model": "stub-model", "api_key_ref": "pv-key"}
        )
        executor = RuntimeTestExecutor(store, secret_lookup=_Recorder("sk-ref-key"))

        result = await executor.run({"level": "agent_e2e", "prompt": "你好", "timeout_seconds": 10})

        assert result["passed"] is True, result
        assert stub.authorizations and stub.authorizations[0] == "Bearer sk-ref-key"
        assert result["provider_auth"]["api_key_ref"] == "pv-key"
        assert "sk-ref-key" not in json.dumps(result, ensure_ascii=False)


@pytest.mark.asyncio
async def test_l2_no_key_endpoint_has_no_authorization_header(tmp_path):
    """无密钥端点不回归：不配置引用时不解析密钥，也不发空 Bearer。"""
    with _StubProvider(require_bearer=None) as stub:
        store = _store_with_provider(tmp_path, {"base_url": stub.url, "model": "stub-model"})
        lookup = _Recorder("should-not-be-used")
        executor = RuntimeTestExecutor(store, secret_lookup=lookup)

        result = await executor.run({"level": "provider", "timeout_seconds": 10})

        assert result["passed"] is True, result
        assert stub.authorizations == [None]
        assert lookup.calls == []
        assert result["provider_auth"]["source"] == creds.SOURCE_NONE


@pytest.mark.asyncio
async def test_l2_reports_401_as_failure_not_silent_pass(tmp_path):
    """引用解析成功但密钥错 → 端点 401 必须如实失败（不能因为「有密钥」就算通过）。"""
    with _StubProvider(require_bearer="sk-correct") as stub:
        store = _store_with_provider(
            tmp_path, {"base_url": stub.url, "model": "stub-model", "api_key_ref": "pv-key"}
        )
        executor = RuntimeTestExecutor(store, secret_lookup=_Recorder("sk-wrong"))

        result = await executor.run({"level": "provider", "timeout_seconds": 10})

        assert result["passed"] is False
        assert any("401" in str(item) for item in result["errors"]), result
        assert stub.authorizations == ["Bearer sk-wrong"]


# ---------------------------------------------------------------------------
# 4) Console 侧：设备凭据取值端点
# ---------------------------------------------------------------------------


@pytest.fixture()
def master_key(monkeypatch):
    monkeypatch.setenv("FA_MASTER_KEY", MASTER_KEY)
    monkeypatch.delenv("FA_MASTER_KEY_PREVIOUS", raising=False)
    monkeypatch.delenv("FA_MASTER_KEY_VERSION", raising=False)
    secretbox.reset_key_cache()
    yield
    secretbox.reset_key_cache()


def _seed_runtime(app, *, body: dict, ref_value: str = "sk-runtime-secret") -> str:
    """造数：Runtime（online）+ 设备凭据 + 生效配置 body + 引用到的密钥。"""
    from console.services import runtime_service, secret_service

    factory = app.state.session_factory
    with factory() as db:
        db.add(
            Runtime(
                id="rt-pv001", name="rt-pv001", status="online",
                runtime_version="0.1.0", protocol_version="1.0", capabilities_json="[]",
                applied_config_json=json.dumps(body, ensure_ascii=False),
                created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
            )
        )
        db.flush()
        if db.scalar(select(Secret).where(Secret.name == "pv-key")) is None:
            secret_service.create_secret(db, name="pv-key", value=ref_value)
        issued = runtime_service.issue_device_credential(
            db, device_type="runtime", device_id="rt-pv001"
        )
        db.commit()
        return issued.raw_credential


def _keyed_body(ref: str = "pv-key") -> dict:
    return {"provider": {"base_url": "http://real-llm:8085/v1", "model": "m", "api_key_ref": ref}}


def test_console_resolves_referenced_ref_for_runtime_device(client, seeded, master_key):
    credential = _seed_runtime(seeded, body=_keyed_body())
    response = client.post(
        "/api/v1/runtimes/self/provider-secrets:resolve",
        json={"refs": ["pv-key"]},
        headers={"X-Device-Credential": credential},
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["secrets"] == {"pv-key": "sk-runtime-secret"}
    assert data["unresolved"] == []
    assert "no-store" in response.headers["cache-control"]


def test_console_denies_ref_not_in_effective_config(client, seeded, master_key):
    credential = _seed_runtime(seeded, body=_keyed_body("other-ref"))
    response = client.post(
        "/api/v1/runtimes/self/provider-secrets:resolve",
        json={"refs": ["pv-key"]},
        headers={"X-Device-Credential": credential},
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["secrets"] == {}
    assert data["unresolved"] == ["pv-key"]


def test_console_requires_device_credential(client, seeded, master_key):
    _seed_runtime(seeded, body=_keyed_body())
    response = client.post(
        "/api/v1/runtimes/self/provider-secrets:resolve", json={"refs": ["pv-key"]}
    )
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "DEVICE_CREDENTIAL_REQUIRED"


def test_console_user_session_is_not_enough(client, seeded, admin_headers, master_key):
    _seed_runtime(seeded, body=_keyed_body())
    response = client.post(
        "/api/v1/runtimes/self/provider-secrets:resolve",
        json={"refs": ["pv-key"]},
        headers=admin_headers,
    )
    assert response.status_code == 401


def test_console_missing_secret_name_is_unresolved(client, seeded, master_key):
    credential = _seed_runtime(seeded, body=_keyed_body("ghost-ref"))
    # 生效配置引用了一个不存在的密钥名：不可解析，且不泄露「存在与否」差异
    response = client.post(
        "/api/v1/runtimes/self/provider-secrets:resolve",
        json={"refs": ["ghost-ref"]},
        headers={"X-Device-Credential": credential},
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["unresolved"] == ["ghost-ref"]


def test_console_audit_never_contains_plaintext(client, seeded, admin_headers, master_key):
    credential = _seed_runtime(seeded, body=_keyed_body())
    assert client.post(
        "/api/v1/runtimes/self/provider-secrets:resolve",
        json={"refs": ["pv-key"]},
        headers={"X-Device-Credential": credential},
    ).status_code == 200

    audit = client.get("/api/v1/audit-events?action=secret.resolve", headers=admin_headers)
    assert audit.status_code == 200, audit.text
    assert "sk-runtime-secret" not in audit.text
    items = audit.json()["items"]
    assert items and items[0]["actor_type"] == "runtime"
    assert items[0]["outcome"] == "success"


def test_console_referenced_refs_cover_named_and_vision_providers():
    from console.api.routes.runtime_self import _referenced_secret_refs

    refs = _referenced_secret_refs(
        {
            "provider": {
                "base_url": "http://a/v1", "model": "m", "api_key_ref": "main-key",
                "vision": {"enabled": True, "api_key_ref": "vision-key"},
            },
            "providers": [{"name": "v", "base_url": "http://b/v1", "model": "m",
                           "api_key_ref": "named-key"}],
        }
    )
    assert refs == {"main-key", "vision-key", "named-key"}


def test_console_effective_body_falls_back_to_applied_version(app, seeded):
    from console.api.routes.runtime_self import _effective_config_body

    factory = app.state.session_factory
    with factory() as db:
        from console.db.models import ConfigTemplate

        db.add(ConfigTemplate(
            id="tpl-1", name="tpl-1", scope_type="runtime", scope_id="rt-x",
            body_json=json.dumps({"provider": {}}, ensure_ascii=False),
            created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
        ))
        db.flush()
        db.add(ConfigVersion(
            id="ver-1", template_id="tpl-1", version_no=1, status="published",
            schema_version="1.0",
            body_json=json.dumps(_keyed_body(), ensure_ascii=False),
            body_sha256="x", change_summary="", created_at="2026-01-01T00:00:00Z",
            published_at="2026-01-01T00:00:00Z", apply_status="applied",
        ))
        db.flush()
        runtime = Runtime(
            id="rt-fb", name="rt-fb", status="online", runtime_version="", protocol_version="",
            capabilities_json="[]", applied_version_id="ver-1",
            created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
        )
        db.add(runtime)
        db.commit()
        body = _effective_config_body(db, runtime)
    assert body["provider"]["api_key_ref"] == "pv-key"
