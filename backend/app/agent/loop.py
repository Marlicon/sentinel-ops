"""模型驱动的 tool-calling 循环（整改 R1 核心 + 批次 2 四类失败恢复）。

模型在循环里自主决定：调哪个工具、传什么参数、何时停止。
编排层负责护栏：A 类白名单与参数校验（executor）、迭代与工具调用上限、
token 预算、空响应熔断、防泄漏上下文。写权限不进入本循环。

批次 2 的恢复分支（每条都会写 ``LoopResult.recoveries`` 并 emit ``recovery`` 事件）：

- 空结果：工具成功但 0 命中 / 0 行 → 回喂「空结果不是无异常」，要求改写查询或
  切换检索策略后重试一次；同一工具再次为空则停用该工具，逼模型换策略或说明缺口。
- 参数校验失败：把压缩后的 schema 错误单独回喂模型，要求只修出错字段。
- 预算将尽：轮次 / 工具调用 / token 任一将尽 → 提前收敛；缺草案时把下一轮工具面
  收窄到 create_ticket_draft。草案生成即用确定性摘要收尾并说明缺口（仅收敛路径，
  正常完成仍由模型给总结）。
- 连续相同失败：停用该工具并降级到可用替代工具；没有替代工具则锁工具面转用户澄清，
  之前成功的工具调用与证据原样保留。

可测试性：模型调用通过 model_fn 注入，测试用脚本化假模型即可回放多轮
tool call，无需真实密钥；默认实现走 app.llm.client.chat_messages。
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from app.agent.diagnosis import diagnosis_from_plan, parse_diagnosis_conclusion
from app.agent.recovery import (
    CONVERGE_TOOL,
    RECOVERY_LABELS,
    budget_near_message,
    choose_fallback,
    compress_schema_error,
    empty_result_message,
    is_empty_result,
    repeated_failure_message,
    schema_recovery_message,
)
from app.agent.tool_results import fit_tool_result
from app.config import settings
from app.domain.agent import DiagnosisConclusion
from app.llm.client import LlmCallError, LlmResponse, LlmUnavailable, chat_messages
from app.tools.executor import ToolContext, execute_tool
from app.tools.schema import openai_tools

ModelFn = Callable[..., LlmResponse]
EventFn = Callable[[str, dict], None]

# 部分兼容端点在被要求「不要调用工具」时，会把工具调用以文本标记形式吐进 content。
# 这类文本不是最终答案，必须识别出来重新收敛，否则 agentic 评测会把乱码当成结论。
PSEUDO_TOOL_CALL_MARKERS = (
    "DSML",
    "tool_call",
    "function_calls",
    "invoke name=",
)

SCHEMA_FAIL_PREFIXES = ("参数校验失败", "工具入参", "工具不可调用")

# 预算将尽阈值：轮次剩 ≤1、工具调用剩 ≤2、token 用量达 60% 任一命中即进入收敛。
# 采用口径来自第 2 轮试跑：轮次剩 ≤2 / 调用剩 ≤4 的第 1 轮在第 6 轮就收窄工具面，
# out-of-distribution acc 0.95→0.85 出现退步。第 3 轮试跑（不按轮次提前收敛 + 草案
# 即确定性收尾）整体 acc 0.95→0.95 但 out 0.95→0.90；均留档在 eval/agentic_trial*。
BUDGET_ITERATION_REMAINING = 1
BUDGET_TOOL_CALL_REMAINING = 2
BUDGET_TOKEN_RATIO = 0.6
# 收窄工具面后允许模型连续补草案的轮数（第一次 + 一次重试），之后强制自然语言收尾
CONVERGE_RESTRICTED_ROUNDS = 2


def looks_like_pseudo_tool_call(text: str) -> bool:
    return any(marker in text for marker in PSEUDO_TOOL_CALL_MARKERS)


INPUT_LABELS = {"business_date": "业务日期", "contract_no": "合同"}


def _is_needs_input(tool_result: dict[str, Any]) -> bool:
    return bool(
        tool_result.get("status") == "NEEDS_INPUT"
        or tool_result.get("missing_inputs")
    )


def _pending_input_entry(name: str, tool_result: dict[str, Any]) -> dict[str, Any]:
    """把工具返回的待补充输入整理成前端可直接渲染的一键选项。"""
    entry: dict[str, Any] = {
        "name": name,
        "label": INPUT_LABELS.get(name, name),
        "message": tool_result.get("message") or "",
        "options": [],
    }
    if name == "business_date":
        entry["options"] = list(tool_result.get("suggestions") or [])
        entry["validity"] = tool_result.get("validity")
    if tool_result.get("contract_no"):
        entry["contract_no"] = tool_result["contract_no"]
    return entry


def _arguments_query(arguments: Any) -> str:
    """取工具入参里的 query 做恢复事件摘要（只读，不把入参写回 prompt）。"""
    try:
        value = json.loads(arguments) if isinstance(arguments, str) else arguments
    except (TypeError, ValueError):
        return ""
    if isinstance(value, dict):
        return str(value.get("query") or "")[:200]
    return ""


def draft_answer_text(draft: dict[str, Any], *, converged: bool = True) -> str:
    """草案产出后的确定性收尾摘要（预算收敛路径不再多花一轮模型调用）。

    只复述草案里已有的字段，不引入模型未产出的新结论；converged=True 时按验收要求
    明确写出「提前收敛 + 仍存在的缺口」。
    """
    plan = draft.get("plan") or {}
    ticket_id = draft.get("ticket_id") or "待分配"
    label = plan.get("root_cause_label") or "—"
    owner = plan.get("owner_role") or "—"
    sop = plan.get("sop_ref") or "—"
    actions = [str(item) for item in (plan.get("actions") or [])][:5]
    refs = [str(item) for item in (plan.get("evidence_refs") or [])]
    lines = [
        f"已生成整改草案 {ticket_id}（等待人工批准，批准前不会执行任何写动作）。",
        f"根因：{label}；责任角色：{owner}；SOP：{sop}。",
    ]
    if actions:
        lines.append("整改动作：" + "；".join(actions) + ("…" if len(plan.get("actions") or []) > 5 else ""))
    if refs:
        lines.append("证据引用：" + "、".join(refs[:6]) + (f" 等 {len(refs)} 条" if len(refs) > 6 else ""))
    if converged:
        lines.append(
            "说明：预算将尽，本轮已提前收敛。以上草案基于已取得的证据；"
            "尚未完成的交叉验证或补充取证仍属于证据缺口，需在人工审批前复核。"
        )
    return "\n".join(lines)


@dataclass
class LoopResult:
    answer_text: str = ""
    stop_reason: str = "max_iterations"
    iterations: int = 0
    tool_calls: list[dict] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)
    messages: list[dict] = field(default_factory=list)
    draft: dict | None = None
    # 诊断终态（diagnosis_mode=True）：ATTRIBUTE / ABSTAIN / CLARIFY / FLAG_PREMISE
    diagnosis: DiagnosisConclusion | None = None
    # 本轮实际工具返回的证据 ref 与 query_database 完整结果
    returned_evidence_refs: list[str] = field(default_factory=list)
    sql_results: list[dict] = field(default_factory=list)
    error: str | None = None
    pending_inputs: list[dict[str, Any]] = field(default_factory=list)
    # 批次 2：四类失败恢复的触发记录（type / iteration / tool / action / detail / summary）
    recoveries: list[dict[str, Any]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.stop_reason == "final_answer" and bool(self.answer_text)


def _default_model_fn(messages: list[dict], **kwargs: Any) -> LlmResponse:
    return chat_messages(messages, feature="agent", **kwargs)


def run_agent_loop(
    *,
    system: str,
    user: str,
    tool_names: Iterable[str],
    context: ToolContext | None = None,
    model_fn: ModelFn | None = None,
    max_iterations: int | None = None,
    on_event: EventFn | None = None,
    require_draft: bool = False,
    should_stop: Callable[[], bool] | None = None,
    deadline: float | None = None,
    recovery_enabled: bool = True,
    diagnosis_mode: bool = False,
) -> LoopResult:
    """执行「模型 → 工具 → 模型」循环直到模型给出最终答案或触发护栏。

    require_draft=True 时，未调用 create_ticket_draft 的纯文本回答不算完成，
    循环会把缺失项回喂给模型要求补齐，避免模型用一段叙述代替可复核的草案。
    should_stop 是取消探测：只在轮次之间与每次工具调用前检查，
    正在进行的模型/HTTP 调用不强行打断，等它回到安全边界再停。
    deadline 是整轮的 ``time.monotonic()`` 截止时间；到点后同样只在安全边界停止，
    落 ``stop_reason=timeout``，不把超时伪装成正常答案。
    recovery_enabled=False 是批次 2 的对照开关：跳过四类恢复分支，回到改造前的
    硬阈值行为（评测 runner 的 --no-recovery 用它复跑「改造前」口径）。
    diagnosis_mode=True 时启用四终态完成契约：证据充分时必须 create_ticket_draft，
    否则最终回答须为 ABSTAIN/CLARIFY/FLAG_PREMISE 的可解析 JSON；不使用叙述关键词判分。
    """
    context = context or ToolContext()
    max_iterations = max_iterations or settings.agent_max_iterations
    max_tool_calls = settings.agent_max_tool_calls
    token_budget = settings.token_budget
    available_tools = list(dict.fromkeys(tool_names))
    # 工具面白名单一次性写进上下文：执行器 before_tool hook 会再次强制，
    # 防止模型幻觉/被注入调用本轮未下发的 A 类工具。
    context.allowed_tools = tuple(available_tools)
    call_model = model_fn or _default_model_fn
    result = LoopResult(usage={"prompt_tokens": 0, "completion_tokens": 0, "latency_ms": 0, "model": ""})
    result.usage.update({"inner_prompt_tokens": 0, "inner_completion_tokens": 0})
    counted_inner_prompt = 0
    counted_inner_completion = 0
    messages: list[dict] = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]

    def emit(kind: str, payload: dict) -> None:
        if on_event is not None:
            on_event(kind, payload)

    def emit_recovery(
        kind: str,
        *,
        iteration: int,
        tool: str | None = None,
        action: str = "",
        detail: dict[str, Any] | None = None,
        summary: str = "",
    ) -> dict[str, Any]:
        event = {
            "type": kind,
            "label": RECOVERY_LABELS.get(kind, kind),
            "iteration": iteration,
            "tool": tool,
            "action": action,
            "detail": detail or {},
            "summary": summary or f"{RECOVERY_LABELS.get(kind, kind)}：{action}",
        }
        result.recoveries.append(event)
        emit("recovery", event)
        return event

    empty_responses = 0
    tools_locked = False
    pending_seen: set[str] = set()
    # 连续相同失败：key 是 (工具名, reason)；成功调用会清空 streak
    last_failure_key: tuple[str, str] | None = None
    failure_streak = 0
    legacy_failure_counts: dict[tuple[str, str], int] = {}
    schema_attempts: dict[str, int] = {}
    empty_retry_used: set[str] = set()
    disabled_tools: set[str] = set()
    # 预算将尽恢复
    convergence_active = False
    convergence_rounds = 0

    for iteration in range(1, max_iterations + 1):
        if should_stop is not None and should_stop():
            result.stop_reason = "cancelled"
            break
        if deadline is not None and time.monotonic() >= deadline:
            result.stop_reason = "timeout"
            result.error = "本轮执行超过整轮时限，已停止；请缩小问题范围后重试。"
            break
        result.iterations = iteration
        tokens_used = int(result.usage.get("prompt_tokens") or 0) + int(
            result.usage.get("completion_tokens") or 0
        )
        remaining_iterations = max_iterations - iteration
        remaining_tool_calls = max_tool_calls - len(result.tool_calls)
        at_iteration_cap = iteration == max_iterations
        budget_exhausted = remaining_tool_calls <= 0
        force_final = at_iteration_cap or tools_locked or budget_exhausted
        restrict_to_draft = False
        terminal_hint = (
            " 若无法产出整改草案，必须按完成契约输出 ABSTAIN/CLARIFY/FLAG_PREMISE 的结构化 JSON 终态，不得硬猜。"
            if diagnosis_mode else ""
        )

        if convergence_active and not force_final:
            can_retry_draft = (
                require_draft
                and result.draft is None
                and convergence_rounds < CONVERGE_RESTRICTED_ROUNDS
                and CONVERGE_TOOL in available_tools
            )
            if can_retry_draft:
                # 上一轮收敛未产出草案：再给一次收窄工具面的机会
                restrict_to_draft = True
            else:
                force_final = True

        if force_final:
            if at_iteration_cap:
                messages.append({
                    "role": "user",
                    "content": (
                        "这是最后一轮，已不能再调用工具。请直接用简体中文输出最终结论，"
                        "不要输出任何工具调用标记或 JSON 调用片段。" + terminal_hint
                    ),
                })
            elif convergence_active:
                messages.append({
                    "role": "user",
                    "content": (
                        "预算收敛：已不能再调用工具。请直接基于已有证据输出简体中文最终结论，"
                        "并明确说明尚未验证的证据缺口；不要输出任何工具调用标记或 JSON 调用片段。"
                        + terminal_hint
                    ),
                })
            elif recovery_enabled:
                messages.append({
                    "role": "user",
                    "content": (
                        "已不能再调用工具。请直接基于已有证据输出简体中文最终结论；"
                        "若关键信息不足，请向用户说明需要补充什么，不要编造。"
                        "此前已完成的工具结果仍然有效。" + terminal_hint
                    ),
                })
        elif recovery_enabled and not convergence_active:
            pressure: str | None = None
            if remaining_iterations <= BUDGET_ITERATION_REMAINING:
                pressure = "iterations"
            elif remaining_tool_calls <= BUDGET_TOOL_CALL_REMAINING:
                pressure = "tool_calls"
            elif token_budget > 0 and tokens_used >= token_budget * BUDGET_TOKEN_RATIO:
                pressure = "tokens"
            if pressure is not None:
                convergence_active = True
                restrict_to_draft = (
                    require_draft and result.draft is None and CONVERGE_TOOL in available_tools
                )
                emit_recovery(
                    "budget_near",
                    iteration=iteration,
                    action="restrict_to_draft" if restrict_to_draft else "converge_now",
                    detail={
                        "reason": pressure,
                        "remaining_iterations": remaining_iterations,
                        "remaining_tool_calls": remaining_tool_calls,
                        "tokens_used": tokens_used,
                        "token_budget": token_budget,
                        "draft_present": result.draft is not None,
                        "restricted_tools": [CONVERGE_TOOL] if restrict_to_draft else [],
                    },
                    summary=(
                        f"预算将尽（{pressure}）：提前收敛"
                        + ("，工具面收窄为 create_ticket_draft" if restrict_to_draft else "")
                    ),
                )
                messages.append({
                    "role": "user",
                    "content": budget_near_message(
                        iteration=iteration,
                        remaining_iterations=remaining_iterations,
                        remaining_tool_calls=remaining_tool_calls,
                        tokens_used=tokens_used,
                        token_budget=token_budget,
                        require_draft=require_draft,
                        has_draft=result.draft is not None,
                    ) + terminal_hint,
                })

        if force_final:
            tool_payload = None
        elif restrict_to_draft:
            tool_payload = openai_tools([CONVERGE_TOOL])
        else:
            active_tools = [name for name in available_tools if name not in disabled_tools]
            if active_tools:
                tool_payload = openai_tools(active_tools)
            else:
                force_final = True
                tool_payload = None
                messages.append({
                    "role": "user",
                    "content": "已没有可用工具。请直接向用户说明当前限制与需要补充的输入，不要编造结论。",
                })

        try:
            response = call_model(messages, tools=tool_payload, tool_choice=None)
        except (LlmUnavailable, LlmCallError) as exc:
            result.stop_reason = "llm_unavailable"
            result.error = str(exc)
            break

        usage = result.usage
        usage["prompt_tokens"] += response.prompt_tokens
        usage["completion_tokens"] += response.completion_tokens
        usage["latency_ms"] += response.latency_ms
        usage["model"] = response.model
        if convergence_active:
            convergence_rounds += 1
        emit("model", {
            "iteration": iteration,
            "tool_call_count": len(response.tool_calls),
            **response.usage,
        })
        # 单次模型调用可能超过整轮 deadline；到点后不再采纳其答案或继续执行工具，
        # 否则 wall-clock 超时会被一次长响应“绕过”。
        if deadline is not None and time.monotonic() >= deadline:
            result.stop_reason = "timeout"
            result.error = "本轮执行超过整轮时限，已停止；请缩小问题范围后重试。"
            break

        assistant: dict[str, Any] = {"role": "assistant", "content": response.text or ""}
        if response.tool_calls:
            assistant["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {"name": tc.name, "arguments": tc.arguments},
                }
                for tc in response.tool_calls
            ]
        messages.append(assistant)

        if not response.tool_calls:
            text = response.text
            if text and looks_like_pseudo_tool_call(text):
                # 模型把工具调用写成了文本：不是答案，回喂要求重写
                messages.append({
                    "role": "user",
                    "content": "上一条回复是工具调用标记而不是答案。请只用自然语言给出结论。",
                })
                continue
            if diagnosis_mode and text:
                conclusion = parse_diagnosis_conclusion(text)
                if result.draft is not None:
                    # ATTRIBUTE：草案为权威结果，最终叙述只作总结。
                    result.diagnosis = diagnosis_from_plan((result.draft or {}).get("plan") or {})
                    result.stop_reason = "final_answer"
                    result.answer_text = text
                    break
                if conclusion is not None:
                    conclusion.evidence_refs = [
                        ref for ref in conclusion.evidence_refs if ref in context.seen_evidence_refs
                    ]
                    result.diagnosis = conclusion
                    result.stop_reason = "final_answer"
                    result.answer_text = text
                    break
                if not force_final:
                    messages.append({
                        "role": "user",
                        "content": (
                            "尚未形成有效的诊断终态。请满足以下之一：\n"
                            "- 证据充分：调用 create_ticket_draft 产出 FrozenPlan（root_cause_label 填机制 ID，"
                            "evidence_refs 只用本轮工具实际返回的业务 ref）；\n"
                            "- 证据不足/缺少关键输入/前提有误：最终回答只输出可解析 JSON，"
                            "disposition 为 ABSTAIN、CLARIFY 或 FLAG_PREMISE（CLARIFY 带 question，其余带 reason）。\n"
                            "不要用普通叙述代替结构化终态。"
                        ),
                    })
                    continue
                result.stop_reason = "diagnosis_terminal_missing"
                result.answer_text = text
                result.error = "未按完成契约形成结构化诊断终态（ATTRIBUTE 草案或 ABSTAIN/CLARIFY/FLAG_PREMISE JSON）"
                break
            if text and require_draft and result.draft is None and not force_final:
                messages.append({
                    "role": "user",
                    "content": (
                        "尚未产出整改草案。请先调用 create_ticket_draft 提交 FrozenPlan，"
                        "再给结论；不要用叙述代替草案。"
                    ),
                })
                continue
            if text:
                result.stop_reason = "final_answer"
                result.answer_text = text
                break
            empty_responses += 1
            if empty_responses >= 2:
                result.stop_reason = "circuit_breaker"
                result.error = "模型连续返回空响应，熔断转人工澄清"
                break
            continue
        empty_responses = 0

        if force_final and response.tool_calls and recovery_enabled:
            # tools=None 仍被兼容端点吐成 tool_calls：不执行；额度已尽则按旧语义止于 tool_call_limit
            if remaining_tool_calls <= 0:
                result.stop_reason = "tool_call_limit"
                result.error = f"工具调用超过上限 {max_tool_calls}"
                break
            messages.append({
                "role": "user",
                "content": (
                    "当前已不能再调用工具。请直接输出简体中文最终结论，不要输出任何工具调用标记。"
                    + terminal_hint
                ),
            })
            continue

        converge_only = restrict_to_draft
        blocked_by_budget = False
        for index, call in enumerate(response.tool_calls):
            if should_stop is not None and should_stop():
                result.stop_reason = "cancelled"
                break
            if deadline is not None and time.monotonic() >= deadline:
                result.stop_reason = "timeout"
                result.error = "本轮执行超过整轮时限，已停止；请缩小问题范围后重试。"
                break
            if len(result.tool_calls) >= max_tool_calls:
                if not recovery_enabled:
                    result.stop_reason = "tool_call_limit"
                    result.error = f"工具调用超过上限 {max_tool_calls}"
                    break
                # 预算在批内用尽：跳过剩余调用，但必须补齐对应 tool 消息，
                # 才能让下一轮（已无工具）的 messages 仍是合法对话。
                for skipped in response.tool_calls[index:]:
                    messages.append({
                        "role": "tool",
                        "tool_call_id": skipped.id,
                        "name": skipped.name,
                        "content": json.dumps(
                            {
                                "ok": False,
                                "reason": "工具调用预算已用尽，本次调用未执行；请基于已有证据直接给出最终结论并说明缺口。",
                            },
                            ensure_ascii=False,
                        ),
                    })
                tools_locked = True
                blocked_by_budget = True
                emit_recovery(
                    "budget_near",
                    iteration=iteration,
                    tool=call.name,
                    action="exhausted_skip_tools",
                    detail={
                        "remaining_tool_calls": 0,
                        "tool_call_limit": max_tool_calls,
                        "skipped": [item.name for item in response.tool_calls[index:]],
                    },
                    summary=f"工具调用额度已用尽，跳过 {call.name} 等 {len(response.tool_calls) - index} 个调用，下一轮强制收尾",
                )
                break
            if converge_only and call.name != CONVERGE_TOOL:
                tool_result = {
                    "ok": False,
                    "reason": "预算将尽：本轮只允许调用 create_ticket_draft，请立即基于已有证据产出整改草案。",
                    "retryable": True,
                    "traceId": "",
                }
                rejected_here = True
            elif call.name in disabled_tools:
                tool_result = {
                    "ok": False,
                    "reason": f"工具 {call.name} 已因连续相同失败停用；请使用替代工具或向用户说明限制。",
                    "retryable": False,
                    "traceId": "",
                }
                rejected_here = True
            elif call.name not in available_tools:
                # 模型可能幻觉/被注入出本轮 schema 未下发的 A 类工具。即使
                # executor 的 before_tool hook 也会拦截，这里先拒绝可避免把
                # 越界调用计入恢复统计或错误地触发降级。
                tool_result = {
                    "ok": False,
                    "reason": f"工具 {call.name} 不在本轮工具面，未执行；请只用当前可用工具或向用户说明限制。",
                    "retryable": False,
                    "traceId": "",
                }
                rejected_here = True
            else:
                tool_result = execute_tool(call.name, call.arguments, context=context)
                rejected_here = False
            record = {
                "iteration": iteration,
                "name": call.name,
                "arguments": call.arguments,
                "ok": bool(tool_result.get("ok")),
                "reason": tool_result.get("reason"),
                "empty": is_empty_result(call.name, tool_result),
                "traceId": tool_result.get("traceId"),
            }
            if call.name == "search_experience":
                record["experience_usage"] = (
                    context.experience_events[-1] if context.experience_events else {}
                )
            if call.name == "query_database":
                for key in (
                    "status", "query_id", "row_count", "truncated", "attempt_count",
                    "error_reason", "dataset_version", "data_as_of", "sql",
                ):
                    if key in tool_result:
                        record[key] = tool_result.get(key)
            if call.name == "query_metric" and tool_result.get("ok"):
                record["result_summary"] = {
                    key: tool_result.get(key)
                    for key in (
                        "metric_id", "total", "slices", "others_share", "agg", "raw_ref",
                    )
                    if key in tool_result
                }
            if call.name in {"search_contract_clauses", "calculate_contract_compensation"}:
                record["contract_citations"] = tool_result.get("citations", [])
                record["ticket_refs"] = tool_result.get("ticket_refs", [])
            if call.name in {"search_contract_clauses", "search_policy_chunks"}:
                record["citations"] = tool_result.get("citations", [])
                record["chunk_ids"] = [
                    citation.get("chunk_id")
                    for citation in record["citations"]
                    if isinstance(citation, dict) and citation.get("chunk_id")
                ]
                record["retrieval_metadata"] = tool_result.get("metadata", {})
            elif call.name == "search_knowledge":
                record["chunk_ids"] = [
                    hit.get("chunk_id")
                    for hit in tool_result.get("hits", [])
                    if isinstance(hit, dict) and hit.get("chunk_id")
                ]
                record["knowledge_citations"] = [
                    {
                        "source": "knowledge",
                        "ref": str(hit.get("doc_id") or ""),
                        "doc_id": hit.get("doc_id"),
                        "title": str(hit.get("title") or ""),
                        "snippet": str(hit.get("body") or "")[:240],
                        "category": str(hit.get("kind") or ""),
                        "channel": str(hit.get("channel") or ""),
                        "evidence_refs": list(hit.get("evidence_refs") or [])[:5],
                    }
                    for hit in (tool_result.get("hits") or [])[:5]
                    if isinstance(hit, dict) and hit.get("doc_id")
                ]
                record["retrieval_metadata"] = {
                    "channels": tool_result.get("channels"),
                    "rerank": tool_result.get("rerank"),
                }
            elif call.name == "fetch_evidence_doc" and tool_result.get("ok"):
                record["fetched_evidence"] = [
                    {
                        "source": "evidence",
                        "ref": tool_result.get("ref") or "",
                        "doc_id": tool_result.get("doc_id"),
                        "title": "证据原文",
                        "snippet": str(tool_result.get("text") or "")[:240],
                    }
                ]
            result.tool_calls.append(record)
            if call.name == "create_ticket_draft" and tool_result.get("ok"):
                result.draft = tool_result
            messages.append({
                "role": "tool",
                "tool_call_id": call.id,
                "name": call.name,
                "content": fit_tool_result(tool_result, settings.agent_tool_result_chars),
            })
            emit("tool", {**record, "result_preview": json.dumps(tool_result, ensure_ascii=False)[:400]})

            if rejected_here:
                # 预算收窄/停用工具后的调用被本地拒绝：不计入连续失败，也不触发其他恢复
                continue

            if _is_needs_input(tool_result):
                for name in tool_result.get("missing_inputs") or []:
                    if name in pending_seen:
                        continue
                    pending_seen.add(name)
                    result.pending_inputs.append(
                        _pending_input_entry(name, tool_result)
                    )
                messages.append({
                    "role": "user",
                    "content": (
                        "工具返回待补充输入（NEEDS_INPUT），这不是可重试错误："
                        "不要再次调用工具或换参数重试。请直接面向用户说明缺少什么输入，"
                        "并列出工具给出的可选值（若 tools 结果里有 suggestions/validity）；"
                        "不要编造条款内容或数值。"
                    ),
                })
                tools_locked = True
            elif not tool_result.get("ok"):
                reason = str(tool_result.get("reason") or tool_result.get("status") or "failed")
                if recovery_enabled and reason.startswith(SCHEMA_FAIL_PREFIXES):
                    schema_attempts[call.name] = schema_attempts.get(call.name, 0) + 1
                    emit_recovery(
                        "schema_error",
                        iteration=iteration,
                        tool=call.name,
                        action="feedback_compressed_error",
                        detail={
                            "error": compress_schema_error(reason),
                            "attempt": schema_attempts[call.name],
                        },
                        summary=f"{call.name} 参数校验失败：已把压缩后的 schema 错误回喂模型修正",
                    )
                    messages.append({
                        "role": "user",
                        "content": schema_recovery_message(call.name, reason),
                    })
                if recovery_enabled:
                    key = (call.name, reason)
                    if key == last_failure_key:
                        failure_streak += 1
                    else:
                        last_failure_key = key
                        failure_streak = 1
                    if failure_streak >= 2 and call.name not in disabled_tools:
                        disabled_tools.add(call.name)
                        fallback = choose_fallback(call.name, available_tools, disabled_tools)
                        emit_recovery(
                            "repeated_failure",
                            iteration=iteration,
                            tool=call.name,
                            action="degrade_tool" if fallback else "clarify_user",
                            detail={
                                "reason": reason[:200],
                                "fallback_tool": fallback,
                                "failure_streak": failure_streak,
                            },
                            summary=(
                                f"{call.name} 连续两次相同失败："
                                + (f"停用并降级到 {fallback}" if fallback else "无可用替代，转用户澄清")
                            ),
                        )
                        messages.append({
                            "role": "user",
                            "content": repeated_failure_message(call.name, reason, fallback),
                        })
                        if fallback is None:
                            tools_locked = True
                else:
                    # 改造前行为：失败次数累计不重置，连续两次相同失败后锁工具面
                    legacy_key = (call.name, reason)
                    legacy_failure_counts[legacy_key] = legacy_failure_counts.get(legacy_key, 0) + 1
                    if legacy_failure_counts[legacy_key] >= 2:
                        messages.append({
                            "role": "user",
                            "content": (
                                f"工具 {call.name} 已连续返回相同失败（{reason}），"
                                "重试不会改变结果。请停止调用工具，直接用简体中文向用户说明"
                                "当前限制，或请用户补充所需输入。"
                            ),
                        })
                        tools_locked = True
            else:
                if recovery_enabled:
                    last_failure_key = None
                    failure_streak = 0
                if recovery_enabled and is_empty_result(call.name, tool_result):
                    query = _arguments_query(call.arguments)
                    if call.name not in empty_retry_used:
                        empty_retry_used.add(call.name)
                        emit_recovery(
                            "empty_result",
                            iteration=iteration,
                            tool=call.name,
                            action="retry_once",
                            detail={"query": query, "empty": True},
                            summary=f"{call.name} 结果为空：要求改写查询或切换策略，只重试一次",
                        )
                        messages.append({
                            "role": "user",
                            "content": empty_result_message(call.name, retry_available=True),
                        })
                    else:
                        disabled_tools.add(call.name)
                        emit_recovery(
                            "empty_result",
                            iteration=iteration,
                            tool=call.name,
                            action="stop_retry",
                            detail={"query": query, "empty": True, "retry_used": True},
                            summary=f"{call.name} 再次为空：重试额度用完，停用该工具并转向其他证据来源",
                        )
                        messages.append({
                            "role": "user",
                            "content": empty_result_message(call.name, retry_available=False),
                        })

        # Text2SQL 的 inner LLM 用量也计入整轮 token 预算（保留 inner_* 明细）；
        # 否则主循环预算会漏掉最贵的一类工具调用。
        inner_prompt = int(getattr(context, "inner_prompt_tokens", 0) or 0)
        inner_completion = int(getattr(context, "inner_completion_tokens", 0) or 0)
        delta_prompt = inner_prompt - counted_inner_prompt
        delta_completion = inner_completion - counted_inner_completion
        if delta_prompt or delta_completion:
            result.usage["prompt_tokens"] += delta_prompt
            result.usage["completion_tokens"] += delta_completion
            result.usage["inner_prompt_tokens"] += delta_prompt
            result.usage["inner_completion_tokens"] += delta_completion
            counted_inner_prompt = inner_prompt
            counted_inner_completion = inner_completion

        if result.stop_reason in {"tool_call_limit", "cancelled", "timeout"}:
            break
        if blocked_by_budget and iteration == max_iterations:
            break
        if int(usage["prompt_tokens"]) + int(usage["completion_tokens"]) > token_budget:
            result.stop_reason = "budget"
            result.error = f"token 超出预算 {token_budget}"
            break
        if convergence_active and require_draft and result.draft is not None:
            # 预算收敛路径：草案即任务完成标志，用确定性摘要替代再花一轮模型写总结。
            result.answer_text = draft_answer_text(result.draft, converged=True)
            result.stop_reason = "final_answer"
            break

    if diagnosis_mode and result.draft is not None:
        plan = (result.draft or {}).get("plan") or {}
        if plan:
            result.diagnosis = diagnosis_from_plan(plan)
    result.returned_evidence_refs = sorted(context.seen_evidence_refs)
    result.sql_results = list(context.sql_results)
    result.messages = messages
    emit("stop", {"stop_reason": result.stop_reason, "iterations": result.iterations, "error": result.error})
    return result
