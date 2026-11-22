"""Reviewer-independent probe for BUG-R3-001 MINOR-01/02 (retry context dedupe).

Written from scratch for review. Real chain: create_app(runtime) -> real HTTP
/v1/execute -> real OpenAICompatibleProvider -> real HTTP mock-llm (product mock,
untouched by the reviewed commits) -> real RuntimeStateStore session files.
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path("/opt/data/projects/flash-agent/backend/flash-agent-backend")
sys.path.insert(0, str(ROOT))
os.environ["FA_LAST_GOOD_PROBE"] = "0"
os.environ["FA_RUNTIME_INTERNAL_TOKEN"] = "review-token"
os.environ.pop("FA_MCP_URL", None)
os.environ.pop("FA_PROVIDER_BASE_URL", None)

import httpx  # noqa: E402
import uvicorn  # noqa: E402

from mocks import mock_llm  # noqa: E402
from runtime.config_store import RuntimeStateStore  # noqa: E402
from runtime.service import create_app as create_runtime_app  # noqa: E402
from runtime.service import drop_trailing_duplicate_user_instruction  # noqa: E402

FAILS: list[str] = []


def check(name: str, cond: bool, detail: Any = "") -> None:
    print(("[PASS] " if cond else "[FAIL] ") + name + (f" — {detail}" if detail != "" else ""))
    if not cond:
        FAILS.append(name)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class Server:
    def __init__(self, app: Any) -> None:
        self.app, self.port = app, free_port()
        self._server = None
        self._task = None

    async def start(self) -> None:
        cfg = uvicorn.Config(self.app, host="127.0.0.1", port=self.port,
                             log_level="error", lifespan="off", access_log=False)
        self._server = uvicorn.Server(cfg)
        self._task = asyncio.create_task(self._server.serve())
        for _ in range(500):
            if self._server.started:
                return
            await asyncio.sleep(0.02)
        raise TimeoutError("uvicorn start timeout")

    async def stop(self) -> None:
        if self._server:
            self._server.should_exit = True
            self._server.force_exit = True
        if self._task:
            try:
                await asyncio.wait_for(self._task, timeout=10)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()


def upstream_calls() -> list[dict[str, Any]]:
    return list(mock_llm.app.state.requests)


def msgs(call: dict[str, Any]) -> list[dict[str, Any]]:
    return (call.get("body") or {}).get("messages") or []


async def main() -> int:
    mock_llm.app.state.requests = []
    mock_llm.app.state.scenario_override = None
    llm = Server(mock_llm.app)
    await llm.start()
    tmp = Path(tempfile.mkdtemp(prefix="rev-retry-"))
    store = RuntimeStateStore(tmp / "runtime")
    try:
        store.apply_config(version_id="v-rev", version_no=1, sha256="0" * 64,
                           change_class="minor", body={
                               "provider": {"base_url": f"http://127.0.0.1:{llm.port}/v1",
                                            "model": "mock-small", "context_window": 32768},
                               "runner": {"engine": "flash", "max_model_calls": 2,
                                          "max_tool_rounds": 0},
                           })
        rt = Server(create_runtime_app(store=store, client=None,
                                       state_dir=str(tmp / "runtime"), enable_channels=False))
        await rt.start()
        url = f"http://127.0.0.1:{rt.port}/v1/execute"
        hdr = {"X-Runtime-Token": "review-token"}

        async with httpx.AsyncClient(timeout=60) as http:
            async def exec_(text: str, key: str) -> dict[str, Any]:
                r = await http.post(url, headers=hdr, json={
                    "messages": [{"role": "user", "content": text}], "session_key": key})
                assert r.status_code == 200, (r.status_code, r.text[:400])
                return r.json()

            T = "把这条指令存成任务：单元测试 A"

            # ---- C1: provider failure must not persist the user turn ----
            mock_llm.app.state.scenario_override = "error_500"
            failed = await exec_(T, "sess-fail")
            check("C1 failure reported succeeded=false", failed.get("succeeded") is False, failed)
            sess = store.get_session("sess-fail") or {}
            roles = [m["role"] for m in sess.get("messages") or []]
            check("C1 failed attempt persists no user/assistant turn (MINOR-01)",
                  roles == [], roles)
            check("C1 failure still reached the model exactly once (no silent retry)",
                  len(upstream_calls()) == 1, len(upstream_calls()))

            # ---- C2: retry after failure -> single user instruction ----
            mock_llm.app.state.scenario_override = None
            ok = await exec_(T, "sess-fail")
            check("C2 retry succeeded", ok.get("succeeded") is True and bool(ok.get("final_content")),
                  (ok.get("succeeded"), ok.get("final_content")))
            retry_msgs = msgs(upstream_calls()[-1])
            retry_roles = [m.get("role") for m in retry_msgs]
            check("C2 retry request roles == ['user'] (no duplicated instruction)",
                  retry_roles == ["user"], retry_roles)
            check("C2 instruction text appears once",
                  [m.get("content") for m in retry_msgs].count(T) == 1,
                  [m.get("content") for m in retry_msgs])
            after = [m["role"] for m in (store.get_session("sess-fail") or {}).get("messages") or []]
            check("C2 successful turn persisted as user->assistant", after == ["user", "assistant"], after)

            # ---- C3: normal multi-turn has no regression ----
            T2 = "再补一句：第二个不同指令"
            r3 = await exec_(T2, "sess-fail")
            check("C3 second turn succeeded", r3.get("succeeded") is True)
            m3 = msgs(upstream_calls()[-1])
            r3roles = [m.get("role") for m in m3]
            check("C3 normal path sends user->assistant->user", r3roles == ["user", "assistant", "user"],
                  r3roles)
            check("C3 first instruction retained exactly once in history",
                  [m.get("content") for m in m3].count(T) == 1,
                  [m.get("content") for m in m3])

            # ---- C4: legitimate identical re-ask after an assistant reply is NOT dropped ----
            same = "重复问同一个问题"
            await exec_(same, "sess-dup")
            await exec_(same, "sess-dup")  # same text again, after assistant answered
            c4 = msgs(upstream_calls()[-1])
            c4roles = [m.get("role") for m in c4]
            check("C4 user re-asking the same text after an answer is preserved",
                  c4roles == ["user", "assistant", "user"]
                  and [m.get("content") for m in c4].count(same) == 2, c4roles)

            # ---- C5: legacy pre-fix session (trailing dup already on disk) is healed ----
            legacy = "存量会话里的旧指令"
            store.append_session_turn("sess-legacy", [{"role": "user", "content": legacy}])
            before = [m["role"] for m in (store.get_session("sess-legacy") or {})["messages"]]
            check("C5 legacy fixture really holds a bare trailing user turn", before == ["user"], before)
            await exec_(legacy, "sess-legacy")
            c5 = msgs(upstream_calls()[-1])
            check("C5 read-side backstop: legacy duplicate dropped, single user sent",
                  [m.get("role") for m in c5] == ["user"]
                  and [m.get("content") for m in c5].count(legacy) == 1,
                  [m.get("content") for m in c5])

            # ---- C6: fresh session (no history) unaffected ----
            fresh = await exec_("全新会话第一条", "sess-fresh")
            check("C6 fresh session succeeded & persisted",
                  fresh.get("succeeded") is True
                  and [m["role"] for m in (store.get_session("sess-fresh") or {})["messages"]]
                  == ["user", "assistant"])

            # ---- C7: bad gateway / transport error path also leaves no turn ----
            mock_llm.app.state.scenario_override = "error_429"
            bad = await exec_("限流场景", "sess-429")
            r429_roles = [m["role"] for m in (store.get_session("sess-429") or {}).get("messages") or []]
            check("C7 429 failure: succeeded=false and no turn persisted",
                  bad.get("succeeded") is False and r429_roles == [], (bad.get("succeeded"), r429_roles))
        await rt.stop()
    finally:
        mock_llm.app.state.scenario_override = None
        await llm.stop()

    # ---- H1..H5: helper semantics in isolation ----
    H = drop_trailing_duplicate_user_instruction
    incoming = {"role": "user", "content": "X"}
    check("H1 empty history unchanged", H([], incoming) == [])
    check("H2 non-user incoming unchanged",
          H([{"role": "user", "content": "X"}], {"role": "assistant", "content": "X"})
          == [{"role": "user", "content": "X"}])
    check("H3 empty/missing incoming content unchanged",
          H([{"role": "user", "content": "X"}], {"role": "user", "content": ""})
          == [{"role": "user", "content": "X"}])
    multi = [{"role": "user", "content": "X"}, {"role": "user", "content": "X"},
             {"role": "assistant", "content": "A"}, {"role": "user", "content": "X"}]
    check("H4 all consecutive trailing duplicates dropped",
          H(multi, incoming) == multi[:3], H(multi, incoming))
    keep = [{"role": "user", "content": "Y"}, {"role": "assistant", "content": "A"},
            {"role": "user", "content": "Z"}]
    check("H5 non-matching history untouched", H(keep, incoming) == keep)
    check("H6 helper returns a new list (no mutation of caller history)",
          (lambda h: H(h, incoming) is not h)(list(multi)))

    print("\n== SUMMARY ==")
    print(json.dumps({"ok": not FAILS, "failures": FAILS, "tmp": str(tmp)}))
    return 0 if not FAILS else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
