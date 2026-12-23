"""LangGraph 唯一在线 Agent 任务图：模型在环的 knowledge/query/diagnose/compose 编排。

entry → Router(LLM) → knowledge/query/diagnose 统一 agent loop 节点
                    → compose（模型出 DAG，每步 tool+args，拓扑执行）
                    → diagnose 草案 → interrupt 人工批准 → finalize

职责划分：
- LangGraph 负责流程、条件边、checkpoint 与 interrupt 恢复；
- agent loop（app.agent.loop）负责模型与工具的多轮推理；
- 写动作只在 interrupt 恢复后由编排层执行，模型不可触达。
- 无模型密钥时入口 ``app.agent.runtime.run_task`` 直接报 ``LLM_NOT_CONFIGURED``，
  不存在确定性兜底图；图内模型调用失败直接落 failed，不静默换路径。
- 自然语言 action 不再作为路由目标；整改动作走已有 ``/api/v1/actions/*``。
"""

from __future__ import annotations

import json
import operator
import re
import sqlite3
import time
from calendar import monthrange
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, TypedDict

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, StateGraph
from langgraph.types import Command, interrupt

from app.agent.cancellation import TaskCancelled
from app.agent.citations import build_evidence_citations, citation_refs
from app.agent.context_builder import build_context, merge_scope
from app.agent.loop import run_agent_loop
from app.agent.task_specs import (
    COMPOSE_SYSTEM,
    TASK_SPECS,
    build_system_prompt,
    resolve_active_tools,
)
from app.common.errors import new_trace_id
from app.config import settings
from app.domain.agent import (
    AgentState,
    DiagnosisDisposition,
    FrozenPlan,
    ResultSummary,
    RunStatus,
    TaskAnswer,
    TraceEvent,
)
from app.domain.router import RouteDecision, RouterResult, TaskType
from app.llm.client import LlmCallError, LlmUnavailable, parse_json
from app.router.llm_router import route_with_llm
from app.tools.executor import ToolContext, execute_tool

ROOT = Path(__file__).resolve().parents[3]
CHECKPOINT_PATH = ROOT / "data" / "agent_checkpoints.sqlite"
COMPOSE_TOOLS = {
    "query_metric", "drill_dimension", "compare_period", "search_knowledge",
    "search_policy_chunks",
    "search_contract_clauses", "calculate_contract_compensation",
    "get_metric_definition", "list_dimensions", "fetch_evidence_doc",
    "generate_report",
}
MAX_DAG_STEPS = 6
REPORT_CASE_RE = re.compile(r"CASE-[A-Za-z0-9_-]+")
REPORT_CONTRACT_RE = re.compile(r"CT-\d{5}")
REPORT_MONTH_RE = re.compile(
    r"(?:(?P<year>20\d{2})\s*年\s*(?P<month>\d{1,2})\s*月)"
    r"|(?:(?P<y2>20\d{2})-(?P<m2>\d{2})(?:-\d{2})?)"
)


class Flow(TypedDict, total=False):
    session_id: str
    trace_id: str
    turn_id: int
    user_text: str
    context_block: str
    current_scope: dict[str, str]
    task_type: str
    router: dict
    status: str
    answer: dict
    plan: dict
    tool_calls: list[dict]
    draft: dict | None
    loop_usage: dict
    stop_reason: str
    error: dict | None
    trace: Annotated[list[dict], operator.add]


@lru_cache(maxsize=1)
def default_saver() -> SqliteSaver:
    conn = sqlite3.connect(str(CHECKPOINT_PATH), check_same_thread=False)
    return SqliteSaver(conn)


def _cfg(config: dict, key: str, default: Any = None) -> Any:
    return (config.get("configurable") or {}).get(key, default)


def _event(node: str, layer: str, summary: str, **detail: Any) -> dict:
    return {"node": node, "layer": layer, "summary": summary, "detail": detail}


def _publish(config: dict, event: dict) -> None:
    on_trace = _cfg(config, "on_trace")
    if on_trace is not None:
        on_trace(event)


def _check_cancel(config: dict, node: str) -> None:
    """节点边界检查取消信号：只在这里停止，保证 checkpoint 落在完整节点上。"""
    event = _cfg(config, "cancel_event")
    if event is not None and event.is_set():
        raise TaskCancelled(node)


def _cancel_probe(config: dict):
    """工具/模型轮次之间用的探测函数；没有取消信号时返回 None。"""
    event = _cfg(config, "cancel_event")
    return None if event is None else event.is_set


def _chat_fn(config: dict, *, stream_deltas: bool = False):
    model_fn = _cfg(config, "model_fn")
    if model_fn is not None:
        return model_fn
    from app.llm.client import chat_messages

    on_delta = _cfg(config, "on_delta") if stream_deltas else None
    return lambda messages, **kwargs: chat_messages(
        messages, feature="agent", on_delta=on_delta, **kwargs
    )


