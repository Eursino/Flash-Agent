"""Channel 适配器（企微等）。"""

from runtime.channels.manager import ChannelManager  # noqa: F401
from runtime.channels.transports import (  # noqa: F401
    HttpOutbound,
    WebSocketTransport,
    websocket_transport_factory,
)
from runtime.channels.wecom import (  # noqa: F401
    ApprovalStore,
    DedupeStore,
    HandleResult,
    InboundMessage,
    WeComChannel,
    WeComConfig,
    WeComLongConnection,
    chunk_message,
    is_write_task,
)

__all__ = [
    "ApprovalStore",
    "ChannelManager",
    "DedupeStore",
    "HandleResult",
    "HttpOutbound",
    "InboundMessage",
    "WeComChannel",
    "WeComConfig",
    "WeComLongConnection",
    "WebSocketTransport",
    "chunk_message",
    "is_write_task",
    "websocket_transport_factory",
]
