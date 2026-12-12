"""登录失败限流（SEC-006，需求 §7.3「公开、限流」）。

单 Console 进程模型（需求 §8.1 单写入者），使用进程内滑动窗口即可；
多进程/多实例部署需替换为共享存储实现（见 README 遗留项）。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field


@dataclass(slots=True)
class LoginRateLimiter:
    window_seconds: int = 300
    max_failures: int = 5
    _failures: dict[str, list[float]] = field(default_factory=dict)

    def _key(self, username: str, ip: str) -> str:
        return f"{username.strip().lower()}|{ip}"

    def _prune(self, key: str, now: float) -> list[float]:
        cutoff = now - self.window_seconds
        entries = [ts for ts in self._failures.get(key, []) if ts > cutoff]
        if entries:
            self._failures[key] = entries
        else:
            self._failures.pop(key, None)
        return entries

    def is_blocked(self, username: str, ip: str, *, now: float | None = None) -> bool:
        current = now if now is not None else time.monotonic()
        return len(self._prune(self._key(username, ip), current)) >= self.max_failures

    def retry_after(self, username: str, ip: str, *, now: float | None = None) -> int:
        current = now if now is not None else time.monotonic()
        entries = self._prune(self._key(username, ip), current)
        if len(entries) < self.max_failures:
            return 0
        return max(1, int(self.window_seconds - (current - min(entries))))

    def record_failure(self, username: str, ip: str, *, now: float | None = None) -> None:
        current = now if now is not None else time.monotonic()
        key = self._key(username, ip)
        self._prune(key, current)
        self._failures.setdefault(key, []).append(current)

    def reset(self, username: str, ip: str) -> None:
        self._failures.pop(self._key(username, ip), None)

    def clear(self) -> None:
        self._failures.clear()
