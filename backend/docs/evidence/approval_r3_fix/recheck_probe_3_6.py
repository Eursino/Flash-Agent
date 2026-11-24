"""补充观测：R3 探针 3.6（``tool_name`` 别名）在修复后的**真实执行内容**。

审查方探针 3.6 的判据是修复前的「可用性缺陷」口径：

    check("3.6 tool_name 别名：凭据通过但审批调用被静默丢弃（无写）",
          r.status_code != 200 or calls == [])

即：修复前它打印 FAIL（因为 ``calls`` 非空但实际上什么都没执行 —— 探针只看调用名，
看不到「静默丢弃」），修复后同一判据自然反转成 FAIL（现在**真的执行**了）。报告 §2
的放行条件对这条写的是「要么执行、要么明确失败，不得 200 静默丢弃」，所以本脚本把
「到底执行了什么」摆出来：落库参数必须等于审批参数。

跑法：``PYTHONPATH=. python -m pytest -o addopts="" -s docs/evidence/approval_r3_fix/recheck_probe_3_6.py``
"""

from __future__ import annotations

import socket
import threading
import time
from typing import Any

import httpx
import pytest
import uvicorn

from mocks import mock_llm, mock_mcp
from runtime.approvals import issue_approval_credential
from runtime.config_store import RuntimeStateStore
from runtime.service import create_app as create_runtime_app

TOKEN = "r3-token"
TITLE = "审批通过的标题"
CREATE_TICKET = {
    "name": "create_ticket", "description": "创建工单", "read_only": False,
    "risk_level": "business_write",
    "parameters": {"type": "object", "properties": {"title": {"type": "string"}}},
}


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class _Server:
    def __init__(self, app: Any) -> None:
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self._server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="error", lifespan="off")
        )
        self._thread = threading.Thread(target=self._server.run, daemon=True)

    def start(self) -> "_Server":
        self._thread.start()
        for _ in range(300):
            try:
                if httpx.get(f"{self.url}/health", timeout=0.5).status_code == 200:
                    return self
            except Exception:  # noqa: BLE001
                time.sleep(0.05)
        raise RuntimeError("启动超时")

    def stop(self) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=10)


@pytest.fixture(scope="module")
def services():
    llm, mcp = _Server(mock_llm.app).start(), _Server(mock_mcp.app).start()
    try:
        yield {"llm": llm, "mcp": mcp}
    finally:
        mcp.stop()
        llm.stop()


async def test_3_6_tool_name_alias_executes_with_approved_arguments(services, monkeypatch, tmp_path):
    monkeypatch.setenv("FA_MCP_URL", services["mcp"].url)
    monkeypatch.setenv("FA_RUNTIME_INTERNAL_TOKEN", TOKEN)
    monkeypatch.setenv("FA_APPROVAL_SIGNING_KEY", "r3-token-key")
    mock_mcp.app.state.calls = []
    mock_mcp.app.state.tickets = {}
    mock_llm.app.state.scenario_override = "tool"
    mock_llm.app.state.tool_override = "create_ticket"
    store = RuntimeStateStore(tmp_path / "rt")
    store.apply_config(
        version_id="v", version_no=1, sha256="c", change_class="component_restart",
        body={
            "schema_version": "1.0",
            "runner": {"mode": "fast_tool", "max_model_calls": 3, "max_tool_rounds": 2},
            "provider": {"base_url": f"{services['llm'].url}/v1", "model": "mock-small"},
            "tools": {"allowed": ["create_ticket"], "denied": []},
        },
    )
    app = create_runtime_app(store=store, state_dir=str(tmp_path / "rt"), enable_channels=False)
    body = {
        "messages": [{"role": "user", "content": "建个工单"}],
        "tools": [CREATE_TICKET], "write_enabled": True,
    }
    headers = {"X-Runtime-Token": TOKEN}
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://runtime"
        ) as api:
            first = await api.post("/v1/execute", json=body, headers=headers)
            pending = first.json()["pending_tool_calls"]
            credential = issue_approval_credential("appr-r3", pending)
            aliased = [{"tool_call_id": pending[0]["id"], "tool_name": pending[0]["name"],
                        "args": dict(pending[0]["arguments"])}]
            response = await api.post(
                "/v1/execute",
                json={**body, "approved_tool_calls": aliased, "approval_id": "appr-r3",
                      "approval_credential": credential},
                headers=headers,
            )
            calls = [item["name"] for item in mock_mcp.app.state.calls]
            executed = [item["arguments"] for item in mock_mcp.app.state.calls]
            tickets = [item.get("title") for item in mock_mcp.app.state.tickets.values()]
            print(f"\n[PROBE-3.6] approval_args={pending[0]['arguments']!r}")
            print(f"[PROBE-3.6] status={response.status_code} calls={calls} "
                  f"executed_args={executed} titles={tickets}")
            assert response.status_code == 200, response.text
            assert calls == ["create_ticket"], calls
            assert executed == [dict(pending[0]["arguments"])], executed
            assert tickets == [str(pending[0]["arguments"].get("title", ""))], tickets
