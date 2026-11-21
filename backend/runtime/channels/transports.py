"""企微长连接 / 出站传输层（DEF-008 接线）。

适配器（``runtime.channels.wecom``）只依赖 ``LongConnectionTransport`` 协议，本模块提供
两种真实传输，便于在 Mock 与部署环境之间切换而不改协议逻辑：

- :class:`WebSocketTransport` —— 长连接（``ws://`` / ``wss://``），帧为 JSON：
  ``hello`` / ``ping`` / ``pong`` / ``message`` / ``closing`` / ``ack``（与
  ``mocks/mock_wecom.py`` 同一协议）；鉴权走 ``Authorization: Bearer <BotSecret>``，
  密钥来自 SecretRef 注入的环境变量，**永不写入日志**；
- :class:`HttpOutbound` —— 出站发送（``http(s)://`` POST JSON），用于「只出站不接收」
  或网关形态；同样只带 Bearer 头。

真实企微智能机器人网关若在握手/帧格式上不同，只需替换本模块的 transport 工厂
（``runtime.channels.manager.ChannelManager`` 的 ``transport_factory`` 注入点），
协议上层（去重 / 白名单 / 分段 / 审批）保持不变。
"""

from __future__ import annotations

import json
import logging
from typing import Any

logger = logging.getLogger("flashagent.runtime.channels.transport")

try:  # websockets >= 13
    from websockets.asyncio.client import connect as ws_connect
except ImportError:  # pragma: no cover - 兼容旧版本
    from websockets.legacy.client import connect as ws_connect  # type: ignore[no-redef]


def _auth_headers(secret: str | None) -> dict[str, str]:
    """只在确有密钥时带上鉴权头；日志里绝不出现密钥本身。"""
    return {"Authorization": f"Bearer {secret}"} if secret else {}


class WebSocketTransport:
    """JSON 帧长连接传输（实现 ``LongConnectionTransport`` 协议）。"""

    def __init__(
        self,
        url: str,
        *,
        secret: str | None = None,
        open_timeout: float = 10.0,
        ping_interval: float | None = None,
        max_size: int = 4 * 1024 * 1024,
    ) -> None:
        self.url = url
        self.secret = secret
        self.open_timeout = open_timeout
        self.ping_interval = ping_interval
        self.max_size = max_size
        self._ws: Any = None
        self.connected = False

    async def connect(self) -> None:
        self._ws = await ws_connect(
            self.url,
            additional_headers=_auth_headers(self.secret),
            open_timeout=self.open_timeout,
            # 心跳由适配器显式发送（便于断言 15s 周期），关闭库内置 ping
            ping_interval=self.ping_interval,
            max_size=self.max_size,
        )
        self.connected = True

    async def recv(self) -> dict[str, Any]:
        if self._ws is None:
            raise ConnectionError("transport 未连接")
        raw = await self._ws.recv()
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            return {"type": "unknown", "raw": str(raw)[:200]}
        return value if isinstance(value, dict) else {"type": "unknown"}

    async def send(self, payload: dict[str, Any]) -> None:
        if self._ws is None:
            raise ConnectionError("transport 未连接")
        await self._ws.send(json.dumps(payload, ensure_ascii=False))

    async def close(self) -> None:
        ws, self._ws = self._ws, None
        self.connected = False
        if ws is not None:
            try:
                await ws.close()
            except Exception:  # noqa: BLE001 - 关闭失败不影响重连
                pass


class HttpOutbound:
    """出站发送（POST JSON）。失败信息只保留状态码与错误类型，不回显响应体。"""

    def __init__(
        self,
        url: str,
        *,
        secret: str | None = None,
        timeout_seconds: float = 10.0,
        transport: Any = None,
    ) -> None:
        self.url = url
        self.secret = secret
        self.timeout_seconds = timeout_seconds
        self._transport = transport

    async def send(self, payload: dict[str, Any]) -> dict[str, Any]:
        import httpx

        headers = {"Content-Type": "application/json", **_auth_headers(self.secret)}
        try:
            async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
                response = await client.post(self.url, json=payload, headers=headers)
        except Exception as exc:  # noqa: BLE001 - 网络异常统一降级为失败结果
            logger.warning("wecom outbound failed error=%s", type(exc).__name__)
            return {
                "status": "failed",
                "error_code": "OUTBOUND_REQUEST_FAILED",
                "error": f"{type(exc).__name__}: {str(exc)[:120]}",
            }
        if response.status_code >= 400:
            logger.warning("wecom outbound rejected status=%s", response.status_code)
            return {
                "status": "failed",
                "error_code": "OUTBOUND_REJECTED",
                "http_status": response.status_code,
            }
        return {"status": "sent", "http_status": response.status_code}


def websocket_transport_factory(
    url: str, *, secret: str | None = None, open_timeout: float = 10.0
):
    def factory() -> WebSocketTransport:
        return WebSocketTransport(url, secret=secret, open_timeout=open_timeout)

    return factory
