"""R2 / MAJOR-1 证伪探针：文本工具调用解析的 ReDoS / 事件循环阻塞。

用法：
    PYTHONPATH=<树根> python probe_redos_r2.py <after|before>

- ``after``：跑全部断言（正常三形态、裸字样、超长 fail-closed、事件循环 ticker）；
- ``before``：只测病态样例耗时（旧实现无 ``MAX_PARSE_BYTES`` / 收紧检测，断言会红），
  每个样例套 5s 定时器，超时记 ``>5000ms``，避免探针自己跑成几分钟。
"""
from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import importlib

_mod = importlib.import_module("runtime.compat.tool_text_fallback")
parse_text_tool_calls = _mod.parse_text_tool_calls
contains_tool_text = _mod.contains_tool_text
MAX_PARSE_BYTES = getattr(_mod, "MAX_PARSE_BYTES", None)

FORM_PAYLOADS = {
    "tool_call": "<tool_call>",
    "dsml_calls": "<｜DSML｜calls>",
    "local_exec": "<local_exec>",
    "dsml_invoke": '<｜DSML｜invoke name="local_exec">',
}

SIZES = {"5.5KB": 5500, "22KB": 22000, "88KB": 88000, "220KB": 220000}


class _Timeout(Exception):
    pass


def _alarm_handler(signum, frame):  # noqa: ARG001
    raise _Timeout()


def pathological(open_tag: str, size: int) -> str:
    unit = open_tag + '{"name": "local_exec", "arguments": {"command": "x"}}\n'
    repeat = max(1, size // len(unit))
    return unit * repeat


def timed(func, limit_s: float | None):
    if limit_s is None:
        start = time.perf_counter()
        out = func()
        return (time.perf_counter() - start) * 1000.0, out
    signal.signal(signal.SIGALRM, _alarm_handler)
    signal.setitimer(signal.ITIMER_REAL, limit_s)
    start = time.perf_counter()
    try:
        out = func()
        ms = (time.perf_counter() - start) * 1000.0
    except _Timeout:
        ms = float("inf")
        out = None
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
    return ms, out


def main(tag: str) -> int:
    before = tag == "before"
    limit = 5.0 if before else None
    print(f"=== probe tag={tag} ===")
    worst = 0.0
    for name, open_tag in FORM_PAYLOADS.items():
        for size_label, size in SIZES.items():
            text = pathological(open_tag, size)
            ms, result = timed(lambda t=text: parse_text_tool_calls(t), limit)
            worst = max(worst, ms)
            shown = ">5000ms(TIMEOUT)" if ms == float("inf") else f"{ms:8.1f}ms"
            err = None if result is None else result.error
            print(f"  {name:12s} {size_label:6s} chars={len(text):7d} {shown} error={err!r}")

    mixed = "".join(pathological(t, 55000) for t in FORM_PAYLOADS.values())
    ms, result = timed(lambda: parse_text_tool_calls(mixed), limit)
    worst = max(worst, ms)
    shown = ">5000ms(TIMEOUT)" if ms == float("inf") else f"{ms:8.1f}ms"
    print(f"  mixed(4x55KB) chars={len(mixed):7d} {shown}")

    if before:
        print(json.dumps({"tag": tag, "worst_ms": worst, "ok": True}))
        return 0

    filler = "x" * (MAX_PARSE_BYTES + 1024)
    oversized = filler + "<local_exec><command>ls</command></local_exec>"
    ms, result = timed(lambda: parse_text_tool_calls(oversized), None)
    print(
        f"  oversized     chars={len(oversized):7d} {ms:8.1f}ms "
        f"detected={result.detected} calls={len(result.calls)} error={result.error!r}"
    )
    assert result.detected and result.error == "content_too_large_for_parse"
    assert not result.calls

    dsml = (
        "<｜DSML｜calls>\n<｜DSML｜invoke name=\"local_exec\">\n"
        "<｜DSML｜parameter name=\"command\" string=\"true\">echo hi</｜DSML｜parameter>\n"
        "</｜DSML｜invoke>\n</｜DSML｜calls>"
    )
    cases = {
        "dsml": dsml,
        "tool_call": '<tool_call>{"name": "local_exec", "arguments": {"command": "ls"}}</tool_call>',
        "local_exec": "<local_exec><command>ls</command></local_exec>",
    }
    for name, text in cases.items():
        result = parse_text_tool_calls(text)
        print(
            f"  normal/{name:10s} calls={[(c.name, c.arguments) for c in result.calls]} "
            f"error={result.error!r}"
        )
        assert result.ok, (name, result)

    prose = [
        "DSML 是一种把工具调用写在文本里的标记语言，不是本系统的功能。",
        "查看文件 cat <local_exec.log> 的内容",
        "系统支持 <tool_call> 这种标签形式，但当前会话未下发工具。",
    ]
    for text in prose:
        result = parse_text_tool_calls(text)
        print(f"  prose detected={result.detected}")
        assert result.detected is False, text
        assert contains_tool_text(text) is False

    loop_hits = {"n": 0}

    async def probe_loop():
        async def ticker():
            while True:
                await asyncio.sleep(0.01)
                loop_hits["n"] += 1

        task = asyncio.create_task(ticker())
        start = time.perf_counter()
        parse_text_tool_calls(mixed)
        elapsed = time.perf_counter() - start
        await asyncio.sleep(0.05)
        task.cancel()
        return elapsed

    elapsed = asyncio.run(probe_loop())
    print(f"  loop: parse in-loop {elapsed * 1000:.1f}ms, ticker hits={loop_hits['n']}")
    print(f"  WORST_CASE_MS={worst:.1f}")
    print(json.dumps({"tag": tag, "worst_ms": round(worst, 1), "ok": True}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "after"))
