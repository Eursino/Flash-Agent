"""Probe: 走真实 /v1/execute（in-process uvicorn）验证写超时行为与账本状态。"""
import asyncio, json, os, sys, time
from pathlib import Path

sys.path.insert(0, ".")
import httpx, uvicorn

from mocks import mock_llm, mock_mcp
from runtime.config_store import RuntimeStateStore
from runtime.service import create_app


def free_port():
    import socket
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


class S:
    def __init__(self, app):
        self.app, self.port = app, free_port()

    async def start(self):
        cfg = uvicorn.Config(self.app, host="127.0.0.1", port=self.port, log_level="warning",
                             lifespan="off", access_log=False)
        self.server = uvicorn.Server(cfg)
        self.task = asyncio.create_task(self.server.serve())
        for _ in range(400):
            if self.server.started:
                return
            await asyncio.sleep(0.02)

    async def stop(self):
        self.server.should_exit = True
        self.server.force_exit = True
        try:
            await asyncio.wait_for(self.task, 5)
        except Exception:
            self.task.cancel()


async def main():
    root = Path("/opt/data/profiles/backend_dev/cache/scratch/probe_fr012_state")
    llm, mcp = S(mock_llm.app), S(mock_mcp.app)
    await llm.start(); await mcp.start()
    os.environ["FA_RUNTIME_INTERNAL_TOKEN"] = "tok"
    os.environ["FA_MOCK_MCP_URL"] = f"http://127.0.0.1:{mcp.port}/mcp"
    os.environ["FA_ALLOW_WRITE_TOOLS"] = "1"
    os.environ["FA_LAST_GOOD_PROBE"] = "0"
    store = RuntimeStateStore(root)
    store.apply_config(version_id="v", version_no=1, sha256="0" * 64, change_class="hot_reload",
                       body={"provider": {"base_url": f"http://127.0.0.1:{llm.port}/v1", "model": "mock-small"},
                             "runner": {"engine": "flash", "max_model_calls": 2, "max_tool_rounds": 1}})
    rt = S(create_app(store=store, client=None, state_dir=str(root), enable_channels=False))
    await rt.start()
    body = {
        "messages": [{"role": "user", "content": "创建工单"}],
        "mode": "fast_tool",
        "tools": [{"name": "create_ticket", "description": "w", "read_only": False,
                   "parameters": {"type": "object", "properties": {"title": {"type": "string"}}}}],
        "max_model_calls": 2, "max_tool_rounds": 1, "timeout_seconds": 2,
        "approved_tool_calls": [{"id": "call-fixed", "name": "create_ticket",
                                 "arguments": {"title": "x", "_delay_seconds": 2.5}}],
        "write_enabled": True, "write_authorized": True,
    }
    started = time.monotonic()
    async with httpx.AsyncClient(timeout=60) as client:
        resp = await client.post(f"http://127.0.0.1:{rt.port}/v1/execute", json=body,
                                 headers={"X-Runtime-Token": "tok"})
    elapsed = round(time.monotonic() - started, 2)
    data = resp.json()
    print("elapsed", elapsed, "state", data["state"], "stop", data["stop_reason"])
    print("tool_results", data["tool_results"])
    ledger_path = root / "effects.json"
    print("ledger", ledger_path.read_text() if ledger_path.exists() else "NO FILE")
    print("mcp started", mock_mcp.app.state.started_calls)
    print("mcp tickets", mock_mcp.app.state.tickets)
    await rt.stop(); await llm.stop(); await mcp.stop()


asyncio.run(main())
