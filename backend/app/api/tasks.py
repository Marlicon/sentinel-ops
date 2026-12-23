"""任务 API：统一入口（同步 + SSE 流式）、trace 回放、状态恢复。"""

from __future__ import annotations

import json
import logging
from contextvars import copy_context
from queue import Queue
from threading import Thread

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.agent.run_state import run_state_store
from app.agent.runtime import run_task
from app.agent.session_registry import can_access, register
from app.api.envelope import envelope
from app.common.errors import ApiError, new_trace_id
from app.common.streams import release_stream, try_acquire_stream
from app.common.trace_events import trace_event_payload
from app.domain.agent import AgentState, RunStatus
from app.security.auth import current_enterprise_tenant
from app.security.input_guard import ensure_safe_input

router = APIRouter(prefix="/tasks", tags=["tasks"])
logger = logging.getLogger(__name__)


class TaskRequest(BaseModel):
    text: str = Field(min_length=1, description="用户运营请求")
    session_id: str | None = None


def _serialize(state) -> dict:
    return json.loads(state.model_dump_json())


@router.post("")
def execute_task(payload: TaskRequest, request: Request) -> dict:
    """同步执行一张状态图，返回完整 state（含 answer / trace / frozen_plan）。"""
    _require_session(payload.session_id)
    ensure_safe_input(payload.text)
    state = run_task(payload.text, payload.session_id)
    if current_enterprise_tenant():
        register(state.session_id, current_enterprise_tenant())
    return envelope(_serialize(state), request)


@router.post("/stream")
def stream_task(payload: TaskRequest, request: Request) -> StreamingResponse:
    """SSE 流式：节点执行期间推送 trace 事件，最后推 done 事件。"""
    _require_session(payload.session_id)
    ensure_safe_input(payload.text)
    if not try_acquire_stream():
        raise ApiError(
            "STREAM_LIMIT", "当前流式任务并发已满，请稍后重试",
            retryable=True, status_code=429, layer="interface",
        )
    trace_id = getattr(request.state, "trace_id", None) or new_trace_id()
    messages: Queue[tuple[str, object]] = Queue()
    tenant = current_enterprise_tenant()

    def generate():
        try:
            def execute() -> None:
                try:
                    state = run_task(
                        payload.text,
                        payload.session_id,
                        on_trace=lambda event: messages.put(("step", event)),
                    )
                    if tenant:
                        register(state.session_id, tenant)
                    if state.status == RunStatus.FAILED:
                        messages.put(("error", {
                            "message": (state.error or {}).get("reason", "任务执行失败"),
                            "trace_id": trace_id,
                        }))
                    messages.put(("done", state))
                except Exception:
                    logger.exception("Streaming task failed (trace_id=%s)", trace_id)
                    messages.put(("error", {
                        "message": "任务执行失败，请查看服务日志。",
                        "trace_id": trace_id,
                    }))
                finally:
                    messages.put(("end", None))

            worker = Thread(target=copy_context().run, args=(execute,), daemon=True)
            worker.start()
            while True:
                event_name, payload_value = messages.get()
                if event_name == "step":
                    event = payload_value
                    # run_task 的 on_trace 在生产图里是 dict，测试也可注入 TraceEvent；
                    # 统一转换，不能把生产契约当测试类型来 assert。
                    data = trace_event_payload(event)
                    seq = getattr(event, "seq", None)
                    if seq is not None:
                        data = {"seq": seq, **data}
                    yield f"event: step\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
                elif event_name == "error":
                    yield f"event: error\ndata: {json.dumps(payload_value, ensure_ascii=False)}\n\n"
                elif event_name == "done":
                    state = payload_value
                    assert isinstance(state, AgentState)
                    answer = state.answer.model_dump() if state.answer else None
                    data = {
                        "session_id": state.session_id,
                        "trace_id": trace_id,
                        "status": state.status.value,
                        "answer": answer,
                    }
                    yield f"event: done\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
                elif event_name == "end":
                    return
        finally:
            release_stream()

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "X-Trace-Id": trace_id},
    )


@router.get("/sessions/{session_id}/trace")
def get_trace(session_id: str, request: Request) -> dict:
    """回放任意一次会话的逐层 trace（L1 §4.7 回放必须能定位到层）。"""
    _require_session(session_id)
    state = run_state_store.load(session_id)
    if state is None:
        return envelope({"session_id": session_id, "events": [], "found": False}, request)
    events = [json.loads(e.model_dump_json()) for e in state.trace]
    return envelope({"session_id": session_id, "events": events, "found": True}, request)


@router.get("/sessions/{session_id}/state")
def get_state(session_id: str, request: Request) -> dict:
    """读取会话记忆（跨轮已确认结论/排除维度/scope），供中断恢复与多轮状态演示。"""
    _require_session(session_id)
    snapshot = run_state_store.get_snapshot(session_id)
    return envelope(snapshot or {"session_id": session_id, "found": False}, request)


def _require_session(session_id: str | None) -> None:
    if session_id and not can_access(session_id, current_enterprise_tenant()):
        raise ApiError("SESSION_NOT_FOUND", "会话不存在", status_code=404, layer="会话")