# ---------- 节点 ----------


def entry(state: Flow, config: RunnableConfig) -> dict:
    _check_cancel(config, "entry")
    scope = dict(state.get("current_scope") or {})
    regions = ["华南", "华东", "华北", "西南", "华中", "东北"]
    mentioned = next((r for r in regions if r in state["user_text"]), None)
    drift = bool(mentioned and scope.get("region") and mentioned != scope["region"])
    if mentioned:
        scope["region"] = mentioned
    event = _event("entry", "规划", "进入 agentic 统一入口", user_text=state["user_text"][:120], drift=drift)
    _publish(config, event)
    return {"status": RunStatus.PENDING.value, "current_scope": scope, "trace": [event]}


def router_node(state: Flow, config: RunnableConfig) -> dict:
    _check_cancel(config, "router")
    chat = _chat_fn(config)

    def adapter(system: str, user: str):
        return chat(
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            tools=None, tool_choice=None,
        )

    result: RouterResult = route_with_llm(state["user_text"], model_fn=adapter)
    status = RunStatus.CLARIFY.value if result.decision == RouteDecision.CLARIFY else RunStatus.ROUTED.value
    event = _event(
        "router", "路由",
        f"分类 {result.decision.value}/{result.task_type.value if result.task_type else '-'}",
        confidence=result.confidence, evidence=result.evidence,
    )
    _publish(config, event)
    update: dict = {
        "router": result.model_dump(),
        "task_type": result.task_type.value if result.task_type else "",
        "status": status,
        "trace": [event],
    }
    if result.decision == RouteDecision.CLARIFY:
        update["answer"] = TaskAnswer(
            task_type=result.task_type or TaskType.KNOWLEDGE,
            headline="需要澄清",
            narrative=result.clarify_question or "请补充任务细节。",
            pending_questions=[result.clarify_question or "请说明你想做什么。"],
        ).model_dump()
    return update


