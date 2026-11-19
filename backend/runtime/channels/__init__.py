"""Channel 适配器（企微等）。"""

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
    "DedupeStore",
    "HandleResult",
    "InboundMessage",
    "WeComChannel",
    "WeComConfig",
    "WeComLongConnection",
    "chunk_message",
    "is_write_task",
]
