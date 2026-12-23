"""服务端取消契约（批次一可靠性收口）。

浏览器断开 SSE 只是停止读取，本轮执行仍在服务端跑完——这不叫取消。
真正的取消必须是一条显式的服务端请求：API 把消息状态落成 `cancelling`
并置位取消信号，图在节点边界、工具调用边界协作检查信号后停止，
最终以 `cancelled` 落库，前端可以再次读到确定状态。

信号按「一次执行」注册（run_id = assistant message_id），而不是按会话：
同一会话可能存在被中断挂起的历史轮次，取消只应作用于当前这一轮正在跑的执行。
"""

from __future__ import annotations

from threading import Event, Lock


class TaskCancelled(RuntimeError):
    """图在安全边界发现取消信号后抛出，由入口捕获并转成 cancelled 状态。"""

    def __init__(self, node: str = "") -> None:
        self.node = node
        super().__init__(f"任务在节点 {node or '-'} 被取消")


class CancelRegistry:
    """进程内取消信号表。信号只增不减，执行结束后由入口释放。

    多 worker 部署时应换成外部信号（Redis / 数据库标志位）；
    当前单进程 uvicorn 与既有单连接 SQLite 策略一致，写在文档里而不是假装已支持。
    """

    def __init__(self) -> None:
        self._events: dict[str, Event] = {}
        self._lock = Lock()

    def register(self, run_id: str) -> Event:
        with self._lock:
            event = self._events.get(run_id)
            if event is None:
                event = Event()
                self._events[run_id] = event
            return event

    def request(self, run_id: str) -> bool:
        """置位取消信号；返回该执行是否仍在登记表中。"""
        with self._lock:
            event = self._events.get(run_id)
        if event is None:
            return False
        event.set()
        return True

    def is_cancelled(self, run_id: str) -> bool:
        with self._lock:
            event = self._events.get(run_id)
        return bool(event and event.is_set())

    def contains(self, run_id: str) -> bool:
        with self._lock:
            return run_id in self._events

    def release(self, run_id: str) -> None:
        with self._lock:
            self._events.pop(run_id, None)


registry = CancelRegistry()