def agent_node(state: Flow, config: RunnableConfig) -> dict:
    """knowledge/query/diagnose 统一入口：任务差异只来自 TaskSpec 配置。"""
    _check_cancel(config, "agent")
    spec = TASK_SPECS[TaskType(state["task_type"])]
    cfg = (config or {}).get("configurable") or {}
    try:
        from app.security.auth import session_context

        session = session_context() or {}
    except Exception:  # noqa: BLE001 - 测试/离线入口可能无请求上下文
        session = {}
    roles = tuple(cfg.get("user_roles") if cfg.get("user_roles") is not None else (session.get("roles") or ()))
    project_one_token = (
        cfg.get("project_one_token")
        if cfg.get("project_one_token") is not None
        else session.get("project_one_token")
    )
    full_mode = cfg.get("full_mode")
    if full_mode is None:
        full_mode = settings.mode == "full" or settings.auth_enabled
    data_source = str(cfg.get("data_source") or settings.data_source)
    active_tools = resolve_active_tools(
        spec.task_type,
        full_mode=bool(full_mode),
        data_source=data_source,
        roles=roles,
        has_project_one_token=bool(project_one_token),
    )
    query_database_enabled = "query_database" in active_tools
    experience_disabled = bool(cfg.get("disable_experience", False))
    experience_record_usage = bool(cfg.get("record_experience_usage", True))
    context = ToolContext(
        session_id=state["session_id"],
        turn_id=state.get("turn_id", 0),
        trace_id=state["trace_id"],
        holdout_family=_cfg(config, "holdout_family"),
        case_id=_cfg(config, "case_id"),
        scope=state.get("current_scope") or {},
        roles=roles,
        full_mode=bool(full_mode),
        data_source=data_source,
        query_db_enabled=query_database_enabled,
        project_one_token=project_one_token,
        experience_disabled=experience_disabled,
        experience_record_usage=experience_record_usage,
        enforce_evidence_refs=bool(
            cfg.get("enforce_evidence_refs")
            if cfg.get("enforce_evidence_refs") is not None
            else spec.task_type == TaskType.DIAGNOSE
        ),
        text2sql_model_fn=cfg.get("text2sql_model_fn"),
        text2sql_sql_executor=cfg.get("text2sql_sql_executor"),
        cancel_probe=_cancel_probe(config),
    )
    user = (
        f"用户请求：{state['user_text']}\n"
        f"会话 scope：{json.dumps(state.get('current_scope') or {}, ensure_ascii=False)}\n"
        f"会话 ID：{state['session_id']}"
    )
    scope_now = state.get("current_scope") or {}
    if scope_now.get("contract_no") and not scope_now.get("business_date"):
        # 缺业务日期时直接提示一次，避免模型在工具前置校验上反复空转
        user += (
            "\n注意：会话已选择合同但未设置业务日期；涉及合同条款、可用性或赔付的问题"
            "请先向用户索取业务日期（可调用一次工具获取可选日期），不要编造条款原文。"
        )
    if state.get("context_block"):
        # 多轮上下文（批次 1）：历史摘要 + 最近轮原文 + scope，放在请求之前
        user = f"{state['context_block']}\n\n{user}"
    events: list[dict] = []

    def on_event(kind: str, payload: dict) -> None:
        if kind == "model":
            event = _event("agent", "模型", f"第 {payload['iteration']} 轮模型调用，工具请求 {payload['tool_call_count']} 个", **payload)
        elif kind == "tool":
            event = _event("agent", "工具", f"{payload['name']} → {'ok' if payload['ok'] else payload.get('reason')}", **payload)
        elif kind == "recovery":
            # 批次 2：四类失败恢复的 trace 落点（空结果 / 参数纠错 / 预算收敛 / 连续失败降级）
            detail = {key: value for key, value in payload.items() if key != "summary"}
            event = _event("agent", "恢复", payload.get("summary") or "触发失败恢复", **detail)
        else:
            event = _event("agent", "结论", f"循环结束：{payload['stop_reason']}", **payload)
        events.append(event)
        _publish(config, event)

    result = run_agent_loop(
        system=build_system_prompt(
            spec.task_type, query_database_enabled=query_database_enabled
        ),
        user=user,
        tool_names=active_tools,
        context=context,
        model_fn=_chat_fn(config, stream_deltas=True),
        on_event=on_event,
        require_draft=spec.require_draft,
        diagnosis_mode=spec.diagnosis_mode,
        should_stop=_cancel_probe(config),
        deadline=_cfg(config, "deadline"),
    )

    if result.stop_reason == "cancelled":
        event = _event("agent", "结论", "本轮已按取消请求停止", iterations=result.iterations)
        _publish(config, event)
        return {
            "status": RunStatus.CANCELLED.value,
            "answer": TaskAnswer(
                task_type=spec.task_type,
                headline="本轮已取消",
                narrative="已按取消请求停止本轮执行，已完成步骤保留在 trace 中。",
                metrics={"execution_mode": "agentic", "stop_reason": "cancelled"},
            ).model_dump(),
            "tool_calls": result.tool_calls,
            "loop_usage": result.usage,
            "stop_reason": result.stop_reason,
            "trace": [*events, event],
        }

    draft_plan = (result.draft or {}).get("plan") if result.draft else None
    diagnosis = result.diagnosis
    disposition = diagnosis.disposition if diagnosis else None
    if spec.diagnosis_mode and disposition is not None:
        if disposition == DiagnosisDisposition.ATTRIBUTE and result.draft:
            status = RunStatus.AWAITING_APPROVAL.value
        elif disposition == DiagnosisDisposition.CLARIFY:
            status = RunStatus.CLARIFY.value
        elif disposition in (DiagnosisDisposition.ABSTAIN, DiagnosisDisposition.FLAG_PREMISE):
            status = RunStatus.DONE.value
        else:
            status = RunStatus.DONE.value if result.ok else RunStatus.FAILED.value
    else:
        status = RunStatus.DONE.value if result.ok else RunStatus.FAILED.value
        if spec.require_draft and result.draft:
            status = RunStatus.AWAITING_APPROVAL.value
    if result.stop_reason == "timeout":
        status = RunStatus.FAILED.value
    contract_citations = [
        citation
        for call in result.tool_calls
        for citation in call.get("contract_citations", [])
        if isinstance(citation, dict)
    ][:20]
    contract_ticket_refs = [
        ticket
        for call in result.tool_calls
        for ticket in call.get("ticket_refs", [])
        if isinstance(ticket, dict)
    ][:50]
    evidence_citations = build_evidence_citations(result.tool_calls)
    metric_summary = None
    for call in reversed(result.tool_calls):
        raw_summary = call.get("result_summary")
        if isinstance(raw_summary, dict):
            try:
                metric_summary = ResultSummary(**raw_summary)
                break
            except (TypeError, ValueError):
                continue
    tool_trace_ids = [
        str(call["traceId"])
        for call in result.tool_calls
        if call.get("traceId")
    ][:16]
    if diagnosis is not None and disposition == DiagnosisDisposition.CLARIFY:
        narrative = diagnosis.question or diagnosis.reason or result.answer_text or "请补充更多信息。"
    elif diagnosis is not None and disposition in (
        DiagnosisDisposition.ABSTAIN, DiagnosisDisposition.FLAG_PREMISE
    ):
        narrative = diagnosis.reason or result.answer_text or "未形成可确认的机制结论。"
    else:
        narrative = result.answer_text or result.error or "模型未给出结论。"
    if diagnosis is not None and disposition == DiagnosisDisposition.ABSTAIN:
        headline = "诊断完成：证据不足，未生成整改草案（ABSTAIN）"
    elif diagnosis is not None and disposition == DiagnosisDisposition.CLARIFY:
        headline = "需要补充信息后继续诊断（CLARIFY）"
    elif diagnosis is not None and disposition == DiagnosisDisposition.FLAG_PREMISE:
        headline = "前提待核对，未生成整改草案（FLAG_PREMISE）"
    else:
        headline = (
            f"{spec.task_type.value} 完成（agentic，{result.iterations} 轮 / {len(result.tool_calls)} 次工具调用）"
            if result.ok else f"agentic 执行未收敛：{result.stop_reason}"
        )
    pending_questions = [
        entry.get("message") or f"请补充{entry.get('label') or entry.get('name')}"
        for entry in result.pending_inputs
    ]
    if status == RunStatus.AWAITING_APPROVAL.value:
        pending_questions.append("是否批准执行整改草案？")
    if diagnosis is not None and disposition == DiagnosisDisposition.CLARIFY:
        pending_questions.append(diagnosis.question or diagnosis.reason or "请补充更多信息。")
    answer = TaskAnswer(
        task_type=spec.task_type,
        headline=headline,
        narrative=narrative,
        citations=citation_refs(evidence_citations),
        evidence_citations=evidence_citations,
        tool_trace_ids=tool_trace_ids,
        contract_citations=contract_citations,
        contract_ticket_refs=contract_ticket_refs,
        result_summary=metric_summary,
        pending_inputs=result.pending_inputs,
        frozen_plan=draft_plan,
        diagnosis=diagnosis,
        sql_results=result.sql_results,
        pending_questions=list(dict.fromkeys(pending_questions)),
        metrics={
            "execution_mode": "agentic",
            "iterations": result.iterations,
            "tool_call_count": len(result.tool_calls),
            "stop_reason": result.stop_reason,
            "prompt_tokens": int(result.usage.get("prompt_tokens") or 0),
            "completion_tokens": int(result.usage.get("completion_tokens") or 0),
            "inner_prompt_tokens": int(result.usage.get("inner_prompt_tokens") or 0),
            "inner_completion_tokens": int(result.usage.get("inner_completion_tokens") or 0),
            "latency_ms": int(result.usage.get("latency_ms") or 0),
            "model": str(result.usage.get("model") or ""),
            "terminal_disposition": disposition.value if disposition else None,
            "returned_evidence_refs": result.returned_evidence_refs,
            "sql_result_count": len(result.sql_results),
            "recovery_count": len(result.recoveries),
            "recovery_by_type": {
                kind: sum(1 for item in result.recoveries if item.get("type") == kind)
                for kind in sorted({str(item.get("type")) for item in result.recoveries})
            },
            "recoveries": result.recoveries,
        },
    ).model_dump()
    accepted = result.ok or (
        spec.diagnosis_mode and diagnosis is not None and result.stop_reason != "timeout"
    )
    error = None if accepted else {"reason": result.error or result.stop_reason, "layer": "agent"}
    return {
        "status": status,
        "answer": answer,
        "draft": result.draft,
        "tool_calls": result.tool_calls,
        "sql_results": result.sql_results,
        "loop_usage": result.usage,
        "stop_reason": result.stop_reason,
        "error": error,
        "trace": events,
    }


