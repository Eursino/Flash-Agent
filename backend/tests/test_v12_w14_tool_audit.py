"""v1.2 W1-4：``TOOL_AUDIT`` —— Runtime 审计事件 + Console 落库/查询 + 旧端降级。

对应 ``docs/design/v1.2/02_http_tool.md`` §9（审计与可观测）、D6（落点）、D6b（每次
调用 1 条，含读工具），以及卡片 ``t_92a4d069`` 的四条证伪要求：

| 要求 | 用例 |
|---|---|
| 审计字段齐全（url/method/status/耗时/truncated/敏感头指纹/预算） | ``test_success_event_has_all_fields`` / ``test_*_event_*`` |
| 脱敏（URL query / 敏感头明文绝不落库/落日志字段） | ``test_url_query_redacted`` / ``test_sensitive_header_is_fingerprint_only`` / ``test_console_*_plaintext_*`` |
| 拦截记录（SSRF guard 拒绝原因） | ``test_ssrf_*`` / ``test_redirect_blocked_*`` |
| 查询过滤（runtime / 时间 / 工具） | ``test_query_filter_*`` |

口径：断言**落库内容**与**事件字典**，不采信「接口返回 200」。Console 侧用真实
``handle_inbound``（与 hub 同一条写事务路径）+ 真实 ``GET /audit-events``。
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from datetime import datetime, timezone
from typing import Any

import httpx
import pytest

from console.control.handlers import handle_inbound
from console.db.models import AuditEvent
from console.services.audit_service import NO_PRIOR_VALUE, content_hash
from runtime import http_policy
from runtime.config_store import MAX_TOOL_AUDIT_BUFFER, RuntimeStateStore
from runtime.control_client import RuntimeClientConfig, RuntimeControlClient
from runtime.http_policy import HttpPolicyConfig
from runtime.http_tool import (
    TOOL_NAME,
    WRITE_TOOL_NAME,
    HttpCallBudget,
    make_http_handler,
)
from runtime.types import ToolCall
from shared.protocols.envelope import (
    EnvelopeType,
    ErrorCode,
    build_ack,
    make_envelope,
)
from shared.protocols.tool_audit import (
    AUDIT_ACTION,
    AUDIT_TARGET_TYPE,
    EVENT_FIELDS,
    MAX_EVENTS_PER_BATCH,
    TOOL_AUDIT_CAPABILITY,
    normalize_event,
)
from shared.protocols.urls import redact_url

PUBLIC_IP = "93.184.216.34"
NO_PRIOR_HASH = content_hash(NO_PRIOR_VALUE)


# --------------------------------------------------------------------------- 测试替身
class Recorder:
    """记录真实发出的请求，按脚本返回响应。"""

    def __init__(self, specs: list | None = None) -> None:
        self.specs = list(specs or [lambda request: httpx.Response(200, json={"ok": True})])
        self.requests: list[httpx.Request] = []

    def factory(self, decision):  # noqa: ANN001 - 与 TransportFactory 签名一致
        recorder = self

        class _Transport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                recorder.requests.append(request)
                index = len(recorder.requests) - 1
                return recorder.specs[min(index, len(recorder.specs) - 1)](request)

        return _Transport()


def public_resolver(ip: str = PUBLIC_IP):
    async def resolver(host: str, port: int) -> list[str]:
        return [ip]

    return resolver


def policy_config(section: dict | None = None) -> dict[str, Any]:
    return {"tools": {"http_request": section or {"enabled": True}}}


def body_response(payload: bytes, *, status: int = 200):
    def build(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, headers={"content-type": "text/plain"}, content=payload)

    return build


def redirect_response(location: str, *, status: int = 302):
    def build(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, headers={"location": location}, content=b"")

    return build


AUDIT_CONTEXT = {
    "runtime_id": "rt-w14-unit",
    "session_key": "wecom:user:dm:zhangsan",
    "approval_id": "appr-w14",
}


def read_handler(
    *,
    events: list[dict[str, Any]],
    recorder: Recorder | None = None,
    resolver=None,
    budget: HttpCallBudget | None = None,
    section: dict | None = None,
    audit_context: Any = AUDIT_CONTEXT,
    sink: Any = None,
):
    rec = recorder or Recorder()
    handler = make_http_handler(
        tool_name=TOOL_NAME,
        methods=http_policy.READ_ONLY_METHODS,
        config_provider=lambda: policy_config(section),
        budget=budget if budget is not None else HttpCallBudget(),
        resolver=resolver or public_resolver(),
        transport_factory=rec.factory,
        default_method="GET",
        allow_body=False,
        risk_level="read_only",
        audit_sink=sink if sink is not None else events.append,
        audit_context=(lambda: audit_context) if audit_context is not None else None,
    )
    return handler, rec


def write_handler(*, events: list[dict[str, Any]], recorder: Recorder | None = None):
    rec = recorder or Recorder()
    handler = make_http_handler(
        tool_name=WRITE_TOOL_NAME,
        methods=http_policy.WRITE_METHODS,
        config_provider=lambda: policy_config({"enabled": True, "allow_write": True}),
        budget=HttpCallBudget(),
        resolver=public_resolver(),
        transport_factory=rec.factory,
        default_method=http_policy.DEFAULT_WRITE_METHOD,
        allow_body=True,
        risk_level="privileged",
        audit_sink=events.append,
        audit_context=lambda: AUDIT_CONTEXT,
    )
    return handler, rec


async def dispatch_read(handler, arguments: dict[str, Any], *, call_id: str = "call-read-1"):
    call = ToolCall(id=call_id, name=TOOL_NAME, arguments=arguments)
    return await handler(arguments, call)


# --------------------------------------------------------------------------- Runtime：事件字段
@pytest.mark.asyncio
async def test_success_event_has_all_fields() -> None:
    events: list[dict[str, Any]] = []
    handler, rec = read_handler(
        events=events,
        recorder=Recorder([body_response(b"hello")]),
    )
    result = await dispatch_read(
        handler,
        {
            "url": "https://api.example.com/v1/items?token=topsecret",
            "headers": {"Authorization": "Bearer super-secret", "X-Trace": "abc"},
        },
    )
    assert result.is_error is False
    assert len(events) == 1, events
    event = events[0]
    assert tuple(event) == EVENT_FIELDS
    assert event["tool"] == TOOL_NAME and event["risk_level"] == "read_only"
    assert event["runtime_id"] == "rt-w14-unit"
    assert event["session_key"] == "wecom:user:dm:zhangsan"
    assert event["approval_id"] == "appr-w14"
    assert event["call_id"] == "call-read-1"
    assert event["method"] == "GET"
    assert event["host"] == "api.example.com" and event["port"] == 443
    assert event["status"] == 200 and event["bytes_read"] == 5
    assert event["truncated"] is False
    assert event["duration_ms"] >= 0
    assert event["redirects"] == 0
    assert event["outcome"] == "success" and event["error_code"] is None
    assert event["budget"] == {"sequence": 1, "used": 1, "limit": 8}
    # 脱敏：URL 查询串折成 …；敏感头只有指纹；非敏感头不入审计
    assert event["url"] == "https://api.example.com/v1/items?…"
    assert set(event["sensitive_headers"]) == {"authorization"}
    assert event["sensitive_headers"]["authorization"].startswith("sha256:")
    assert len(event["sensitive_headers"]["authorization"]) == len("sha256:") + 16
    serialized = json.dumps(event, ensure_ascii=False)
    assert "topsecret" not in serialized
    assert "super-secret" not in serialized
    assert "abc" not in json.dumps(event["sensitive_headers"])


@pytest.mark.asyncio
async def test_truncated_and_duration_recorded() -> None:
    events: list[dict[str, Any]] = []
    handler, _ = read_handler(
        events=events,
        recorder=Recorder([body_response(b"x" * 4096)]),
        section={"enabled": True, "max_response_bytes": 1024},
    )
    await dispatch_read(handler, {"url": "https://api.example.com/big"})
    event = events[0]
    assert event["truncated"] is True
    assert event["bytes_read"] == 1024
    assert event["status"] == 200


@pytest.mark.asyncio
async def test_write_tool_event_is_privileged_and_has_no_body() -> None:
    events: list[dict[str, Any]] = []
    handler, _ = write_handler(events=events, recorder=Recorder())
    call = ToolCall(id="call-write-1", name=WRITE_TOOL_NAME, arguments={})
    result = await handler(
        {
            "url": "https://api.example.com/v1/items",
            "method": "POST",
            "headers": {"Authorization": "Bearer write-secret"},
            "body": '{"name":"w14-secret-body"}',
        },
        call,
    )
    assert result.is_error is False
    event = events[0]
    assert event["tool"] == WRITE_TOOL_NAME
    assert event["risk_level"] == "privileged"
    assert event["method"] == "POST"
    serialized = json.dumps(event, ensure_ascii=False)
    assert "write-secret" not in serialized
    assert "w14-secret-body" not in serialized


# --------------------------------------------------------------------------- Runtime：拦截记录
@pytest.mark.asyncio
async def test_ssrf_private_target_is_audited_as_blocked() -> None:
    events: list[dict[str, Any]] = []
    handler, rec = read_handler(events=events, resolver=public_resolver("127.0.0.1"))
    result = await dispatch_read(handler, {"url": "http://internal.example.com/health"})
    assert result.is_error is True
    assert rec.requests == [], "被 guard 拒绝的请求不得真正出网"
    event = events[0]
    assert event["outcome"] == "failure"
    assert event["error_code"] == http_policy.HTTP_BLOCKED_PRIVATE
    assert event["blocked_reason"], "guard 拒绝必须留下原因"
    assert event["status"] is None and event["bytes_read"] == 0
    assert event["method"] == "GET"


@pytest.mark.asyncio
async def test_ssrf_metadata_target_is_audited() -> None:
    events: list[dict[str, Any]] = []
    handler, _ = read_handler(events=events, resolver=public_resolver("169.254.169.254"))
    await dispatch_read(handler, {"url": "http://metadata.example.com/latest/meta-data/"})
    event = events[0]
    assert event["error_code"] == http_policy.HTTP_BLOCKED_METADATA
    assert "元数据" in event["blocked_reason"]


@pytest.mark.asyncio
async def test_redirect_blocked_is_audited_with_reason() -> None:
    events: list[dict[str, Any]] = []
    handler, rec = read_handler(
        events=events,
        recorder=Recorder([redirect_response("http://169.254.169.254/latest/meta-data/")]),
        resolver=public_resolver(PUBLIC_IP),
    )
    await dispatch_read(handler, {"url": "https://api.example.com/go"})
    event = events[0]
    assert event["outcome"] == "failure"
    assert event["error_code"] == http_policy.HTTP_REDIRECT_BLOCKED
    assert event["blocked_reason"].startswith("重定向目标被拒绝")
    assert len(rec.requests) == 1, "只允许第一跳真正发出"
    assert event["redirects"] == 1


@pytest.mark.asyncio
async def test_budget_exceeded_is_audited() -> None:
    events: list[dict[str, Any]] = []
    budget = HttpCallBudget(max_requests=1)
    handler, rec = read_handler(
        events=events,
        recorder=Recorder([body_response(b"ok")]),
        budget=budget,
    )
    await dispatch_read(handler, {"url": "https://api.example.com/1"}, call_id="call-1")
    await dispatch_read(handler, {"url": "https://api.example.com/2"}, call_id="call-2")
    assert len(rec.requests) == 1, "超预算的调用不得出网"
    assert len(events) == 2
    blocked = events[1]
    assert blocked["outcome"] == "failure"
    assert blocked["error_code"] == http_policy.HTTP_BUDGET_EXCEEDED
    assert blocked["budget"] == {"sequence": None, "used": 1, "limit": 1}


# --------------------------------------------------------------------------- Runtime：旁路
@pytest.mark.asyncio
async def test_audit_sink_failure_does_not_break_tool_result() -> None:
    def broken_sink(event: dict[str, Any]) -> None:
        raise RuntimeError("audit sink down")

    handler, _ = read_handler(
        events=[],
        recorder=Recorder([body_response(b"ok")]),
        sink=broken_sink,
    )
    result = await dispatch_read(handler, {"url": "https://api.example.com/x"})
    assert result.is_error is False
    assert '"ok": true' in result.content


@pytest.mark.asyncio
async def test_audit_context_failure_does_not_break_tool_result() -> None:
    def broken_context() -> dict[str, Any]:
        raise RuntimeError("context down")

    handler, _ = read_handler(
        events=[],
        recorder=Recorder([body_response(b"ok")]),
        audit_context=broken_context,
        sink=lambda event: None,
    )
    result = await dispatch_read(handler, {"url": "https://api.example.com/x"})
    assert result.is_error is False


@pytest.mark.asyncio
async def test_handler_without_sink_does_not_emit() -> None:
    rec = Recorder([body_response(b"ok")])
    handler = make_http_handler(
        tool_name=TOOL_NAME,
        methods=http_policy.READ_ONLY_METHODS,
        config_provider=lambda: policy_config(),
        budget=HttpCallBudget(),
        resolver=public_resolver(),
        transport_factory=rec.factory,
        default_method="GET",
        allow_body=False,
    )
    result = await dispatch_read(handler, {"url": "https://api.example.com/x"})
    assert result.is_error is False
    assert len(rec.requests) == 1


# --------------------------------------------------------------------------- Runtime：本地 JSONL
def test_local_jsonl_written_with_0600(tmp_path) -> None:
    from runtime.tool_audit import ToolAuditWriter

    store = RuntimeStateStore(tmp_path / "rt")
    writer = ToolAuditWriter(store=store)
    event = _console_event(ts="2026-11-27T03:40:00.000000Z")
    assert writer.record(event) is True
    path = tmp_path / "rt" / "audit" / "tool_calls-20261127.jsonl"
    assert path.exists()
    assert (os.stat(path).st_mode & 0o777) == 0o600
    line = json.loads(path.read_text(encoding="utf-8").strip())
    assert line["call_id"] == event["call_id"]
    assert "topsecret" not in path.read_text(encoding="utf-8")
    assert store.tool_audit_depth() == 1


def test_local_jsonl_rotates_at_size_limit(tmp_path, monkeypatch) -> None:
    from runtime import tool_audit

    writer = tool_audit.ToolAuditWriter(root=tmp_path)
    monkeypatch.setattr(tool_audit, "MAX_AUDIT_FILE_BYTES", 10)
    writer.record(_console_event(ts="2026-11-27T03:40:00.000000Z"))
    writer.record(_console_event(ts="2026-11-27T03:41:00.000000Z"))
    directory = tmp_path / "audit"
    names = sorted(item.name for item in directory.iterdir())
    assert "tool_calls-20261127.jsonl" in names
    assert "tool_calls-20261127.jsonl.1" in names


def test_writer_rejects_unknown_tool(tmp_path) -> None:
    from runtime.tool_audit import ToolAuditWriter

    writer = ToolAuditWriter(root=tmp_path)
    assert writer.record({"tool": "shell", "call_id": "x", "outcome": "success"}) is False
    assert not (tmp_path / "audit").exists()


def test_store_buffer_peek_ack_and_bounded(tmp_path) -> None:
    store = RuntimeStateStore(tmp_path / "rt")
    for index in range(3):
        store.record_tool_audit({"call_id": f"c{index}", "tool": "http_request",
                                 "outcome": "success"})
    peeked = store.peek_tool_audits(limit=2)
    assert [item["call_id"] for item in peeked] == ["c0", "c1"]
    assert store.tool_audit_depth() == 3, "peek 不出队"
    assert store.ack_tool_audits(peeked) == 2
    assert store.tool_audit_depth() == 1


def test_store_buffer_is_bounded(tmp_path) -> None:
    store = RuntimeStateStore(tmp_path / "rt")
    for index in range(MAX_TOOL_AUDIT_BUFFER + 5):
        store.record_tool_audit({"call_id": f"c{index}", "tool": "http_request",
                                 "outcome": "success"})
    assert store.tool_audit_depth() == MAX_TOOL_AUDIT_BUFFER
    assert store.tool_audit_dropped == 5


# --------------------------------------------------------------------------- 共享契约
def test_normalize_event_drops_unknown_fields_and_hashes_plaintext_header() -> None:
    event = normalize_event(
        {
            "tool": "http_request",
            "call_id": "c-1",
            "outcome": "success",
            "url": "https://h.example/p?token=abc",
            "sensitive_headers": {"Authorization": "Bearer topsecret"},
            "headers": {"authorization": "Bearer topsecret"},
            "body": "raw body",
        }
    )
    assert event is not None
    assert tuple(event) == EVENT_FIELDS
    assert event["url"] == "https://h.example/p?…"
    assert event["sensitive_headers"]["authorization"].startswith("sha256:")
    serialized = json.dumps(event, ensure_ascii=False)
    assert "topsecret" not in serialized
    assert "raw body" not in serialized


def test_normalize_event_rejects_unsupported_tool_and_missing_call_id() -> None:
    assert normalize_event({"tool": "shell", "call_id": "c", "outcome": "success"}) is None
    assert normalize_event({"tool": "http_request", "outcome": "success"}) is None
    assert normalize_event({"tool": "http_request", "call_id": "c", "outcome": "weird"}) is None


# --------------------------------------------------------------------------- Runtime：上报循环
def _client_with_batches(tmp_path, count: int) -> tuple[RuntimeControlClient, RuntimeStateStore]:
    store = RuntimeStateStore(tmp_path / "rt")
    for index in range(count):
        store.record_tool_audit(
            {
                "tool": "http_request",
                "call_id": f"loop-{index}",
                "outcome": "success",
                "url": "https://a.example/x",
            }
        )
    client = RuntimeControlClient(
        RuntimeClientConfig(state_dir=str(tmp_path / "rt"), tool_audit_interval_seconds=0.5),
        store=store,
    )
    return client, store


@pytest.mark.asyncio
async def test_tool_audit_loop_batches_by_32_and_acks(tmp_path, monkeypatch) -> None:
    client, store = _client_with_batches(tmp_path, 40)
    sent: list[dict[str, Any]] = []

    async def fake_request(ws, type_, payload, *, correlation_id=None, timeout=10.0):
        sent.append(payload)
        return build_ack(acked_message_id="m", ok=True, result={"created": len(payload["events"])})

    monkeypatch.setattr(client, "_request", fake_request)
    task = asyncio.create_task(client._tool_audit_loop(object()))
    await asyncio.sleep(0.7)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(sent) == 1, sent
    assert len(sent[0]["events"]) == MAX_EVENTS_PER_BATCH
    assert all(not key.startswith("_") for event in sent[0]["events"] for key in event)
    assert store.tool_audit_depth() == 40 - MAX_EVENTS_PER_BATCH


@pytest.mark.asyncio
async def test_tool_audit_loop_stops_on_unsupported_type(tmp_path, monkeypatch) -> None:
    client, store = _client_with_batches(tmp_path, 2)

    async def fake_request(ws, type_, payload, *, correlation_id=None, timeout=10.0):
        return build_ack(acked_message_id="m", ok=False,
                         error_code=ErrorCode.UNSUPPORTED_TYPE, message="unsupported")

    monkeypatch.setattr(client, "_request", fake_request)
    task = asyncio.create_task(client._tool_audit_loop(object()))
    await asyncio.wait_for(task, timeout=2.0)
    assert task.done(), "旧 Console NACK UNSUPPORTED_TYPE 后必须停止重试"
    assert store.tool_audit_depth() == 0, "事件出队（本地 JSONL 才是留档）"


@pytest.mark.asyncio
async def test_tool_audit_loop_keeps_events_on_transient_failure(tmp_path, monkeypatch) -> None:
    client, store = _client_with_batches(tmp_path, 2)

    async def failing_request(ws, type_, payload, *, correlation_id=None, timeout=10.0):
        raise RuntimeError("connection lost")

    monkeypatch.setattr(client, "_request", failing_request)
    task = asyncio.create_task(client._tool_audit_loop(object()))
    await asyncio.sleep(0.7)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert store.tool_audit_depth() == 2, "发送失败不得出队（下轮重发）"


@pytest.mark.asyncio
async def test_tool_audit_loop_skipped_without_capability(tmp_path) -> None:
    store = RuntimeStateStore(tmp_path / "rt")
    store.record_tool_audit({"tool": "http_request", "call_id": "c", "outcome": "success"})
    config = RuntimeClientConfig(state_dir=str(tmp_path / "rt"))
    config.capabilities = [item for item in config.capabilities if item != TOOL_AUDIT_CAPABILITY]
    client = RuntimeControlClient(config, store=store)
    await asyncio.wait_for(client._tool_audit_loop(object()), timeout=1.0)
    assert store.tool_audit_depth() == 1


def test_runtime_declares_tool_audit_capability(tmp_path) -> None:
    assert TOOL_AUDIT_CAPABILITY in RuntimeClientConfig().capabilities
    store = RuntimeStateStore(tmp_path / "rt")
    store.apply_config(
        version_id="v-w14",
        version_no=1,
        sha256="w14",
        change_class="hot_reload",
        body={
            "schema_version": "1.0",
            "runner": {"mode": "fast_tool", "max_model_calls": 2, "max_tool_rounds": 1},
            "provider": {"base_url": "http://mock-llm:8090/v1", "model": "mock-small"},
        },
    )
    from runtime.service import create_app as create_runtime_app

    app = create_runtime_app(store=store, state_dir=str(tmp_path / "rt"), enable_channels=False)

    async def call() -> dict:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://runtime") as api:
            response = await api.get("/ready")
        assert response.status_code == 200, response.text
        return response.json()

    payload = asyncio.run(call())
    assert TOOL_AUDIT_CAPABILITY in payload["capabilities"]


# --------------------------------------------------------------------------- Console：落库
def now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def make_runtime(app, *, capabilities: list[str] | None = None) -> str:
    import json as _json

    from console.db.models import Runtime

    runtime_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        db.add(
            Runtime(
                id=runtime_id,
                node_id=None,
                name=f"rt-w14-{runtime_id[:8]}",
                status="online",
                runtime_version="0.1.0",
                protocol_version="1.0",
                capabilities_json=_json.dumps(capabilities or [], ensure_ascii=False),
                created_at=now(),
                updated_at=now(),
            )
        )
        db.commit()
    return runtime_id


def _console_event(**overrides: Any) -> dict[str, Any]:
    event: dict[str, Any] = {
        "ts": "2026-11-27T03:40:00.123456Z",
        "runtime_id": "claimed-other-runtime",
        "session_key": "wecom:user:dm:zhangsan",
        "call_id": f"call-{uuid.uuid4().hex}",
        "tool": "http_request",
        "risk_level": "read_only",
        "approval_id": "appr-1",
        "method": "GET",
        "url": "https://api.example.com/v1/items?token=topsecret",
        "host": "api.example.com",
        "port": 443,
        "status": 200,
        "bytes_read": 812,
        "duration_ms": 143,
        "redirects": 0,
        "truncated": False,
        "sensitive_headers": {"authorization": "sha256:" + "a" * 16},
        "budget": {"sequence": 1, "used": 1, "limit": 8},
        "outcome": "success",
        "error_code": None,
        "blocked_reason": "",
    }
    event.update(overrides)
    return event


def dispatch(app, *, device_id: str, events: list[Any], device_type: str = "runtime"):
    envelope = make_envelope(
        EnvelopeType.TOOL_AUDIT,
        payload={"events": events},
        runtime_id=device_id if device_type == "runtime" else None,
    )
    with app.state.session_factory() as db:
        response = handle_inbound(
            db,
            device_type=device_type,
            device_id=device_id,
            envelope=envelope,
            settings=app.state.settings,
        )
        db.commit()
    return response


def audit_rows(app, *, action: str = AUDIT_ACTION) -> list[AuditEvent]:
    with app.state.session_factory() as db:
        rows = (
            db.query(AuditEvent)
            .filter(AuditEvent.action == action)
            .order_by(AuditEvent.created_at, AuditEvent.id)
            .all()
        )
        for row in rows:
            db.expunge(row)
    return rows


def test_console_ingest_writes_redacted_audit_rows(app) -> None:
    runtime_id = make_runtime(app)
    valid = _console_event()
    response = dispatch(app, device_id=runtime_id, events=[valid])
    assert response.type is EnvelopeType.ACK, response.wire()
    assert response.payload["result"] == {"created": 1, "duplicate": 0, "invalid": 0}

    rows = audit_rows(app)
    assert len(rows) == 1
    row = rows[0]
    assert row.actor_type == "runtime" and row.runtime_id == runtime_id
    assert row.actor_id is None, "actor_id 是用户外键，设备审计不得占用"
    assert row.target_type == AUDIT_TARGET_TYPE and row.target_id == "http_request"
    assert row.outcome == "success"
    assert row.request_id == valid["call_id"]
    assert row.before_sha256 == NO_PRIOR_HASH
    assert row.after_sha256 and row.after_sha256 != NO_PRIOR_HASH
    detail = json.loads(row.detail_json)
    assert detail["runtime_id"] == runtime_id, "runtime_id 必须用连接身份覆盖"
    assert detail["url"] == "https://api.example.com/v1/items?…"
    assert detail["sensitive_headers"]["authorization"].startswith("sha256:")
    serialized = row.detail_json
    assert "topsecret" not in serialized
    assert "claimed-other-runtime" not in serialized


def test_console_skips_invalid_events_but_keeps_valid(app) -> None:
    runtime_id = make_runtime(app)
    valid = _console_event()
    response = dispatch(
        app,
        device_id=runtime_id,
        events=[{"tool": "shell", "call_id": "x", "outcome": "success"}, valid],
    )
    assert response.type is EnvelopeType.ACK
    assert response.payload["result"]["created"] == 1
    assert response.payload["result"]["invalid"] == 1
    assert len(audit_rows(app)) == 1


def test_console_dedupes_runtime_retry_by_call_id(app) -> None:
    runtime_id = make_runtime(app)
    event = _console_event()
    first = dispatch(app, device_id=runtime_id, events=[event])
    second = dispatch(app, device_id=runtime_id, events=[event])
    assert first.payload["result"]["created"] == 1
    assert second.payload["result"] == {"created": 0, "duplicate": 1, "invalid": 0}
    assert len(audit_rows(app)) == 1


def test_console_rejects_non_runtime_sender(app) -> None:
    runtime_id = make_runtime(app)
    response = dispatch(app, device_id=runtime_id, events=[_console_event()],
                        device_type="node")
    assert response.type is EnvelopeType.NACK
    assert response.payload["error_code"] == "NOT_APPLICABLE"
    assert audit_rows(app) == []


def test_console_rejects_oversized_batch(app) -> None:
    runtime_id = make_runtime(app)
    events = [_console_event() for _ in range(MAX_EVENTS_PER_BATCH + 1)]
    response = dispatch(app, device_id=runtime_id, events=events)
    assert response.type is EnvelopeType.NACK
    assert response.payload["error_code"] == "INVALID_PAYLOAD"
    assert audit_rows(app) == []


def test_console_rejects_non_list_events(app) -> None:
    runtime_id = make_runtime(app)
    envelope = make_envelope(
        EnvelopeType.TOOL_AUDIT, payload={"events": {"x": 1}}, runtime_id=runtime_id
    )
    with app.state.session_factory() as db:
        response = handle_inbound(
            db, device_type="runtime", device_id=runtime_id, envelope=envelope,
            settings=app.state.settings,
        )
        db.commit()
    assert response.type is EnvelopeType.NACK
    assert response.payload["error_code"] == "INVALID_PAYLOAD"


def test_console_hashes_plaintext_header_and_never_stores_it(app) -> None:
    runtime_id = make_runtime(app)
    event = _console_event(
        sensitive_headers={"authorization": "Bearer topsecret"},
        url="https://api.example.com/p?api_key=topsecret",
    )
    dispatch(app, device_id=runtime_id, events=[event])
    row = audit_rows(app)[0]
    detail = json.loads(row.detail_json)
    assert detail["sensitive_headers"]["authorization"].startswith("sha256:")
    assert detail["url"] == "https://api.example.com/p?…"
    assert "topsecret" not in row.detail_json


def test_console_records_failure_outcome(app) -> None:
    runtime_id = make_runtime(app)
    event = _console_event(
        outcome="failure",
        error_code="HTTP_BLOCKED_PRIVATE",
        blocked_reason="主机 internal.example.com 解析到私网地址 127.0.0.1，已拒绝",
        status=None,
        bytes_read=0,
    )
    dispatch(app, device_id=runtime_id, events=[event])
    row = audit_rows(app)[0]
    assert row.outcome == "failure"
    detail = json.loads(row.detail_json)
    assert detail["error_code"] == "HTTP_BLOCKED_PRIVATE"
    assert detail["blocked_reason"]


def test_console_rows_satisfy_before_after_invariant(app) -> None:
    """全库不变式（SEC-005）：工具审计行 before/after 都不能为空。"""
    runtime_id = make_runtime(app)
    dispatch(app, device_id=runtime_id, events=[_console_event(), _console_event()])
    for row in audit_rows(app):
        assert row.before_sha256 and row.after_sha256


# --------------------------------------------------------------------------- Console：查询过滤
def test_query_filter_by_runtime_and_tool(client, admin_headers, app) -> None:
    runtime_a = make_runtime(app)
    runtime_b = make_runtime(app)
    dispatch(app, device_id=runtime_a, events=[
        _console_event(tool="http_request"),
        _console_event(tool="http_request_write", risk_level="privileged", method="POST"),
    ])
    dispatch(app, device_id=runtime_b, events=[_console_event(tool="http_request")])

    by_runtime = client.get(
        f"/api/v1/audit-events?runtime_id={runtime_a}&action={AUDIT_ACTION}",
        headers=admin_headers,
    )
    assert by_runtime.status_code == 200, by_runtime.text
    items = by_runtime.json()["items"]
    assert len(items) == 2
    assert {item["runtime_id"] for item in items} == {runtime_a}

    by_tool = client.get(
        f"/api/v1/audit-events?target_id=http_request_write&action={AUDIT_ACTION}",
        headers=admin_headers,
    )
    assert by_tool.status_code == 200, by_tool.text
    write_items = by_tool.json()["items"]
    assert len(write_items) == 1
    assert write_items[0]["target_id"] == "http_request_write"
    assert write_items[0]["target_type"] == AUDIT_TARGET_TYPE


def test_query_filter_by_time_window(client, admin_headers, app) -> None:
    runtime_id = make_runtime(app)
    first = _console_event()
    second = _console_event()
    window_start = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    dispatch(app, device_id=runtime_id, events=[first, second])
    window_end = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # 审计表 append-only（PG 触发器禁止 UPDATE），所以不能回填 created_at；
    # 用「本次落库时刻」的秒级边界验证两件事：秒级时间能覆盖整秒（含微秒的行），
    # 以及窗口外的历史/未来时间被排除。
    inside = client.get(
        "/api/v1/audit-events"
        f"?action={AUDIT_ACTION}&start={window_start}&end={window_end}",
        headers=admin_headers,
    )
    assert inside.status_code == 200, inside.text
    assert len(inside.json()["items"]) == 2, inside.json()

    past = client.get(
        "/api/v1/audit-events?action=" + AUDIT_ACTION + "&end=2020-01-01T00:00:00Z",
        headers=admin_headers,
    )
    assert past.status_code == 200, past.text
    assert past.json()["items"] == []

    future = client.get(
        "/api/v1/audit-events?action=" + AUDIT_ACTION + "&start=2099-01-01T00:00:00Z",
        headers=admin_headers,
    )
    assert future.status_code == 200, future.text
    assert future.json()["items"] == []


def test_query_rejects_bad_time(client, admin_headers) -> None:
    response = client.get("/api/v1/audit-events?start=not-a-time", headers=admin_headers)
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "INVALID_TIME"


def test_query_params_documented_in_openapi(app) -> None:
    schema = app.openapi()
    params = schema["paths"]["/api/v1/audit-events"]["get"]["parameters"]
    names = {param["name"] for param in params}
    assert {"actor_id", "runtime_id", "target_id", "target_type", "start", "end"} <= names


# --------------------------------------------------------------------------- 端到端：事件形状
@pytest.mark.asyncio
async def test_runtime_event_passes_console_normalization() -> None:
    """Runtime 构造的事件应当**原样**通过 Console 的字段白名单（两侧契约同源）。"""
    events: list[dict[str, Any]] = []
    handler, _ = read_handler(events=events, recorder=Recorder([body_response(b"ok")]))
    await dispatch_read(handler, {"url": "https://api.example.com/v1/x?q=1"})
    normalized = normalize_event(events[0])
    assert normalized is not None
    assert normalized["call_id"] == events[0]["call_id"]
    assert normalized["tool"] == TOOL_NAME
    assert normalized["url"] == redact_url(events[0]["url"])
