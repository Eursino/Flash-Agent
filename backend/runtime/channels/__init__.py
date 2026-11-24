"""Channel 适配器（企微等）。"""

from runtime.channels.manager import ChannelManager  # noqa: F401
from runtime.channels.transports import (  # noqa: F401
    HttpOutbound,
    WeComBotTransport,
    is_official_gateway,
    wecom_bot_transport_factory,
)
from runtime.channels.runner_result import ChannelRunContext  # noqa: F401
from runtime.channels.wecom import (  # noqa: F401
    ApprovalRunnerCallback,
    ApprovalStore,
    DedupeStore,
    HandleResult,
    InboundMessage,
    WeComChannel,
    WeComConfig,
    WeComLongConnection,
    approval_notice,
    chunk_message,
    inbound_from_callback,
    is_write_task,
)

__all__ = [
    "ApprovalRunnerCallback",
    "ApprovalStore",
    "ChannelManager",
    "ChannelRunContext",
    "DedupeStore",
    "HandleResult",
    "HttpOutbound",
    "InboundMessage",
    "WeComBotTransport",
    "WeComChannel",
    "WeComConfig",
    "WeComLongConnection",
    "approval_notice",
    "chunk_message",
    "inbound_from_callback",
    "is_official_gateway",
    "is_write_task",
    "wecom_bot_transport_factory",
]