def _validate_dag(payload: dict) -> list[dict]:
    steps = payload.get("steps")
    if not isinstance(steps, list) or not steps or len(steps) > MAX_DAG_STEPS:
        raise ValueError("DAG 步数不合法")
    seen: set[str] = set()
    for index, step in enumerate(steps, 1):
        sid = str(step.get("id") or f"s{index}")
        tool = str(step.get("tool") or "")
        deps = step.get("depends_on") or []
        if tool not in COMPOSE_TOOLS or sid in seen or any(d not in seen for d in deps):
            raise ValueError(f"DAG 步骤不合法: {sid}/{tool}")
        seen.add(sid)
        step["id"] = sid
        step["args"] = step.get("args") or {}
    if sum(1 for step in steps if step["tool"] == "generate_report") > 1:
        raise ValueError("DAG 最多包含一个 generate_report 步骤")
    return steps


def _report_fallback_step(user_text: str) -> dict | None:
    """LLM 规划漏掉报告工具时的确定性兜底，保证一句话月报不落成纯摘要。

    只对明确的月报/周报/单异常归因报告请求补步骤；普通“报告口径”问答不碰。
    统计月由服务端默认（最近完整自然月），只有用户明确写月份时才传起止日。
    """
    text = user_text or ""
    report_kind = None
    args: dict[str, Any] = {}
    if any(word in text for word in ("归因报告", "单异常报告", "异常报告")):
        case_match = REPORT_CASE_RE.search(text)
        if not case_match:
            return None
        report_kind = "single_attribution"
        args["template_id"] = report_kind
        args["case_id"] = case_match.group(0)
    elif any(word in text for word in ("月报", "周报", "月度报告")):
        args["template_id"] = "monthly_service"
    else:
        return None

    month_match = REPORT_MONTH_RE.search(text)
    if month_match:
        year = int(month_match.group("year") or month_match.group("y2"))
        month = int(month_match.group("month") or month_match.group("m2"))
        if 1 <= month <= 12:
            args["period_start"] = f"{year:04d}-{month:02d}-01"
            args["period_end"] = f"{year:04d}-{month:02d}-{monthrange(year, month)[1]:02d}"
    contract_match = REPORT_CONTRACT_RE.search(text)
    if contract_match and report_kind != "single_attribution":
        args["contract_no"] = contract_match.group(0)
    return {"id": "s_report", "tool": "generate_report", "args": args, "depends_on": []}


