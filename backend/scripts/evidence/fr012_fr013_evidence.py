"""FR-012 / FR-013 真机证据：真实进程 + 真实 HTTP，断言业务写次数。

为什么需要独立脚本（而不是只跑 pytest）：审计缺口 G-14 的措辞是「无**真机**取消效果
证据」。pytest 里的 Redis 也用真实 uvicorn，但它和被断言的 Runtime 在同一个事件循环里；
本脚本把三者都拉成**独立操作系统进程**：

    mock-llm (uvicorn 子进程)   mock-mcp (uvicorn 子进程)   runtime (uvicorn 子进程)

因此「崩溃」可以用 SIGKILL 真杀进程（没有 lifespan 清理、没有取消回调），「超时/取消」
是跨进程的真实网络行为，最终的业务写次数从 mock-mcp 进程的 `/__mock/stats` 读回来。

场景（每个场景前 reset mock-mcp 计数）：

1. ``dry_run``      —— 写工具不出网（0 写）、只读工具真实执行（真实命中 MCP）；
2. ``compare``      —— 同任务 flash vs native，记录调用数/延迟/差异；native 不可用如实降级；
3. ``success_replay`` —— 成功写一次 + 同 call_id 重放 → 业务写仍为 1（回放口径）；
4. ``timeout``      —— 写超时 → OUTCOME_UNKNOWN，重试被拒，业务写恰好 1；
5. ``cancel``       —— 客户端取消 → 结果未知，重试被拒，业务写恰好 1；
6. ``crash``        —— 写到一半 SIGKILL → 重启后同 call_id 被拒，业务写恰好 1。

用法：
    .venv/bin/python scripts/evidence/fr012_fr013_evidence.py
产物：
    docs/evidence/fr012_fr013/evidence.json（结构化证据，供审计矩阵引用）
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[2]
EVIDENCE_DIR = ROOT / "docs" / "evidence" / "fr012_fr013"
TOKEN = "fr012-fr013-evidence-token"
CALL_ID = "call-evidence-fixed-1"
READ_TOOL = {
    "name": "search_docs",
    "description": "检索文档（只读）",
    "parameters": {"type": "object", "properties": {"q": {"type": "string"}}},
    "read_only": True,
}
WRITE_TOOL = {
    "name": "create_ticket",
    "description": "创建工单（业务写）",
    "parameters": {"type": "object", "properties": {"title": {"type": "string"}}},
    "read_only": False,
}


# ---------------------------------------------------------------------------
# 进程管理
# ---------------------------------------------------------------------------
def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def spawn(module: str, port: int, *, env: dict[str, str]) -> subprocess.Popen:
    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", module, "--host", "127.0.0.1",
         "--port", str(port), "--log-level", "warning"],
        cwd=str(ROOT), env={**os.environ, **env},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    wait_http(f"http://127.0.0.1:{port}/health", process=process)
    return process


def wait_http(url: str, *, process: subprocess.Popen | None = None, timeout: float = 40) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process is not None and process.poll() is not None:
            raise RuntimeError(f"进程退出：{url}")
        try:
            if httpx.get(url, timeout=1).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.05)
    raise TimeoutError(f"等待服务就绪超时：{url}")


def stop(process: subprocess.Popen | None, *, hard: bool = False) -> None:
    if process is None or process.poll() is not None:
        return
    if hard:
        process.send_signal(signal.SIGKILL)
    else:
        process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:  # pragma: no cover - 兜底
        process.kill()
        process.wait(timeout=5)


# ---------------------------------------------------------------------------
# 场景
# ---------------------------------------------------------------------------
class Evidence:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.state_dir = root / "runtime"
        self.results: dict[str, Any] = {}
        self.llm: subprocess.Popen | None = None
        self.mcp: subprocess.Popen | None = None
        self.runtime: subprocess.Popen | None = None
        self.llm_port = free_port()
        self.mcp_port = free_port()
        self.runtime_port = free_port()

    # --- 生命周期 ---
    def start_all(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.llm = spawn("mocks.mock_llm:app", self.llm_port, env={})
        self.mcp = spawn("mocks.mock_mcp:app", self.mcp_port, env={})
        self._write_config()
        self.runtime = self.start_runtime()

    def _write_config(self) -> None:
        sys.path.insert(0, str(ROOT))
        from runtime.config_store import RuntimeStateStore

        store = RuntimeStateStore(self.state_dir)
        store.apply_config(
            version_id="v-evidence", version_no=1, sha256="0" * 64,
            change_class="hot_reload",
            body={
                "provider": {
                    "base_url": f"http://127.0.0.1:{self.llm_port}/v1",
                    "model": "mock-small",
                },
                "runner": {
                    "engine": "flash", "max_model_calls": 3, "max_tool_rounds": 2,
                    "max_recovery_calls": 0,
                },
            },
        )

    def start_runtime(self) -> subprocess.Popen:
        return spawn(
            "runtime.service:app",
            self.runtime_port,
            env={
                "FA_RUNTIME_STATE_DIR": str(self.state_dir),
                "FA_RUNTIME_INTERNAL_TOKEN": TOKEN,
                "FA_MOCK_MCP_URL": f"http://127.0.0.1:{self.mcp_port}/mcp",
                "FA_ALLOW_WRITE_TOOLS": "1",
                "FA_LAST_GOOD_PROBE": "0",
                "FA_CONTROL_ENABLED": "0",
            },
        )

    def stop_all(self) -> None:
        stop(self.runtime)
        stop(self.llm)
        stop(self.mcp)

    # --- mock 控制/观测 ---
    def reset_mocks(self) -> None:
        httpx.post(f"http://127.0.0.1:{self.mcp_port}/__mock/reset", timeout=5)
        httpx.post(f"http://127.0.0.1:{self.llm_port}/__mock/reset", timeout=5)

    def llm_scenario(self, scenario: str, tool: str) -> None:
        httpx.post(f"http://127.0.0.1:{self.llm_port}/__mock/scenario/{scenario}", timeout=5)
        httpx.post(f"http://127.0.0.1:{self.llm_port}/__mock/tool/{tool}", timeout=5)

    def mcp_stats(self) -> dict[str, Any]:
        return httpx.get(f"http://127.0.0.1:{self.mcp_port}/__mock/stats", timeout=5).json()

    def business_writes(self) -> dict[str, Any]:
        stats = self.mcp_stats()
        started = [item for item in stats.get("started") or [] if item["name"] == "create_ticket"]
        completed = [item for item in stats["calls"] if item["name"] == "create_ticket"]
        return {
            # 到达业务系统的写调用次数（延迟前登记）：这才是"有没有重复写"的证据
            "create_attempts": len(started),
            "create_completed": len(completed),
            "tickets": stats["tickets"],
        }

    def ledger(self) -> dict[str, Any]:
        path = self.state_dir / "effects.json"
        if not path.exists():
            return {}
        return json.loads(path.read_text(encoding="utf-8")).get("entries") or {}

    # --- HTTP ---
    def execute(self, body: dict[str, Any], *, timeout: float = 60) -> httpx.Response:
        return httpx.post(
            f"http://127.0.0.1:{self.runtime_port}/v1/execute", json=body, timeout=timeout,
            headers={"X-Runtime-Token": TOKEN},
        )

    def compare(self, body: dict[str, Any], *, timeout: float = 120) -> httpx.Response:
        return httpx.post(
            f"http://127.0.0.1:{self.runtime_port}/v1/compare", json=body, timeout=timeout,
            headers={"X-Runtime-Token": TOKEN},
        )

    def write_body(self, *, delay: float, timeout: float, call_id: str = CALL_ID) -> dict[str, Any]:
        return {
            "messages": [{"role": "user", "content": "请创建工单"}],
            "mode": "fast_tool",
            "tools": [WRITE_TOOL],
            "max_model_calls": 2,
            "max_tool_rounds": 1,
            "timeout_seconds": timeout,
            "approved_tool_calls": [{
                "id": call_id, "name": "create_ticket",
                "arguments": {"title": "FR-012 证据", "_delay_seconds": delay},
            }],
            "write_enabled": True,
            "write_authorized": True,
        }

    # --- 场景实现 ---
    def scenario_dry_run(self) -> dict[str, Any]:
        self.reset_mocks()
        self.llm_scenario("tool", "create_ticket")
        write_resp = self.execute({
            "messages": [{"role": "user", "content": "帮我建工单"}],
            "mode": "fast_tool", "tools": [WRITE_TOOL, READ_TOOL],
            "max_model_calls": 3, "max_tool_rounds": 2, "timeout_seconds": 20,
            "dry_run": True,
        })
        write_data = write_resp.json()
        writes_after_write = self.business_writes()

        self.llm_scenario("tool", "search_docs")
        read_data = self.execute({
            "messages": [{"role": "user", "content": "查合同模板"}],
            "mode": "fast_tool", "tools": [WRITE_TOOL, READ_TOOL],
            "max_model_calls": 3, "max_tool_rounds": 2, "timeout_seconds": 20,
            "dry_run": True,
        }).json()
        stats = self.mcp_stats()
        real_reads = [item for item in stats["calls"] if item["name"] == "search_docs"]

        assert write_data["metadata"]["dry_run"] is True
        assert write_data["metadata"]["dry_run_summary"]["mocked_write_calls"] == 1
        assert writes_after_write["create_attempts"] == 0, "Dry Run 的写工具出网了"
        assert writes_after_write["tickets"] == [], "Dry Run 产生真实业务写"
        assert read_data["metadata"]["dry_run_summary"]["real_read_calls"] == 1
        assert real_reads, "Dry Run 的只读工具没有真实执行"
        return {
            "write_dry_run_summary": write_data["metadata"]["dry_run_summary"],
            "write_tool_results": write_data["tool_results"],
            "business_writes_after_mocked_write": writes_after_write,
            "read_dry_run_summary": read_data["metadata"]["dry_run_summary"],
            "mcp_read_calls": len(real_reads),
            "ledger_entries": self.ledger(),
        }

    def scenario_compare(self) -> dict[str, Any]:
        self.reset_mocks()
        self.llm_scenario("tool", "search_docs")
        resp = self.compare({
            "messages": [{"role": "user", "content": "查合同模板"}],
            "mode": "fast_tool", "tools": [READ_TOOL],
            "max_model_calls": 3, "max_tool_rounds": 2, "timeout_seconds": 30,
            "engines": ["flash", "native"],
        })
        assert resp.status_code == 200, resp.text
        data = resp.json()
        runs = {item["engine"]: item for item in data["runs"]}
        assert runs["flash"]["model_calls"] >= 1
        assert runs["flash"]["elapsed_ms"] >= 0
        if not runs["native"]["available"] or runs["native"]["state"] is None:
            assert data["degraded"], "native 不可用却没有如实降级"
        return {
            "dry_run": data["dry_run"],
            "runs": data["runs"],
            "differences": data["differences"],
            "degraded": data["degraded"],
            "task": data["task"],
            "business_writes": self.business_writes(),
        }

    def scenario_success_replay(self) -> dict[str, Any]:
        self.reset_mocks()
        call_id = "call-evidence-replay"
        body = self.write_body(delay=0.0, timeout=20, call_id=call_id)
        first = self.execute(body).json()
        after_first = self.business_writes()
        second = self.execute(body).json()
        after_second = self.business_writes()
        assert first["tool_results"][0]["is_error"] is False
        assert second["tool_results"][0]["is_error"] is False
        assert after_second["create_attempts"] == 1, "重放期间业务系统收到第二次调用"
        assert len(after_second["tickets"]) == 1
        return {
            "first": {"state": first["state"], "tool_results": first["tool_results"]},
            "replay": {"state": second["state"], "tool_results": second["tool_results"]},
            "writes_after_first": after_first,
            "writes_after_replay": after_second,
            "ledger_entry": self.ledger().get(f"create_ticket:{call_id}"),
        }

    def scenario_timeout(self) -> dict[str, Any]:
        self.reset_mocks()
        call_id = "call-evidence-timeout"
        body = self.write_body(delay=2.5, timeout=2, call_id=call_id)
        timed = self.execute(body, timeout=30).json()
        ledger_at_timeout = self.ledger().get(f"create_ticket:{call_id}")
        retry = self.execute(body, timeout=30).json()
        time.sleep(3.0)  # 等业务系统把第一次写落地
        writes = self.business_writes()
        # 运行级超时与效果账本超时同源（都是 timeout_seconds），谁先触发取决于调度：
        # 运行级 → state=timeout；账本级 → 该写返回 EFFECT_OUTCOME_UNKNOWN 后继续作答。
        # 两种都算「超时后效果未知」，判据是账本与业务写次数，不是 state 字符串。
        assert timed["state"] in {"timeout", "completed"}, timed["state"]
        assert ledger_at_timeout is not None, "超时后账本没有效果记录"
        assert ledger_at_timeout["status"] in {"started", "unknown"}, ledger_at_timeout
        assert retry["tool_results"][0]["error_code"] == "EFFECT_OUTCOME_UNKNOWN"
        assert writes["create_attempts"] == 1, f"超时后重复写：{writes}"
        assert len(writes["tickets"]) == 1
        return {
            "first_state": timed["state"],
            "first_tool_results": timed.get("tool_results") or [],
            "ledger_at_timeout": ledger_at_timeout,
            "retry_result": retry["tool_results"][0],
            "business_writes": writes,
            "ledger_final": self.ledger().get(f"create_ticket:{call_id}"),
        }

    def _wait_for_write_call(self, timeout: float = 20) -> None:
        """等「调用到达业务系统」（started，延迟前登记），不是在等它写完。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            stats = self.mcp_stats()
            if any(item["name"] == "create_ticket" for item in stats.get("started") or []):
                return
            time.sleep(0.02)
        raise AssertionError("业务系统始终没收到写调用（场景无效）")

    def scenario_cancel(self) -> dict[str, Any]:
        self.reset_mocks()
        call_id = "call-evidence-cancel"
        body = self.write_body(delay=3.0, timeout=30, call_id=call_id)
        # 客户端 0.5s 断开：Runtime 侧 await 被取消 → 效果未知
        try:
            with httpx.Client(timeout=0.5) as client:
                client.post(
                    f"http://127.0.0.1:{self.runtime_port}/v1/execute", json=body,
                    headers={"X-Runtime-Token": TOKEN},
                )
        except httpx.HTTPError as exc:
            cancelled = type(exc).__name__
        else:  # pragma: no cover - 极端情况下请求在 0.5s 内返回
            cancelled = "completed_within_timeout"
        ledger_after_cancel = self.ledger().get(f"create_ticket:{call_id}")
        retry = self.execute(body, timeout=30).json()
        time.sleep(3.5)
        writes = self.business_writes()
        assert ledger_after_cancel is not None, "取消后账本没有留下效果记录（可能被当成未执行）"
        assert retry["tool_results"][0]["error_code"] == "EFFECT_OUTCOME_UNKNOWN"
        assert writes["create_attempts"] == 1, f"取消后重复写：{writes}"
        return {
            "client_abort": cancelled,
            "ledger_after_cancel": ledger_after_cancel,
            "retry_result": retry["tool_results"][0],
            "business_writes": writes,
            "ledger_final": self.ledger().get(f"create_ticket:{call_id}"),
        }

    def scenario_crash(self) -> dict[str, Any]:
        self.reset_mocks()
        call_id = "call-evidence-crash"
        body = self.write_body(delay=6.0, timeout=30, call_id=call_id)
        import threading

        def _fire() -> None:
            try:
                self.execute(body, timeout=60)
            except httpx.HTTPError:
                pass

        worker = threading.Thread(target=_fire, daemon=True)
        worker.start()
        self._wait_for_write_call()
        ledger_before = self.ledger().get(f"create_ticket:{call_id}")
        assert ledger_before is not None, "写调用到达业务系统时账本里没有 started 条目"
        assert ledger_before["status"] == "started", ledger_before
        stop(self.runtime, hard=True)  # SIGKILL：无清理、无终态写回
        self.runtime = None
        time.sleep(7.0)  # 让业务系统把第一次写写完
        writes_after_crash = self.business_writes()
        ledger_after_crash = self.ledger().get(f"create_ticket:{call_id}")

        self.runtime = self.start_runtime()  # 重启（同一状态目录）
        retry = self.execute(body, timeout=30).json()
        writes_final = self.business_writes()
        assert ledger_after_crash is not None
        assert ledger_after_crash["status"] == "started", ledger_after_crash
        assert retry["tool_results"][0]["error_code"] == "EFFECT_OUTCOME_UNKNOWN"
        assert writes_final["create_attempts"] == 1, f"崩溃重启后重复写：{writes_final}"
        assert len(writes_final["tickets"]) == 1
        return {
            "ledger_before_kill": ledger_before,
            "ledger_after_crash": ledger_after_crash,
            "writes_after_crash": writes_after_crash,
            "retry_result": retry["tool_results"][0],
            "writes_final": writes_final,
            "ledger_final": self.ledger().get(f"create_ticket:{call_id}"),
        }

    # --- 入口 ---
    def run(self) -> dict[str, Any]:
        self.start_all()
        try:
            for name in ("dry_run", "compare", "success_replay", "timeout", "cancel", "crash"):
                started = time.monotonic()
                payload = getattr(self, f"scenario_{name}")()
                self.results[name] = {
                    "passed": True,
                    "elapsed_s": round(time.monotonic() - started, 2),
                    "evidence": payload,
                }
                print(f"[PASS] {name} ({self.results[name]['elapsed_s']}s)")
        finally:
            self.stop_all()
        return self.results


def main() -> int:
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    evidence = Evidence(Path(os.environ.get("FA_EVIDENCE_ROOT", "/tmp/fa-fr012-fr013")))
    try:
        results = evidence.run()
    except AssertionError as exc:
        print(f"[FAIL] 断言未通过：{exc}", file=sys.stderr)
        return 1
    output = EVIDENCE_DIR / "evidence.json"
    output.write_text(
        json.dumps(
            {
                "requirement": ["FR-012", "FR-013"],
                "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "processes": {
                    "mock_llm": "uvicorn mocks.mock_llm:app",
                    "mock_mcp": "uvicorn mocks.mock_mcp:app",
                    "runtime": "uvicorn runtime.service:app",
                },
                "scenarios": results,
            },
            ensure_ascii=False, indent=2,
        ),
        encoding="utf-8",
    )
    print(f"\n证据已写入 {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
