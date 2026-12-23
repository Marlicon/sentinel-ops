"""同一会话的互斥执行锁（单进程）。

同一会话同时跑两轮、或一边运行一边批准，会让消息顺序、工件与 scope 互相覆盖。
这里用一把按 conversation_id 的进程内锁在入口显式拒绝并发；不把它当作跨实例
分布式锁——多 worker 部署需换 Redis/数据库租约，届时在文档里同步说明。
"""

from __future__ import annotations

from threading import Lock


class ConversationRunLock:
    def __init__(self) -> None:
        self._lock = Lock()
        self._active: dict[str, str] = {}

    def acquire(self, conversation_id: str, token: str) -> bool:
        """尝试占用会话；已被其他 token 占用时返回 False。"""
        with self._lock:
            current = self._active.get(conversation_id)
            if current is not None and current != token:
                return False
            self._active[conversation_id] = token
            return True

    def release(self, conversation_id: str, token: str) -> None:
        with self._lock:
            if self._active.get(conversation_id) == token:
                self._active.pop(conversation_id, None)

    def active(self, conversation_id: str) -> str | None:
        with self._lock:
            return self._active.get(conversation_id)

    def reset(self) -> None:
        with self._lock:
            self._active.clear()


run_lock = ConversationRunLock()