def compose_node(state: Flow, config: RunnableConfig) -> dict:
    _check_cancel(config, "compose")
    chat = _chat_fn(config)
    probe = _cancel_probe(config)
    deadline = _cfg(config, "deadline")
    context = ToolContext(
        session_id=state["session_id"],
        trace_id=state["trace_id"],
        scope=state.get("current_scope") or {},
        allowed_tools=tuple(COMPOSE_TOOLS),
        cancel_probe=probe,
    )
    events: list[dict] = []
    compose_user = f"用户请求：{state['user_text']}\n只输出 JSON。"
    if state.get("context_block"):
        compose_user = f"{state['context_block']}\n\n{compose_user}"
    try:
        response = chat(
            [
                {"role": "system", "content": COMPOSE_SYSTEM},
                {"role": "user", "content": compose_user},
            ],
            tools=None, tool_choice=None,
        )
        steps = _validate_dag(parse_json(response.text))
        if not any(step["tool"] == "generate_report" for step in steps):
            fallback = _report_fallback_step(state["user_text"])
            if fallback is not None:
                steps.append(fallback)
        plan_source = "llm"
    except (LlmUnavailable, LlmCallError, ValueError, TypeError) as exc:
        return {
            "status": RunStatus.FAILED.value,
            "error": {"reason": f"复合任务规划失败: {exc}", "layer": "规划"},
            "answer": TaskAnswer(
                task_type=TaskType.COMPOSE, headline="复合任务规划失败",
                narrative=str(exc), metrics={"execution_mode": "agentic"},
            ).model_dump(),
            "trace": [_event("compose", "规划", f"DAG 生成失败: {exc}")],
        }

    results: dict[str, dict] = {}
    lines: list[str] = []
    tool_records: list[dict] = []
    cancelled = False
    timed_out = False
    report_attempted = any(step["tool"] == "generate_report" for step in steps)
    report_payload: dict | None = None
    report_evidence_refs: list[str] = []
    report_failure: str | None = None
    for step in steps:
        if probe is not None and probe():
            cancelled = True
            lines.append("- ⏹ 已按取消请求停止，剩余步骤未执行")
            break
        if deadline is not None and time.monotonic() >= deadline:
            timed_out = True
            lines.append("- ⏱ 已超过整轮时限，剩余步骤未执行")
            break
        deps_ok = all(results.get(dep, {}).get("ok") for dep in step.get("depends_on") or [])
        if not deps_ok:
            results[step["id"]] = {"ok": False, "reason": "前序步骤失败"}
            lines.append(f"- × {step['id']} [{step['tool']}] 前序失败，跳过")
            continue
        outcome = execute_tool(step["tool"], step["args"], context=context)
        if not outcome.get("ok"):
            outcome = execute_tool(step["tool"], step["args"], context=context)
        results[step["id"]] = outcome
        tool_records.append({
            "step": step["id"],
            "name": step["tool"],
            "tool": step["tool"],
            "ok": bool(outcome.get("ok")),
            "traceId": outcome.get("traceId"),
        })
        if step["tool"] == "generate_report":
            if outcome.get("ok") and isinstance(outcome.get("report"), dict):
                report_payload = outcome["report"]
                report_evidence_refs = [
                    str(ref) for ref in (outcome.get("evidence_refs") or []) if ref
                ][:20]
                tool_records[-1]["report_id"] = outcome.get("report_id")
            else:
                code = str(outcome.get("reason") or "REPORT_FAILED")
                message = str(outcome.get("message") or "").strip()
                report_failure = (
                    f"{code}: {message}" if message and message != code else code
                )
        lines.append(f"- {'✓' if outcome.get('ok') else '×'} {step['id']} [{step['tool']}] {json.dumps(outcome, ensure_ascii=False)[:160]}")
        event = _event("compose", "规划", f"步骤 {step['id']} [{step['tool']}] → {outcome.get('ok')}", **tool_records[-1])
        events.append(event)
        _publish(config, event)

    success = sum(1 for r in results.values() if r.get("ok"))
    plan = {"source": plan_source, "steps": steps, "records": tool_records}
    narrative = f"规划来源：{plan_source} · 步骤 {len(steps)}\n" + "\n".join(lines)
    if cancelled:
        return {
            "status": RunStatus.CANCELLED.value,
            "answer": TaskAnswer(
                task_type=TaskType.COMPOSE,
                headline="复合任务已取消",
                narrative=narrative,
                metrics={"execution_mode": "agentic", "stop_reason": "cancelled"},
            ).model_dump(),
            "plan": plan,
            "tool_calls": tool_records,
            "stop_reason": "cancelled",
            "trace": events,
        }
    if timed_out:
        return {
            "status": RunStatus.FAILED.value,
            "error": {"reason": "本轮复合任务超过整轮时限，已停止。", "layer": "规划"},
            "answer": TaskAnswer(
                task_type=TaskType.COMPOSE,
                headline="复合任务超时",
                narrative=narrative,
                metrics={"execution_mode": "agentic", "stop_reason": "timeout"},
            ).model_dump(),
            "plan": plan,
            "tool_calls": tool_records,
            "stop_reason": "timeout",
            "trace": events,
        }
    if report_attempted and report_payload is None:
        reason = report_failure or "未生成有效报告"
        return {
            "status": RunStatus.FAILED.value,
            "error": {"reason": f"报告生成失败：{reason}", "layer": "报告"},
            "answer": TaskAnswer(
                task_type=TaskType.COMPOSE,
                headline="报告生成失败",
                narrative=narrative + f"\n\n报告生成失败：{reason}。没有生成可导出的报告，请检查数据时段或稍后重试。",
                tool_trace_ids=[
                    str(record["traceId"]) for record in tool_records if record.get("traceId")
                ][:16],
                metrics={
                    "execution_mode": "agentic",
                    "success_rate": round(success / max(len(steps), 1), 4),
                    "plan_source": plan_source,
                    "stop_reason": "report_failed",
                },
            ).model_dump(),
            "plan": plan,
            "tool_calls": tool_records,
            "stop_reason": "report_failed",
            "trace": events,
        }
    if report_payload is not None:
        title = str(report_payload.get("title") or "监控报告")
        report_id = str(report_payload.get("report_id") or "")
        coverage = report_payload.get("citation_coverage")
        coverage_text = f"，引用覆盖率 {coverage:.0%}" if isinstance(coverage, (int, float)) else ""
        narrative += (
            f"\n\n✅ 已生成报告《{title}》"
            + (f"，报告号 {report_id}" if report_id else "")
            + f"{coverage_text}。可在报告卡中查看目录并导出 Word / Markdown；"
            "报告正文与证据附录在报告中心。"
        )
        headline = f"报告已生成：{title}"
    else:
        headline = f"复合任务完成（agentic）：{success}/{len(steps)} 步成功"
    answer = TaskAnswer(
        task_type=TaskType.COMPOSE,
        headline=headline,
        narrative=narrative,
        citations=[],
        tool_trace_ids=[
            str(record["traceId"])
            for record in tool_records
            if record.get("traceId")
        ][:16],
        report=report_payload,
        report_evidence_refs=report_evidence_refs,
        metrics={"execution_mode": "agentic", "success_rate": round(success / len(steps), 4), "plan_source": plan_source},
    ).model_dump()
    return {
        "status": RunStatus.DONE.value if success else RunStatus.FAILED.value,
        "answer": answer, "plan": plan, "tool_calls": tool_records, "trace": events,
    }


