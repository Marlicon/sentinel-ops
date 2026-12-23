"""SSE 活跃连接计数：单进程内限制并发长连接。"""

from __future__ import annotations

from threading import Lock

from app.config import settings

_LOCK = Lock()
_ACTIVE = 0


def try_acquire_stream() -> bool:
    global _ACTIVE
    limit = settings.sse_max_concurrent
    if limit <= 0:
        return True
    with _LOCK:
        if _ACTIVE >= limit:
            return False
        _ACTIVE += 1
        return True


def release_stream() -> None:
    global _ACTIVE
    with _LOCK:
        _ACTIVE = max(0, _ACTIVE - 1)


def active_streams() -> int:
    with _LOCK:
        return _ACTIVE


def reset_streams() -> None:
    global _ACTIVE
    with _LOCK:
        _ACTIVE = 0
