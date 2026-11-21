"""Provider 可达性主动探测（DEF-003）。

背景（阶段三测试 R1，P1）：Runtime 侧「应用成功后 5s 观察窗」只证明进程没崩，
把**连不上的 Provider**（``http://127.0.0.1:9/v1``）当成了 ``last_good``，坏配置被
固化成回滚基线 —— 之后回滚也会回到坏版本。

因此 last_good 提升前由 Console **主动探测**一次目标版本的 Provider：

- ``GET {base_url}/models``（OpenAI 兼容契约，mock-llm 与真实供应商都支持）；
- 连接错误 / 超时 / 5xx → 不可用；401/403 说明**服务可达**（只是鉴权问题），算通过；
- 结果带 TTL 缓存，避免心跳路径重复打网络。

探测在写事务内执行（last_good 变更在心跳落库路径上），所以超时必须很短
（默认 1500ms，``FA_LAST_GOOD_PROBE_TIMEOUT_MS`` 可调），且只在
「last_good 指针真的发生变化」时触发。
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger("flashagent.console.provider_health")

DEFAULT_TIMEOUT_MS = 1500
MAX_TIMEOUT_MS = 10_000
CACHE_TTL_SECONDS = 60.0
_CACHE: dict[tuple[str, str], tuple[float, "ProbeResult"]] = {}


@dataclass(frozen=True, slots=True)
class ProbeResult:
    ok: bool
    detail: str

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "detail": self.detail}


def probe_enabled() -> bool:
    """是否启用 last_good 提升前的主动探测（生产默认开启）。

    单测/E2E 环境没有真实 Provider，可用 ``FA_LAST_GOOD_PROBE=0`` 显式关闭；
    关闭是**显式**行为（必须设置环境变量），避免配置遗漏导致安全网静默消失。
    """
    raw = os.environ.get("FA_LAST_GOOD_PROBE")
    if raw is None:
        return True
    return raw.strip().lower() not in {"0", "false", "off", "no", "disabled"}


def probe_timeout_ms() -> int:
    raw = os.environ.get("FA_LAST_GOOD_PROBE_TIMEOUT_MS")
    if not raw or not raw.strip():
        return DEFAULT_TIMEOUT_MS
    try:
        value = int(float(raw))
    except ValueError:
        return DEFAULT_TIMEOUT_MS
    return max(100, min(value, MAX_TIMEOUT_MS))


def provider_signature(provider: dict[str, Any] | None) -> str:
    if not isinstance(provider, dict):
        return ""
    return f"{provider.get('base_url', '')}|{provider.get('model', '')}"


def _probe(provider: dict[str, Any], timeout_ms: int) -> ProbeResult:
    import httpx

    base_url = str(provider.get("base_url") or "").rstrip("/")
    if not base_url:
        return ProbeResult(False, "provider.base_url 为空，无法探测")
    url = f"{base_url}/models"
    try:
        with httpx.Client(timeout=timeout_ms / 1000.0, follow_redirects=False) as client:
            response = client.get(url)
    except httpx.TimeoutException:
        return ProbeResult(False, f"探测 {url} 超时（{timeout_ms}ms）")
    except Exception as exc:  # noqa: BLE001 - 连接拒绝/DNS/协议错误都算不可达
        return ProbeResult(False, f"探测 {url} 失败: {type(exc).__name__}: {str(exc)[:160]}")
    if response.status_code >= 500:
        return ProbeResult(False, f"探测 {url} 返回 {response.status_code}")
    # 401/403 说明服务可达（鉴权另说）；2xx/3xx/4xx 都视为「可达」
    return ProbeResult(True, f"探测 {url} 返回 {response.status_code}")


def probe_provider(
    provider: dict[str, Any] | None, *, timeout_ms: int | None = None, use_cache: bool = True
) -> ProbeResult:
    """探测 Provider 是否可达（带 TTL 缓存，失败也缓存以免心跳风暴）。"""
    if not isinstance(provider, dict):
        return ProbeResult(False, "没有 provider 配置可探测")
    signature = provider_signature(provider)
    now = time.monotonic()
    if use_cache:
        cached = _CACHE.get((signature, "probe"))
        if cached is not None and now - cached[0] < CACHE_TTL_SECONDS:
            return cached[1]
    result = _probe(provider, timeout_ms or probe_timeout_ms())
    if use_cache:
        _CACHE[(signature, "probe")] = (now, result)
    return result


def clear_cache() -> None:
    _CACHE.clear()