def approval_node(state: Flow, config: RunnableConfig) -> dict:
    """interrupt 人工批准闸门；恢复后写动作由编排层执行。"""
    _check_cancel(config, "approval")
    event = _event("approval", "治理", "进入人工批准闸门（interrupt）", has_draft=bool(state.get("draft")))
    _publish(config, event)
    decision = interrupt({
        "type": "approve_plan",
        "session_id": state["session_id"],
        "draft": state.get("draft"),
        "answer": state.get("answer"),
    })
    approved = bool((decision or {}).get("approved"))
    resume_event = _event("approval", "治理", f"人工决定：{'批准' if approved else '拒绝'}", decision=decision)
    answer = dict(state.get("answer") or {})
    answer["narrative"] = (answer.get("narrative") or "") + f"\n\n人工审批：{'已批准，交由编排层执行写动作' if approved else '已拒绝，草案作废'}。"
    # 审批问题已经由人工决定，不再残留到下一轮或前端待补充列表。
    answer["pending_questions"] = []
    return {
        "status": RunStatus.DONE.value if approved else RunStatus.REJECTED.value,
        "answer": answer,
        "trace": [event, resume_event],
    }


def finalize(state: Flow, config: RunnableConfig) -> dict:
    event = _event("finalize", "结论", f"任务结束：{state.get('status')}")
    _publish(config, event)
    return {"trace": [event]}


