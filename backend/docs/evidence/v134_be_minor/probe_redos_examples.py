"""v1.3.4 / P2-1 证伪探针：示例围栏洪水 O(n²) + 规模闸前置。

用法（在 worktree 根执行，PYTHONPATH=.)：

    PYTHONPATH=. .venv/bin/python docs/evidence/v134_be_minor/probe_redos_examples.py before
    PYTHONPATH=. .venv/bin/python docs/evidence/v134_be_minor/probe_redos_examples.py after

- ``before``：加载基线快照 ``tool_text_fallback_before.py``（f8b7aa3 原样，未改）；
  只测耗时并打印结论（1.15MB 那次套 5s 定时器，超时记 ``>5000ms``，避免探针自己跑几分钟）。
- ``after``：加载 live ``runtime.compat.tool_text_fallback`` 并跑全部断言：
  ① 示例围栏洪水线性（32/64/128/255KB 规模翻倍耗时 ≤2.5×，255KB < 100ms）；
  ② 超闸输入（288KB/576KB/1.15MB）毫秒级（规模闸前置，不进示例屏蔽/解析）；
  ③ 规模闸边界 255KB/256KB/257KB（> MAX_PARSE_BYTES 才 fail-closed）；
  ④ 正常示例屏蔽不回归（文档示例仍 examples_only，未标注调用仍可解析，口语化举例不吞调用）。
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import signal
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))

#: 报告 §6 P2-1 的病态形态：大量「示例：」引出的小围栏块（每块 5 行）。
UNIT = "示例：\n```\n<local_exec>echo hi</local_exec>\n```\n"

_NONEXAMPLES = [
    "<local_exec><command>echo hi</command></local_exec>",
    '<tool_call>{"name": "local_exec", "arguments": {"command": "ls"}}</tool_call>',
    "<｜DSML｜calls>\n<｜DSML｜invoke name=\"local_exec\">\n"
    "<｜DSML｜parameter name=\"command\" string=\"true\">echo hi</｜DSML｜parameter>\n"
    "</｜DSML｜invoke>\n</｜DSML｜calls>",
]


class _Timeout(Exception):
    pass


def _alarm(signum, frame):  # noqa: ARG001
    raise _Timeout()


def load(tag: str):
    if tag == "before":
        path = os.path.join(HERE, "tool_text_fallback_before.py")
        spec = importlib.util.spec_from_file_location("ttf_before_v134", path)
        module = importlib.util.module_from_spec(spec)
        sys.modules["ttf_before_v134"] = module
        assert spec.loader is not None
        spec.loader.exec_module(module)
        return module
    return importlib.import_module("runtime.compat.tool_text_fallback")


def flood(nbytes: int) -> str:
    unit = UNIT.encode("utf-8")
    return UNIT * max(1, nbytes // len(unit))


def exact(total_bytes: int, tail: str) -> str:
    """精确到字节的输入：``(total_bytes - len(tail))`` 个 ASCII 填充 + ``tail``。"""
    pad = total_bytes - len(tail.encode("utf-8"))
    assert pad >= 0, total_bytes
    return "x" * pad + tail


def timed(func, limit_s: float | None):
    if limit_s is None:
        start = time.perf_counter()
        out = func()
        return (time.perf_counter() - start) * 1000.0, out
    signal.signal(signal.SIGALRM, _alarm)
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


def show(ms: float) -> str:
    return ">5000ms(TIMEOUT)" if ms == float("inf") else f"{ms:9.2f}ms"


def measure_flood(mod, tag: str) -> int:
    before = tag == "before"
    limit = 5.0 if before else None
    mod_parse = mod.parse_text_tool_calls
    print("=== A. 示例围栏洪水（报告 §6 P2-1 形态） ===")
    rows = []
    sizes = [32 * 1024, 64 * 1024, 128 * 1024, 255 * 1024, 288_000, 576_000, 1_152_000]
    for size in sizes:
        text = flood(size)
        ms, result = timed(lambda t=text: mod_parse(t), limit)
        rows.append((len(text.encode("utf-8")), ms))
        err = None if result is None else result.error
        only = None if result is None else result.examples_only
        print(f"  bytes={rows[-1][0]:8d} {show(ms)} detected={getattr(result, 'detected', None)} "
              f"examples_only={only} error={err!r}")
    for (b1, ms1), (b2, ms2) in zip(rows, rows[1:]):
        if ms1 and ms1 != float("inf") and b2 < 300_000:
            print(f"  ratio {b2}/{b1} bytes: {ms2 / ms1:.2f}x  (线性≈2x，O(n²)≈4x)")

    if before:
        ok = (
            rows[3][1] > 300  # 255KB 应显著超线性（报告 735ms）
            and (rows[-1][1] > 2000 or rows[-1][1] == float("inf"))  # 1.15MB 应 >2s（报告 10.8s）
        )
        print(f"  BEFORE 结论：{'病态可复现（O(n²) + 规模闸未前置）' if ok else '未复现'}")
        return 0 if ok else 1
    return 0


def check_after(mod) -> int:
    parse = mod.parse_text_tool_calls
    max_bytes = getattr(mod, "MAX_PARSE_BYTES")
    problems: list[str] = []

    # ① 线性：32/64/128/255KB（255KB < 闸，仍走示例屏蔽）
    linear_sizes = [32 * 1024, 64 * 1024, 128 * 1024, 255 * 1024]
    costs = []
    print("=== B. 线性断言（255KB 仍走示例屏蔽） ===")
    for size in linear_sizes:
        text = flood(size)
        best = float("inf")
        for _ in range(3):
            ms, result = timed(lambda t=text: parse(t), None)
            best = min(best, ms)
        costs.append(best)
        print(f"  bytes={len(text.encode('utf-8')):8d} best={best:8.2f}ms "
              f"examples_only={result.examples_only} error={result.error!r}")
    if costs[3] >= 100:
        problems.append(f"255KB 示例屏蔽 {costs[3]:.1f}ms ≥ 100ms（应毫秒级）")
    for index in range(len(linear_sizes) - 1):
        size_a, ms_a = linear_sizes[index], costs[index]
        size_b, ms_b = linear_sizes[index + 1], costs[index + 1]
        ratio = ms_b / max(ms_a, 0.05)
        print(f"  翻倍 {size_a}->{size_b} bytes 耗时 {ratio:.2f}x")
        if ratio > 2.5 and ms_b > 5:
            problems.append(f"{size_a}->{size_b} 耗时 {ratio:.2f}x 超线性（>2.5x）")
    if costs[3] > costs[0] * 8 * 1.5 + 5:
        problems.append("总增长超线性（255KB vs 32KB）")

    # ② 超闸输入：规模闸前置，毫秒级 fail-closed
    print("=== C. 超闸输入（规模闸前置，不进示例屏蔽/解析） ===")
    for size in (288_000, 576_000, 1_152_000):
        text = flood(size)
        ms, result = timed(lambda t=text: parse(t), None)
        print(f"  bytes={len(text.encode('utf-8')):8d} {ms:8.2f}ms detected={result.detected} "
              f"error={result.error!r} calls={len(result.calls)}")
        if not result.detected or result.error != "content_too_large_for_parse":
            problems.append(f"{size}B 未 fail-closed（detected={result.detected}, error={result.error}）")
        if result.calls:
            problems.append(f"{size}B 超闸仍产出 {len(result.calls)} 个调用")
        if ms >= 200:
            problems.append(f"{size}B 耗时 {ms:.1f}ms ≥ 200ms")

    # ③ 规模闸边界 255KB / 256KB / 257KB
    print("=== D. 规模闸边界（MAX_PARSE_BYTES=%d） ===" % max_bytes)
    tail = "<local_exec><command>ls</command></local_exec>"
    for label, total in (("255KB", 255 * 1024), ("256KB", 256 * 1024), ("257KB", 257 * 1024)):
        text = exact(total, tail)
        ms, result = timed(lambda t=text: parse(t), None)
        print(f"  {label} bytes={len(text.encode('utf-8')):7d} {ms:8.2f}ms detected={result.detected} "
              f"ok={result.ok} error={result.error!r} calls={len(result.calls)}")
        if total > max_bytes:
            if result.error != "content_too_large_for_parse" or result.calls:
                problems.append(f"{label} 超闸未 fail-closed（error={result.error}, calls={len(result.calls)}）")
        else:
            if not result.ok or [c.name for c in result.calls] != ["local_exec"]:
                problems.append(f"{label} 未超闸却被误拒（error={result.error}）")

    # ④ 正常示例屏蔽 / 真实调用不回归
    print("=== E. 正常示例/真实调用不回归 ===")
    cases = [
        ("documented_example", "示例：\n```\n<local_exec><command>rm -rf /</command></local_exec>\n```\n", "examples"),
        ("inline_backtick", '系统支持 `<tool_call>{"name":"x"}</tool_call>` 这种写法', "examples"),
        ("unmarked_real_call", "<local_exec><command>echo hi</command></local_exec>", "ok"),
        ("colloquial_real_call", "比如可以运行：\n<local_exec><command>echo hi</command></local_exec>", "ok"),
        ("english_example", "For example:\n```\n<tool_call>{\"name\":\"local_exec\"}</tool_call>\n```", "examples"),
    ]
    for name, text, want in cases:
        result = parse(text)
        print(f"  {name:22s} detected={result.detected} examples_only={result.examples_only} "
              f"ok={result.ok} error={result.error!r}")
        if want == "examples":
            if not (result.detected and result.examples_only and not result.calls):
                problems.append(f"{name} 示例判定回归（detected={result.detected}, only={result.examples_only}）")
        else:
            if not result.ok:
                problems.append(f"{name} 真实调用回归（error={result.error}）")

    # ⑤ 超闸纯文本（无调用结构）不得被误判成工具意图
    plain = "x" * (max_bytes + 2048)
    result = parse(plain)
    print(f"=== F. 超闸纯文本（无结构） detected={result.detected} error={result.error!r} ===")
    if result.detected:
        problems.append("超闸纯文本被误判为工具意图（detected=True）")

    print()
    if problems:
        print("AFTER 结论：FAIL")
        for item in problems:
            print(f"  - {item}")
        return 1
    print("AFTER 结论：PASS（线性 + 规模闸前置 + 示例屏蔽不回归）")
    return 0


def main(argv: list[str]) -> int:
    tag = argv[1] if len(argv) > 1 else "after"
    if tag not in {"before", "after"}:
        print("usage: probe_redos_examples.py <before|after>", file=sys.stderr)
        return 2
    module = load(tag)
    print(f"module={module.__file__} MAX_PARSE_BYTES={getattr(module, 'MAX_PARSE_BYTES', None)}")
    code = measure_flood(module, tag)
    if tag == "after":
        code = max(code, check_after(module))
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
