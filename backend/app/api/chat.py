"""会话 API（批次 1）：chat-first 工作台的后端入口。

- 会话 CRUD 与恢复：刷新页面后按 conversation_id 拉回消息流与工件卡；
- 发消息：SSE 推送 route / retrieval / tool / delta / artifact / interrupt / cancelled / done / error，
  每个事件带 message_id / seq，并先落 SQLite，断线后可按游标回放；
- HITL 真恢复：批准/拒绝后用同一 thread_id 恢复被 interrupt 挂起的图，
  冻结计划从持久化检查点读取（不依赖进程内缓存），写动作由编排层落台账且幂等；
- 服务端取消：取消是一次显式请求，落 `cancelling` → 图在边界停止 → 落 `cancelled`，
  断开 SSE 只停止读取，不等于取消。

会话 ID 同时作为 agent session_id；跨轮 scope 与 AgentState 由 RunStateStore 持久化。
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from contextvars import copy_context
from datetime import date
from queue import Queue
from threading import Thread
from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.agent.artifacts import build_artifacts
from app.agent.cancellation import registry
from app.agent.conversation import ConversationStore
from app.agent.run_lock import run_lock
from app.agent.run_state import run_state_store
from app.agent.runtime import run_task
from app.agent.session_registry import register as register_session
from app.api.envelope import envelope
from app.common.errors import ApiError, new_trace_id
from app.common.streams import release_stream, try_acquire_stream
from app.common.trace import get_trace_id
from app.common.trace_events import trace_event_payload
from app.domain.agent import AgentState, RunStatus
from app.report.cards import report_card_payload
from app.security.auth import current_enterprise_tenant, require_permission, resolve_actor
from app.security.input_guard import ensure_safe_input

router = APIRouter(prefix="/chat", tags=["chat"])
logger = logging.getLogger(__name__)

_STORE: ConversationStore | None = None

MESSAGE_STATUS = {
    RunStatus.AWAITING_APPROVAL: "awaiting_approval",
    RunStatus.FAILED: "failed",
    RunStatus.CLARIFY: "clarify",
    RunStatus.CANCELLED: "cancelled",
    RunStatus.REJECTED: "rejected",
}

TITLE_MAX_LENGTH = 60
_BUSY_MESSAGE_STATUSES = frozenset({"running", "cancelling", "awaiting_approval"})


def get_store() -> ConversationStore:
    """懒加载单例，避免导入路由时就创建数据库文件；测试可 set_store 覆盖。"""
    global _STORE
    if _STORE is None:
        _STORE = ConversationStore()
    return _STORE


def set_store(store: ConversationStore | None) -> None:
    global _STORE
    _STORE = store


class CreateConversationRequest(BaseModel):
    title: str = ""


class RenameConversationRequest(BaseModel):
    title: Any = None


class SendMessageRequest(BaseModel):
    text: str = Field(min_length=1, description="用户输入")
    conversation_id: str | None = None
    contract_no: str | None = Field(default=None, pattern=r"^CT-\d{5}$")
    business_date: date | None = None
    edit_message_id: str | None = None


class ResumeRequest(BaseModel):
    approved: bool
    note: str = ""
    actor: str = "operator"


def _title(text: str) -> str:
    flat = " ".join(text.split())
    return flat[:24] + ("…" if len(flat) > 24 else "")


def _normalize_title(raw: Any) -> str:
    """重命名标题校验：trim 后 1..60 字，不合法直接 400 INVALID_TITLE。"""
    title = raw.strip() if isinstance(raw, str) else ""
    if not title or len(title) > TITLE_MAX_LENGTH:
        raise ApiError(
            "INVALID_TITLE",
            f"会话标题需为 1–{TITLE_MAX_LENGTH} 个字符",
            status_code=400,
            layer="会话",
        )
    return title


def _require_conversation(store: ConversationStore, conversation_id: str) -> dict:
    conv = store.get_conversation(conversation_id, tenant=current_enterprise_tenant())
    if conv is None:
        raise ApiError("CONVERSATION_NOT_FOUND", "会话不存在", status_code=404, layer="会话")
    return conv


def _history(
    store: ConversationStore, conversation_id: str, *, before_seq: int | None = None
) -> list[dict]:
    """本轮之前「完整结束」的会话轮次，作为多轮上下文输入。

    只收成对的 user + assistant，且 assistant 必须为 done/clarify；失败、取消、
    执行中与待审批的消息不进入上下文，避免模型把旧错误或未获批草案当既定事实。
    """
    messages = [
        message
        for message in store.list_messages(conversation_id)
        if before_seq is None or message["seq"] < before_seq
    ]
    history: list[dict] = []
    pending_user: dict | None = None
    for message in messages:
        if message["role"] == "user":
            pending_user = message
            continue
        if message["role"] != "assistant":
            continue
        assistant_text = (message.get("content") or "").strip()
        if (
            pending_user is not None
            and message.get("status") in {"done", "clarify"}
            and assistant_text
            and (pending_user.get("content") or "").strip()
        ):
            history.append({"role": "user", "content": pending_user["content"]})
            history.append({"role": "assistant", "content": message["content"]})
        pending_user = None
    return history


def _pending_approval(store: ConversationStore, conversation_id: str) -> dict | None:
    return next(
        (
            message
            for message in reversed(store.list_messages(conversation_id))
            if message["role"] == "assistant" and message["status"] == "awaiting_approval"
        ),
        None,
    )


def _mark_orphaned_running(store: ConversationStore, conversation_id: str) -> None:
    """进程重启后不再有活跃执行信号的 running/cancelling 消息直接落终态。"""
    # 本进程仍有活跃执行锁时，消息刚落到 running 尚未注册取消信号是正常窗口；
    # 不能把它误判成重启遗留。真正的孤儿只可能出现在无锁进程里。
    if run_lock.active(conversation_id) is not None:
        return
    for message in store.list_messages(conversation_id):
        if message["role"] != "assistant" or message["status"] not in {"running", "cancelling"}:
            continue
        if registry.contains(message["message_id"]):
            continue
        store.update_message(message["message_id"], status="cancelled")
        if not store.has_event(message["message_id"], "cancelled"):
            store.append_event(
                conversation_id,
                message["message_id"],
                "cancelled",
                {"status": "cancelled", "stop_reason": "execution_not_active"},
            )
        if not store.has_event(message["message_id"], "done"):
            final = store.get_message(message["message_id"]) or message
            store.append_event(
                conversation_id,
                message["message_id"],
                "done",
                {"status": final["status"], "message": final},
            )


def _scope_update(payload: SendMessageRequest) -> dict[str, str | None]:
    updates: dict[str, str | None] = {}
    if "contract_no" in payload.model_fields_set:
        updates["contract_no"] = payload.contract_no
    if "business_date" in payload.model_fields_set:
        updates["business_date"] = (
            payload.business_date.isoformat() if payload.business_date else None
        )
    return updates


def _message_status(state: AgentState) -> str:
    return MESSAGE_STATUS.get(state.status, "done")


def _message_content(state: AgentState) -> str:
    if state.answer is not None:
        return state.answer.narrative or state.answer.headline
    if state.error:
        return str(state.error.get("reason") or "任务执行失败")
    return ""


def _trace_dicts(state: AgentState) -> list[dict[str, Any]]:
    return [event.model_dump(mode="json") for event in state.trace]


def _merge_trace(previous: list[dict], current: list[dict]) -> list[dict]:
    """审批恢复只应追加节点事件，不应把此前执行步骤抹掉。"""
    if not previous:
        return current
    if not current:
        return previous
    if len(current) >= len(previous):
        return current
    merged = [dict(item) for item in previous]
    seen = {(item.get("node"), item.get("layer"), item.get("summary")) for item in merged}
    for item in current:
        key = (item.get("node"), item.get("layer"), item.get("summary"))
        if key not in seen:
            merged.append(dict(item))
            seen.add(key)
    for index, item in enumerate(merged, 1):
        item["seq"] = index
    return merged


def _message_meta(
    state: AgentState,
    *,
    thread_id: str,
    turn: int,
    trace_override: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    answer = state.answer
    metrics = dict(answer.metrics) if answer else {}
    if metrics:
        metrics["total_tokens"] = int(metrics.get("prompt_tokens") or 0) + int(
            metrics.get("completion_tokens") or 0
        )
    trace = trace_override if trace_override is not None else _trace_dicts(state)
    case_id = answer.frozen_plan.case_id if answer and answer.frozen_plan else None
    return {
        "task_type": state.task_type.value if state.task_type else None,
        "run_status": state.status.value,
        "execution_mode": (answer.metrics.get("execution_mode") if answer else None),
        "trace_id": state.trace_id,
        "thread_id": thread_id,
        "turn": turn,
        "headline": answer.headline if answer else None,
        "pending_questions": answer.pending_questions if answer else [],
        "citations": answer.citations if answer else [],
        "evidence_citations": answer.evidence_citations if answer else [],
        "tool_trace_ids": answer.tool_trace_ids if answer else [],
        "contract_citations": answer.contract_citations if answer else [],
        "contract_ticket_refs": answer.contract_ticket_refs if answer else [],
        "pending_inputs": answer.pending_inputs if answer else [],
        "case_id": case_id,
        "diagnosis": (
            answer.diagnosis.model_dump(mode="json")
            if answer and answer.diagnosis is not None else None
        ),
        "sql_result_count": len(answer.sql_results) if answer else 0,
        "metrics": metrics,
        "trace": trace,
        "error": state.error,
    }


def _persist_assistant(
    store: ConversationStore,
    conversation_id: str,
    state: AgentState,
    *,
    thread_id: str,
    turn: int,
    message_id: str | None = None,
) -> tuple[dict, list[dict]]:
    """写入（或更新）assistant 消息并挂工件卡，返回 (message, artifacts)。"""
    content = _message_content(state)
    status = _message_status(state)
    existing = store.get_message(message_id) if message_id else None
    previous_meta = (existing or {}).get("meta") or {}
    current_trace = _trace_dicts(state)
    trace_override = None
    if existing and previous_meta.get("trace"):
        trace_override = _merge_trace(previous_meta["trace"], current_trace)
    meta = _message_meta(
        state,
        thread_id=thread_id,
        turn=turn,
        trace_override=trace_override,
    )
    if message_id:
        message = store.update_message(message_id, content=content, status=status, meta=meta) or {}
        cards = build_artifacts(state)
        artifacts = store.replace_artifacts(conversation_id, message["message_id"], cards)
    else:
        message = store.append_message(conversation_id, "assistant", content, status=status, meta=meta)
        artifacts = [
            store.append_artifact(
                conversation_id,
                message["message_id"],
                card["type"],
                card["title"],
                payload=card["payload"],
                evidence_refs=card["evidence_refs"],
            )
            for card in build_artifacts(state)
        ]
    return message, artifacts


def _prior_state(store: ConversationStore, conversation_id: str) -> AgentState | None:
    """读上一轮落库的 AgentState（单一来源：RunStateStore）。"""
    return run_state_store.load(conversation_id)


def _run_turn(
    store: ConversationStore,
    conversation_id: str,
    text: str,
    history: list[dict],
    cancel_event: Any = None,
    scope_update: dict[str, str | None] | None = None,
) -> tuple[AgentState, str, int]:
    """跑一轮：分配 turn/thread_id，注入历史与上一轮状态，返回 (state, thread_id, turn)。"""
    turn = store.next_turn(conversation_id)
    thread_id = store.get_conversation(conversation_id)["thread_id"]
    run_kwargs: dict[str, Any] = {}
    if scope_update:
        run_kwargs["scope_update"] = scope_update
    state = run_task(
        text,
        conversation_id,
        history=history,
        turn=turn,
        thread_id=thread_id,
        prior_state=_prior_state(store, conversation_id),
        cancel_event=cancel_event,
        **run_kwargs,
    )
    run_state_store.save(state)
    return state, thread_id, turn


def _resolve_ticket(plan_digest: str, *, approved: bool, actor: str, note: str) -> dict:
    """把审批结论落到整改台账，保证「同一草案只处理一次」。

    找不到草案时不静默放行：消息会显示已批准但实际没有提交写动作，
    这种不一致比直接报错更难排查。批准走 approve（已提交则返回 duplicate），
    拒绝走 reject（已拒绝则返回 duplicate），状态冲突显式 409。
    """
    from app.actions import store as action_store

    tenant = current_enterprise_tenant()
    item = next(
        (
            t for t in action_store.list_tickets(limit=500, tenant=tenant)
            if t["plan_digest"] == plan_digest
        ),
        None,
    )
    if item is None:
        raise ApiError(
            "TICKET_NOT_FOUND",
            "未找到与冻结计划对应的整改草案，无法保证写动作与审批一致",
            status_code=409,
            layer="治理",
        )
    if approved:
        return action_store.approve(
            item["ticket_id"],
            plan_digest=plan_digest,
            actor=actor,
            note=note,
            submit_fn=action_store.submit_local,
            trace_id=get_trace_id(),
            tenant=tenant,
        )
    if item["status"] == "REJECTED":
        return {**item, "duplicate": True}
    if item["status"] not in {"PENDING_APPROVAL", "APPROVED"}:
        raise ApiError(
            "TICKET_STATE_CONFLICT", "当前整改单状态不可拒绝", status_code=409, layer="治理"
        )
    return action_store.reject(
        item["ticket_id"], actor, note, trace_id=get_trace_id(), tenant=tenant
    )


# ---------- 会话 ----------


@router.post("/conversations")
def create_conversation(payload: CreateConversationRequest, request: Request) -> dict:
    store = get_store()
    conversation = store.create_conversation(
        payload.title, tenant=current_enterprise_tenant() or "platform"
    )
    if current_enterprise_tenant():
        register_session(conversation["conversation_id"], current_enterprise_tenant())
    return envelope(conversation, request)


@router.get("/conversations")
def list_conversations(
    request: Request,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    q: str = Query(default="", max_length=80),
) -> dict:
    """会话列表：租户内按最近更新倒序分页，q 同时匹配标题与消息内容。"""
    store = get_store()
    tenant = current_enterprise_tenant()
    query = q.strip() or None
    items = store.list_conversations(limit, tenant=tenant, offset=offset, query=query)
    total = store.count_conversations(tenant=tenant, query=query)
    return envelope(
        {
            "items": items,
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": offset + len(items) < total,
        },
        request,
    )


@router.patch("/conversations/{conversation_id}")
def rename_conversation(
    conversation_id: str, payload: RenameConversationRequest, request: Request
) -> dict:
    """重命名会话；不存在、已删除或跨租户统一按 404 处理。"""
    store = get_store()
    title = _normalize_title(payload.title)
    _require_conversation(store, conversation_id)
    updated = store.rename_conversation(
        conversation_id, title, tenant=current_enterprise_tenant()
    )
    if updated is None:
        raise ApiError("CONVERSATION_NOT_FOUND", "会话不存在", status_code=404, layer="会话")
    return envelope(updated, request)


@router.delete("/conversations/{conversation_id}")
def delete_conversation(conversation_id: str, request: Request) -> dict:
    """软删会话：与发送/恢复共用 run_lock；有活跃或待审批消息时拒绝。"""
    store = get_store()
    _require_conversation(store, conversation_id)
    # 先收口进程重启遗留的 running/cancelling（无活跃锁时），否则孤儿消息会永远 409；
    # 真有一轮在跑时 run_lock 被占用，此函数自行 no-op，随后 acquire 失败返回 409。
    _mark_orphaned_running(store, conversation_id)
    token = f"delete-{uuid.uuid4().hex}"
    if not run_lock.acquire(conversation_id, token):
        raise ApiError(
            "CONVERSATION_BUSY",
            "当前会话正在执行或恢复中，请先取消执行或等待完成后再删除。",
            retryable=True,
            status_code=409,
            layer="会话",
        )
    try:
        # 持锁后重新确认可见性：等待锁期间会话可能已被并发删除。
        _require_conversation(store, conversation_id)
        busy = next(
            (
                message
                for message in store.list_messages(conversation_id)
                if message["status"] in _BUSY_MESSAGE_STATUSES
            ),
            None,
        )
        if busy is not None:
            raise ApiError(
                "CONVERSATION_BUSY",
                "当前会话有正在执行或待审批的消息，请先取消执行或处理待审批草案后再删除。",
                retryable=False,
                status_code=409,
                layer="会话",
            )
        deleted = store.delete_conversation(
            conversation_id, tenant=current_enterprise_tenant()
        )
        if not deleted:
            raise ApiError("CONVERSATION_NOT_FOUND", "会话不存在", status_code=404, layer="会话")
    finally:
        run_lock.release(conversation_id, token)
    return envelope({"conversation_id": conversation_id, "deleted": True}, request)


@router.get("/conversations/{conversation_id}")
def get_conversation(conversation_id: str, request: Request) -> dict:
    store = get_store()
    conv = _require_conversation(store, conversation_id)
    _mark_orphaned_running(store, conversation_id)
    persisted_state = run_state_store.get_snapshot(conversation_id) or {}
    current_scope = persisted_state.get("current_scope", {})
    return envelope({
        "conversation": conv,
        "messages": store.list_messages(conversation_id),
        "artifacts": store.list_artifacts(conversation_id),
        "current_scope": {
            key: current_scope[key]
            for key in ("contract_no", "business_date")
            if isinstance(current_scope, dict) and isinstance(current_scope.get(key), str)
        },
    }, request)


@router.get("/conversations/{conversation_id}/events")
def replay_conversation_events(
    conversation_id: str,
    request: Request,
    message_id: str,
    after_seq: int = Query(default=0, ge=0),
) -> dict:
    """Return persisted events after a per-message cursor for stream recovery."""
    store = get_store()
    _require_conversation(store, conversation_id)
    message = store.get_message(message_id)
    if message is None or message["conversation_id"] != conversation_id:
        raise ApiError("MESSAGE_NOT_FOUND", "消息不存在", status_code=404, layer="会话")

    _mark_orphaned_running(store, conversation_id)
    message = store.get_message(message_id) or message

    if message["status"] not in {"running", "cancelling"} and not store.has_event(message_id, "done"):
        if message["status"] == "cancelled" and not store.has_event(message_id, "cancelled"):
            store.append_event(
                conversation_id,
                message_id,
                "cancelled",
                {"status": "cancelled", "stop_reason": "cancelled"},
            )
        if message["status"] == "failed" and not store.has_event(message_id, "error"):
            store.append_event(
                conversation_id,
                message_id,
                "error",
                {"message": "任务执行失败，请查看服务日志。"},
            )
        message = store.get_message(message_id) or message
        store.append_event(
            conversation_id,
            message_id,
            "done",
            {"status": message["status"], "message": message},
        )

    events = store.list_events(conversation_id, message_id, after_seq=after_seq)
    message = store.get_message(message_id) or message
    return envelope({
        "events": events,
        "last_seq": events[-1]["payload"]["seq"] if events else after_seq,
        "active": registry.contains(message_id),
        "terminal": message["status"] not in {"running", "cancelling"},
        "message": message,
    }, request)


# ---------- 发消息 ----------


@router.post("/messages")
def send_message(payload: SendMessageRequest, request: Request) -> dict:
    """同步发一条消息：落用户消息 → 跑一轮 → 落 assistant 消息与工件卡。"""
    ensure_safe_input(payload.text)
    store = get_store()
    if payload.conversation_id:
        _require_conversation(store, payload.conversation_id)
        conversation_id = payload.conversation_id
    else:
        created = store.create_conversation(
            _title(payload.text), tenant=current_enterprise_tenant() or "platform"
        )
        conversation_id = created["conversation_id"]
        if current_enterprise_tenant():
            register_session(conversation_id, current_enterprise_tenant())

    _mark_orphaned_running(store, conversation_id)
    token = f"send-{uuid.uuid4().hex}"
    if not run_lock.acquire(conversation_id, token):
        raise ApiError(
            "TURN_IN_PROGRESS", "当前会话已有一轮正在执行，请等待完成或先取消。",
            retryable=True, status_code=409, layer="会话",
        )
    try:
        if _pending_approval(store, conversation_id) is not None:
            raise ApiError(
                "APPROVAL_PENDING", "当前会话有待审批草案，请先批准或拒绝后再继续提问。",
                retryable=False, status_code=409, layer="治理",
            )
        # 历史必须在写入本轮用户消息之前取，否则当前问题会重复进上下文
        history = _history(store, conversation_id)
        store.append_message(conversation_id, "user", payload.text)
        # 先落 running 占位消息：取消接口要在本轮跑起来之前就能定位到它
        pending = store.append_message(conversation_id, "assistant", "", status="running")
        cancel_event = registry.register(pending["message_id"])
        try:
            state, thread_id, turn = _run_turn(
                store,
                conversation_id,
                payload.text,
                history,
                cancel_event=cancel_event,
                scope_update=_scope_update(payload),
            )
            message, artifacts = _persist_assistant(
                store,
                conversation_id,
                state,
                thread_id=thread_id,
                turn=turn,
                message_id=pending["message_id"],
            )
        except Exception:
            # 占位消息不能停在 running：否则前端和取消接口都会把它当成仍在执行
            store.update_message(
                pending["message_id"], status="failed", content="任务执行失败，请查看服务日志。"
            )
            raise
        finally:
            registry.release(pending["message_id"])
    finally:
        run_lock.release(conversation_id, token)
    return envelope({
        "conversation_id": conversation_id,
        "message": message,
        "artifacts": artifacts,
        "awaiting_approval": state.status == RunStatus.AWAITING_APPROVAL,
        "cancelled": state.status == RunStatus.CANCELLED,
    }, request)


@router.post("/messages/stream")
def stream_message(payload: SendMessageRequest, request: Request) -> StreamingResponse:
    """SSE 流式发消息。

    事件：message（assistant 消息已创建）/ step（逐层 trace）/ artifact（工件卡）/
    interrupt（等待人工批准）/ done / error。每个事件带 message_id，前端按消息归并。
    """
    ensure_safe_input(payload.text)
    store = get_store()
    conversation_id = payload.conversation_id
    if conversation_id:
        _require_conversation(store, conversation_id)

    # 先占流式并发额度，再创建会话/消息；否则流控拒绝会留下 running 占位。
    if not try_acquire_stream():
        raise ApiError(
            "STREAM_LIMIT", "当前流式会话并发已满，请稍后重试",
            retryable=True, status_code=429, layer="interface",
        )
    lock_token = f"stream-{uuid.uuid4().hex}"
    lock_owned = False
    message_id: str | None = None
    events: Queue[tuple[str, dict]] = Queue()
    try:
        if not conversation_id:
            created = store.create_conversation(
                _title(payload.text), tenant=current_enterprise_tenant() or "platform"
            )
            conversation_id = created["conversation_id"]
            if current_enterprise_tenant():
                register_session(conversation_id, current_enterprise_tenant())

        # 无锁时先收口重启遗留的 running；有活跃锁时该函数自行 no-op，避免误伤。
        _mark_orphaned_running(store, conversation_id)
        if not run_lock.acquire(conversation_id, lock_token):
            raise ApiError(
                "TURN_IN_PROGRESS", "当前会话已有一轮正在执行，请等待完成或先取消。",
                retryable=True, status_code=409, layer="会话",
            )
        lock_owned = True
        if _pending_approval(store, conversation_id) is not None:
            raise ApiError(
                "APPROVAL_PENDING", "当前会话有待审批草案，请先批准或拒绝后再继续提问。",
                retryable=False, status_code=409, layer="治理",
            )

        if payload.edit_message_id:
            existing = next(
                (
                    message for message in store.list_messages(conversation_id)
                    if message["message_id"] == payload.edit_message_id
                ),
                None,
            )
            if existing is None or existing["role"] != "user":
                raise ApiError("MESSAGE_NOT_EDITABLE", "只能编辑本会话中的用户消息", status_code=409, layer="会话")
            history = _history(store, conversation_id, before_seq=existing["seq"])
            replaced = store.replace_latest_turn(
                conversation_id, payload.edit_message_id, payload.text
            )
            if replaced is None:
                raise ApiError(
                    "MESSAGE_NOT_EDITABLE",
                    "只能编辑最近一轮已结束的对话，待审批或执行中的消息不可编辑",
                    status_code=409,
                    layer="会话",
                )
            _, pending = replaced
        else:
            history = _history(store, conversation_id)
            store.append_message(conversation_id, "user", payload.text)
            pending = store.append_message(conversation_id, "assistant", "", status="running")
        message_id = pending["message_id"]
        # 注册早于流开始，保证客户端收到 message 事件后立刻取消也能命中
        cancel_event = registry.register(message_id)
        trace_id = getattr(request.state, "trace_id", None) or new_trace_id()
    except Exception:
        if message_id:
            registry.release(message_id)
        if lock_owned:
            run_lock.release(conversation_id, lock_token)
        release_stream()
        raise

    def emit(name: str, data: dict) -> dict:
        event = store.append_event(conversation_id, message_id, name, data)
        events.put((name, event["payload"]))
        return event["payload"]

    def frame(name: str, data: dict) -> str:
        return f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"

    def execute() -> None:
        delta_buffer: list[str] = []
        buffered_chars = 0
        last_delta_at = time.monotonic()
        emitted_delta = False

        def flush_delta() -> None:
            nonlocal buffered_chars, last_delta_at, emitted_delta
            if not delta_buffer:
                return
            emit("delta", {"text": "".join(delta_buffer)})
            delta_buffer.clear()
            buffered_chars = 0
            last_delta_at = time.monotonic()
            emitted_delta = True

        def on_delta(value: str) -> None:
            nonlocal buffered_chars
            delta_buffer.append(value)
            buffered_chars += len(value)
            if (
                not emitted_delta
                or buffered_chars >= 32
                or time.monotonic() - last_delta_at >= 0.1
            ):
                flush_delta()

        try:
            turn = store.next_turn(conversation_id)
            thread_id = store.get_conversation(conversation_id)["thread_id"]

            def on_trace(event: Any) -> None:
                trace_data = trace_event_payload(event)
                emit("step", trace_data)
                node = str(trace_data["node"]).lower()
                layer = str(trace_data["layer"])
                detail = trace_data["detail"] if isinstance(trace_data["detail"], dict) else {}
                tool_name = str(detail.get("name") or "")
                if node == "router" or layer == "路由":
                    emit("route", trace_data)
                if "检索" in layer or tool_name.startswith(("search_", "fetch_")):
                    emit("retrieval", trace_data)
                if layer == "工具" or tool_name:
                    emit("tool", trace_data)

            run_kwargs: dict[str, Any] = {}
            scope_update = _scope_update(payload)
            if scope_update:
                run_kwargs["scope_update"] = scope_update
            prior_state = _prior_state(store, conversation_id)
            if payload.edit_message_id and prior_state is not None:
                prior_state = prior_state.model_copy(
                    update={"answer": None, "confirmed_conclusions": []}
                )
            state = run_task(
                payload.text,
                conversation_id,
                on_trace=on_trace,
                on_delta=on_delta,
                history=history,
                turn=turn,
                thread_id=thread_id,
                prior_state=prior_state,
                cancel_event=cancel_event,
                **run_kwargs,
            )
            flush_delta()
            run_state_store.save(state)
            message, artifacts = _persist_assistant(
                store, conversation_id, state, thread_id=thread_id, turn=turn, message_id=message_id
            )
            for artifact in artifacts:
                emit("artifact", {"artifact": artifact})
            if state.status == RunStatus.CANCELLED:
                emit("cancelled", {
                    "status": "cancelled",
                    "stop_reason": (state.answer.metrics.get("stop_reason") if state.answer else None)
                    or "cancelled",
                })
            if state.status == RunStatus.AWAITING_APPROVAL:
                emit("interrupt", {
                    "question": "是否批准按冻结计划提交整改工单？",
                    "plan": state.answer.frozen_plan.model_dump() if state.answer and state.answer.frozen_plan else None,
                    "resume_endpoint": f"/api/v1/chat/conversations/{conversation_id}/resume",
                })
            if state.status == RunStatus.FAILED:
                emit("error", {
                    "message": (state.error or {}).get("reason", "任务执行失败"),
                    "trace_id": trace_id,
                })
            emit("done", {
                "status": message.get("status"),
                "message": message,
            })
        except ApiError as exc:
            logger.warning("Streaming chat rejected (reason=%s, trace_id=%s)", exc.reason, trace_id)
            flush_delta()
            try:
                failed_message = store.update_message(
                    message_id, status="failed", content=exc.message
                )
            except Exception:
                logger.exception("标记消息失败状态时出错 message_id=%s", message_id)
                failed_message = None
            emit("error", {
                "reason": exc.reason,
                "message": exc.message,
                "retryable": exc.retryable,
                "trace_id": trace_id,
            })
            if failed_message is not None:
                emit("done", {"status": "failed", "message": failed_message})
        except Exception:
            logger.exception("Streaming chat failed (trace_id=%s)", trace_id)
            flush_delta()
            try:
                failed_message = store.update_message(
                    message_id, status="failed", content="任务执行失败，请查看服务日志。"
                )
            except Exception:
                logger.exception("标记消息失败状态时出错 message_id=%s", message_id)
                failed_message = None
            emit("error", {
                "message": "任务执行失败，请查看服务日志。",
                "trace_id": trace_id,
            })
            if failed_message is not None:
                emit("done", {"status": "failed", "message": failed_message})
        finally:
            registry.release(message_id)
            run_lock.release(conversation_id, lock_token)
            events.put(("end", {}))

    def generate():
        worker: Thread | None = None
        try:
            initial = store.append_event(
                conversation_id,
                message_id,
                "message",
                {"status": "running"},
            )
            worker = Thread(target=copy_context().run, args=(execute,), daemon=True)
            worker.start()
            yield frame("message", initial["payload"])
            while True:
                name, data = events.get()
                if name == "end":
                    return
                yield frame(name, data)
        finally:
            release_stream()
            # worker 未启动时（首帧前异常）由生成器兜底释放锁和取消登记；
            # worker 已启动时由 execute 的 finally 负责，避免断开连接后锁提前释放。
            if worker is None:
                registry.release(message_id)
                run_lock.release(conversation_id, lock_token)

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "X-Trace-Id": trace_id},
    )


# ---------- 取消 ----------


@router.post("/conversations/{conversation_id}/cancel")
def cancel_conversation(conversation_id: str, request: Request) -> dict:
    """显式取消当前这一轮执行。

    只中断浏览器读取会让服务端继续跑完并写入结论，所以取消必须是独立请求：
    先把消息状态落成 `cancelling`，再置位信号；图在节点/工具边界停止后落 `cancelled`。
    """
    store = get_store()
    _require_conversation(store, conversation_id)
    running = next(
        (
            m for m in reversed(store.list_messages(conversation_id))
            if m["role"] == "assistant" and m["status"] in {"running", "cancelling"}
        ),
        None,
    )
    if running is None:
        raise ApiError(
            "NO_RUNNING_TURN", "当前会话没有正在执行的一轮", status_code=409, layer="会话"
        )
    message_id = running["message_id"]
    signalled = registry.request(message_id)
    if not signalled:
        # 进程内没有这次执行的信号（服务重启后残留的 running）：直接落终态，避免永久卡在 cancelling
        store.update_message(message_id, status="cancelled")
        return envelope({
            "conversation_id": conversation_id,
            "message_id": message_id,
            "status": "cancelled",
            "signalled": False,
        }, request)
    store.update_message(message_id, status="cancelling")
    return envelope({
        "conversation_id": conversation_id,
        "message_id": message_id,
        "status": "cancelling",
        "signalled": True,
    }, request)


# ---------- HITL 恢复 ----------


@router.post("/conversations/{conversation_id}/resume")
def resume_conversation(conversation_id: str, payload: ResumeRequest, request: Request) -> dict:
    """串行化审批恢复：同一会话正在跑或另一个审批在恢复时显式 409。"""
    token = f"resume-{uuid.uuid4().hex}"
    if not run_lock.acquire(conversation_id, token):
        raise ApiError(
            "TURN_IN_PROGRESS", "当前会话已有一轮正在执行，请等待完成后再处理审批。",
            retryable=True, status_code=409, layer="会话",
        )
    try:
        return _resume_conversation_locked(conversation_id, payload, request)
    finally:
        run_lock.release(conversation_id, token)


def _resume_conversation_locked(
    conversation_id: str, payload: ResumeRequest, request: Request
) -> dict:
    """批准/拒绝后恢复被 interrupt 挂起的同一线程，图从 approval 继续到 finalize。

    冻结计划从持久化 checkpoint 读取：服务重启后进程内状态已空，
    只有 checkpoint 里的计划才能与台账 digest 对上。
    """
    from app.agent.agentic_graph import load_thread_plan, resume_agentic_task

    require_permission(request, "approve")
    store = get_store()
    conv = _require_conversation(store, conversation_id)
    _mark_orphaned_running(store, conversation_id)
    messages = store.list_messages(conversation_id)
    pending = next(
        (m for m in reversed(messages) if m["role"] == "assistant" and m["status"] == "awaiting_approval"),
        None,
    )
    if pending is None:
        raise ApiError(
            "NO_PENDING_APPROVAL", "当前会话没有待批准的中断", status_code=409, layer="治理"
        )
    prior_state = _prior_state(store, conversation_id)

    meta = pending.get("meta") or {}
    thread_id = meta.get("thread_id") or conv["thread_id"]
    turn = int(meta.get("turn") or conv["turn"] or 0)
    plan = load_thread_plan(thread_id)
    if plan is None:
        # 兜底：确定性路径没有 LangGraph 线程快照，用会话状态表里落库的计划
        prior = _prior_state(store, conversation_id)
        plan = prior.answer.frozen_plan if prior and prior.answer else None
    if plan is None:
        raise ApiError(
            "PLAN_NOT_FOUND",
            "持久化检查点中找不到该轮冻结计划，请重新发起本次整改",
            status_code=409,
            layer="治理",
        )

    # 台账先落，再恢复图：_resolve_ticket 找不到草案会报 TICKET_NOT_FOUND；
    # store.approve 在调用 submit_fn 之前完成 plan_digest 与状态校验，校验失败无写副作用。
    # 若写动作已执行但图恢复失败，必须把消息落为失败终态（见下方 except），不能停在 awaiting_approval。
    actor = resolve_actor(request, payload.actor)
    ticket = _resolve_ticket(
        plan.digest, approved=payload.approved, actor=actor, note=payload.note,
    )

    user_text = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
    try:
        resumed = resume_agentic_task(
            conversation_id,
            {"approved": payload.approved, "note": payload.note, "actor": actor},
            thread_id=thread_id,
            turn_id=turn,
            user_text=user_text,
        )
    except Exception as exc:
        logger.exception(
            "Approval resume failed after ticket handling (conversation=%s, ticket=%s)",
            conversation_id, ticket.get("ticket_id"),
        )
        note = (
            f"整改台账已处理（{ticket.get('ticket_id')}，状态 {ticket.get('status')}），"
            f"但审批后的会话恢复失败：{type(exc).__name__}。请刷新会话查看台账状态。"
        )
        failed_meta = {
            **(pending.get("meta") or {}),
            "resume_error": str(exc)[:300],
            "ticket_id": ticket.get("ticket_id"),
            "ticket_status": ticket.get("status"),
        }
        failed_message = store.update_message(
            pending["message_id"], status="failed", content=note, meta=failed_meta
        )
        store.append_event(
            conversation_id,
            pending["message_id"],
            "error",
            {"reason": "APPROVAL_RESUME_FAILED", "message": note},
        )
        if failed_message is not None:
            store.append_event(
                conversation_id,
                pending["message_id"],
                "done",
                {"status": "failed", "message": failed_message},
            )
        raise ApiError(
            "APPROVAL_RESUME_FAILED",
            note,
            status_code=500,
            layer="治理",
        ) from exc
    conclusions = list(prior_state.confirmed_conclusions) if prior_state else []
    if payload.approved:
        conclusion = f"{plan.root_cause_label}（{plan.case_id}）已批准整改"
        if conclusion not in conclusions:
            conclusions.append(conclusion)
        conclusions = conclusions[-8:]
    resumed.confirmed_conclusions = conclusions
    run_state_store.save(resumed)
    message, artifacts = _persist_assistant(
        store,
        conversation_id,
        resumed,
        thread_id=thread_id,
        turn=turn,
        message_id=pending["message_id"],
    )
    # 原等待审批轮的 done 事件里 message.status 仍是 awaiting_approval；
    # 追加一条最终 done，使 /events 重放最后看到的是已批准/已拒绝终态。
    store.append_event(
        conversation_id,
        pending["message_id"],
        "done",
        {"status": message.get("status"), "message": message},
    )
    return envelope({
        "conversation_id": conversation_id,
        "message": message,
        "artifacts": artifacts,
        "ticket": ticket,
        "approved": payload.approved,
    }, request)


# ---------- 会话内生成报告（批次三 T019） ----------


class ConversationReportRequest(BaseModel):
    template_id: str = Field(default="monthly_service")
    period_start: str | None = None
    period_end: str | None = None
    case_id: str | None = None
    contract_no: str | None = None
    unavailable_minutes: dict[str, int] | None = None
    generated_by: str = "chat"


@router.post("/conversations/{conversation_id}/reports")
def create_conversation_report(
    conversation_id: str, body: ConversationReportRequest, request: Request
) -> dict:
    """在会话里生成一份报告并落一张 report 工件卡。

    报告正文与证据附录仍以 /reports 为准；这里只负责把「谁在哪个会话里、
    凭哪个快照指纹生成的」串起来，方便刷新页面后回溯。
    """
    from app.report import service as report_service

    store = get_store()
    conv = _require_conversation(store, conversation_id)
    trace_id = getattr(request.state, "trace_id", None) or new_trace_id()
    doc = report_service.create_report(
        template_id=body.template_id,
        period_start=body.period_start,
        period_end=body.period_end,
        case_id=body.case_id,
        contract_no=body.contract_no,
        unavailable_minutes=body.unavailable_minutes,
        session_id=conv.get("session_id") or conversation_id,
        trace_id=trace_id,
        generated_by=body.generated_by,
    )
    payload = report_card_payload(doc)
    message = store.append_message(
        conversation_id,
        "assistant",
        f"已生成《{doc.title}》，报告号 {doc.report_id}，"
        f"引用覆盖率 {doc.citation_coverage:.0%}。",
        meta={
            "kind": "report",
            "report_id": doc.report_id,
            "snapshot_digest": doc.snapshot_digest,
            "trace_id": trace_id,
        },
    )
    artifact = store.append_artifact(
        conversation_id,
        message["message_id"],
        "report",
        title=doc.title,
        payload=payload,
        evidence_refs=doc.cited_refs()[:20],
    )
    return envelope({
        "conversation_id": conversation_id,
        "message": message,
        "artifact": artifact,
        "report": payload,
    }, request)