def route_by_task(state: Flow) -> str:
    if state.get("status") == RunStatus.CLARIFY.value or not state.get("task_type"):
        return "clarify"
    kind = TaskType(state["task_type"])
    if kind == TaskType.COMPOSE:
        return "compose"
    return "agent"


def after_agent(state: Flow) -> str:
    if state.get("status") == RunStatus.AWAITING_APPROVAL.value:
        return "approval"
    return "finalize"


def clarify_node(state: Flow, config: RunnableConfig) -> dict:
    return {"status": RunStatus.CLARIFY.value, "trace": [_event("clarify", "路由", "等待用户补充")]}


def build_agentic_graph(checkpointer: Any = None):
    graph = StateGraph(Flow)
    graph.add_node("entry", entry)
    graph.add_node("router", router_node)
    graph.add_node("agent", agent_node)
    graph.add_node("compose", compose_node)
    graph.add_node("approval", approval_node)
    graph.add_node("clarify", clarify_node)
    graph.add_node("finalize", finalize)
    graph.set_entry_point("entry")
    graph.add_edge("entry", "router")
    graph.add_conditional_edges("router", route_by_task, {
        "agent": "agent", "compose": "compose", "approval": "approval", "clarify": "clarify",
    })
    graph.add_conditional_edges("agent", after_agent, {"approval": "approval", "finalize": "finalize"})
    for node in ("compose", "approval", "clarify"):
        graph.add_edge(node, "finalize")
    graph.add_edge("finalize", END)
    return graph.compile(checkpointer=checkpointer or default_saver())


# ---------- 对外入口 ----------


def _to_agent_state(final: dict, *, session_id: str, trace_id: str, turn_id: int, user_text: str) -> AgentState:
    interrupted = bool(final.get("__interrupt__"))
    status_value = final.get("status", RunStatus.DONE.value)
    if interrupted:
        status_value = RunStatus.AWAITING_APPROVAL.value
    trace = [
        TraceEvent(seq=index + 1, node=e["node"], layer=e["layer"], summary=e["summary"], detail=e.get("detail", {}))
        for index, e in enumerate(final.get("trace", []))
    ]
    router_payload = final.get("router")
    answer_payload = final.get("answer")
    return AgentState(
        session_id=session_id,
        trace_id=trace_id,
        turn_id=turn_id,
        user_text=user_text,
        status=RunStatus(status_value),
        router=RouterResult(**router_payload) if router_payload else None,
        task_type=TaskType(final["task_type"]) if final.get("task_type") else None,
        current_scope=final.get("current_scope") or {},
        plan=final.get("plan"),
        tool_calls=final.get("tool_calls") or [],
        answer=TaskAnswer(**answer_payload) if answer_payload else None,
        trace=trace,
        error=final.get("error"),
    )


def thread_id_for(session_id: str, turn: int) -> str:
    """LangGraph 线程 ID。调用方（会话层）必须用同一规则，才能在批准后找回中断线程。"""
    return f"{session_id}-turn{turn}"


def load_thread_values(thread_id: str, saver: Any = None) -> dict | None:
    """从持久化 checkpoint 读回线程最新状态（服务重启后仍然可读）。"""
    graph = build_agentic_graph(saver)
    snapshot = graph.get_state({"configurable": {"thread_id": thread_id}})
    values = getattr(snapshot, "values", None) if snapshot is not None else None
    return values or None


def load_thread_plan(thread_id: str, saver: Any = None) -> FrozenPlan | None:
    """取被挂起轮次的冻结计划：先看 answer.frozen_plan，再看 draft.plan。

    审批必须基于这一份计划做 digest 校验，而不是进程内 AgentState 缓存——
    服务重启后进程内状态已空，只有 checkpoint 里的计划才是权威来源。
    """
    values = load_thread_values(thread_id, saver) or {}
    answer = values.get("answer") or {}
    plan = answer.get("frozen_plan") if isinstance(answer, dict) else None
    if not plan:
        draft = values.get("draft") or {}
        plan = draft.get("plan") if isinstance(draft, dict) else None
    if not plan:
        return None
    return FrozenPlan(**plan)


