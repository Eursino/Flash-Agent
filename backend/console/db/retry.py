"""有界重试（v1.1 设计 §5.2：PG ``40001`` / ``40P01``）。

为什么需要它：SQLite 靠进程内写闸串行化，PG 靠 MVCC —— 并发写同一行时服务器可能返回
``40001 serialization_failure`` 或 ``40P01 deadlock_detected``。这两类是**瞬时**冲突，
有界重试（指数退避）能把「偶发 503」消化在服务端；其它错误（磁盘满、连接数耗尽、
唯一约束）绝不重试。

调用纪律：只对**幂等语句**使用（``INSERT ... ON CONFLICT``、纯读、按幂等键的 UPDATE）。
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any, TypeVar

from console.db.dialect import get_profile

logger = logging.getLogger("flashagent.console.db.retry")

T = TypeVar("T")

#: 重试上限（含首次尝试）与退避参数（设计 §5.2 上限 3 次）。
DEFAULT_ATTEMPTS = 3
DEFAULT_BASE_DELAY = 0.05
DEFAULT_MAX_DELAY = 0.5

__all__ = ["run_with_retry", "DEFAULT_ATTEMPTS"]


def run_with_retry(
    target: Any,
    operation: Callable[[], T],
    *,
    attempts: int = DEFAULT_ATTEMPTS,
    base_delay: float = DEFAULT_BASE_DELAY,
    max_delay: float = DEFAULT_MAX_DELAY,
    sleep: Callable[[float], None] = time.sleep,
) -> T:
    """执行 ``operation``；仅当方言判定「可重试」时退避重试，最多 ``attempts`` 次。

    ``target`` 是 URL / Engine / Connection / Session（用于取方言 profile）；
    不可重试的异常**原样抛出**，最后一次可重试异常也原样抛出（由 API 层映射 503）。
    """
    if attempts < 1:
        raise ValueError("attempts 必须 >= 1")
    profile = get_profile(target)
    delay = base_delay
    last_error: BaseException | None = None
    for attempt in range(1, attempts + 1):
        try:
            return operation()
        except BaseException as exc:  # noqa: BLE001 - 是否重试由 profile 判定
            if not profile.is_retryable(exc):
                raise
            last_error = exc
            if attempt >= attempts:
                logger.error(
                    "db retry exhausted attempts=%s error=%s", attempts, type(exc).__name__
                )
                raise
            logger.warning(
                "db retry attempt=%s/%s error=%s backoff=%.3fs",
                attempt,
                attempts,
                type(exc).__name__,
                delay,
            )
            sleep(delay)
            delay = min(max_delay, max(delay * 2, base_delay))
    raise AssertionError("unreachable")  # pragma: no cover