def run_agentic_task(
    text: str,
    session_id: str | None = None,
    on_trace: Any = None,
    model_fn: Any = None,
    checkpointer: Any = None,
    holdout_family: str | None = None,
    case_id: str | None = None,
    history: list[dict] | None = None,
    turn: int | None = None,
    thread_id: str | None = None,
    prior_state: AgentState | None = None,
    cancel_event: Any = None,
    scope_update: Mapping[str, str | None] | None = None,
    on_delta: Any = None,
    overrides: dict[str, Any] | None = None,
) -> AgentState:
    """agentic 统一入口；结果组装回 AgentState（唯一在线运行时）。

    case_id 用于在工具层剔除该 case 自身的案例卡（in-distribution 自检索）。
    history 是本轮之前的会话消息（[{role, content}]），由 context_builder 压成上下文块；
    turn / thread_id 由会话层显式传入时以会话层为准，避免两套轮次计数漂移。
    prior_state 是 RunStateStore 持久化的上一轮状态：服务重启后可继续延续 scope、已确认
    结论与最近对话。cancel_event 是本轮的服务端取消信号。
    overrides 是运行态注入覆盖（测试/离线对照用），如 disable_experience、
    record_experience_usage、user_roles、project_one_token、full_mode、data_source。
    """
    from app.agent.run_state import run_state_store as memory

    sid = session_id or f"s-{new_trace_id()[:12]}"
    if turn is None:
        turn = memory.next_turn(sid)
    prior = prior_state or memory.load(sid)
    trace_id = new_trace_id()
    context_block = ""
    prior_scope = merge_scope(prior.current_scope if prior else {}, scope_update)
    if history:
        context = build_context(
            history,
            scope=prior_scope,
            confirmed=prior.confirmed_conclusions if prior else None,
        )
        context_block = context["block"]
    initial: Flow = {
        "session_id": sid,
        "trace_id": trace_id,
        "turn_id": turn,
        "user_text": text,
        "context_block": context_block,
        "current_scope": prior_scope,
        "trace": [],
    }
    deadline = (
        time.monotonic() + float(settings.task_timeout_seconds)
        if settings.task_timeout_seconds and settings.task_timeout_seconds > 0
        else None
    )
    configurable = {
        "thread_id": thread_id or thread_id_for(sid, turn),
        "model_fn": model_fn,
        "on_trace": on_trace,
        "on_delta": on_delta,
        "holdout_family": holdout_family,
        "case_id": case_id,
        "cancel_event": cancel_event,
        "deadline": deadline,
    }
    if overrides:
        configurable.update(overrides)
    config = {"configurable": configurable}
    graph = build_agentic_graph(checkpointer)
    try:
        final = graph.invoke(initial, config)
    except TaskCancelled as exc:
        event = TraceEvent(seq=1, node="cancel", layer="结论", summary=f"任务在 {exc.node} 边界取消")
        state = AgentState(
            session_id=sid,
            trace_id=trace_id,
            turn_id=turn,
            user_text=text,
            status=RunStatus.CANCELLED,
            current_scope=prior_scope,
            answer=TaskAnswer(
                task_type=prior.task_type if prior and prior.task_type else TaskType.KNOWLEDGE,
                headline="本轮已取消",
                narrative="已按取消请求停止本轮执行，已完成步骤保留在 trace 中。",
                metrics={"stop_reason": "cancelled"},
            ),
            trace=[event],
            confirmed_conclusions=list(prior.confirmed_conclusions) if prior else [],
        )
        memory.save(state)
        return state
    state = _to_agent_state(final, session_id=sid, trace_id=trace_id, turn_id=turn, user_text=text)
    state.context_block = context_block
    # 已确认结论只在审批通过时由会话层追加；这里负责跨轮/跨重启继承。
    state.confirmed_conclusions = list(prior.confirmed_conclusions) if prior else []
    memory.save(state)
    return state


def resume_agentic_task(
    session_id: str,
    decision: dict,
    *,
    thread_id: str,
    turn_id: int = 0,
    user_text: str = "",
    on_trace: Any = None,
    model_fn: Any = None,
    checkpointer: Any = None,
    holdout_family: str | None = None,
    case_id: str | None = None,
) -> AgentState:
    """人工批准/拒绝后恢复被 interrupt 挂起的同一线程（批次 1 HITL 真恢复）。

    decision 形如 {"approved": bool, "note": str}，由 approval 节点读取；
    图从 approval 继续走到 finalize，而不是另起一次执行。
    """
    from app.agent.run_state import run_state_store as memory

    config = {
        "configurable": {
            "thread_id": thread_id,
            "model_fn": model_fn,
            "on_trace": on_trace,
            "holdout_family": holdout_family,
            "case_id": case_id,
        }
    }
    graph = build_agentic_graph(checkpointer)
    final = graph.invoke(Command(resume=decision), config)
    state = _to_agent_state(
        final,
        session_id=session_id,
        trace_id=new_trace_id(),
        turn_id=turn_id,
        user_text=user_text,
    )
    memory.save(state)
    return state
