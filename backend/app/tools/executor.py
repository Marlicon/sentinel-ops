"""模型工具调用的统一执行入口（整改 R1）。

职责：A 类白名单、Pydantic 参数校验、统一错误语义、防泄漏上下文透传。
模型永远拿不到写工具（B 类），任何校验/执行失败都以结构化 reason 返回，
由模型决定改参数、换工具或澄清，而不是让异常炸断 agent loop。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError

from app.agent.hooks import hook_registry
from app.common.errors import new_trace_id
from app.contracts.retrieval import ContractPrincipal
from app.tools import actions, evidence, metrics, sql
from app.tools.contracts import calculate_contract_compensation, search_contract_clauses
from app.tools.knowledge import search_knowledge
from app.tools.knowledge import search_policy_chunks as search_policy_chunks_tool
from app.tools.registry import tool_spec
from app.tools.schema import ARGS_MODELS


@dataclass
class ToolContext:
    """一次任务的工具执行上下文；防泄漏与行级权限在这里注入。"""

    session_id: str = ""
    turn_id: int = 0
    trace_id: str = ""
    holdout_family: str | None = None
    case_id: str | None = None
    scope: dict[str, str] = field(default_factory=dict)
    contract_principal: ContractPrincipal | None = None
    # 运行态身份/模式（由 agent_node 从会话与 settings 注入，executor 二次校验）
    roles: tuple[str, ...] = ()
    full_mode: bool = False
    data_source: str = "snapshot"
    query_db_enabled: bool = False
    project_one_token: str | None = None
    # 经验回流：无经验臂通过 disabled 显式禁用；离线验收不写业务使用计数
    experience_disabled: bool = False
    experience_record_usage: bool = True
    experience_events: list[dict[str, Any]] = field(default_factory=list)
    # 本轮实际工具返回的证据 ref（只读工具输出收集，经验卡不算证据）
    seen_evidence_refs: set[str] = field(default_factory=set)
    # 本轮下发给模型的工具白名单；由 loop / compose 在执行前写入。
    # None 仅兼容直接调用工具函数的离线/单测场景；生产在线路径始终显式传入。
    allowed_tools: tuple[str, ...] | None = None
    enforce_evidence_refs: bool = False
    # Text2SQL 完整结果与可选测试注入（模型只拿紧凑视图）
    sql_results: list[dict[str, Any]] = field(default_factory=list)
    text2sql_model_fn: Any = None
    text2sql_sql_executor: Any = None
    # Text2SQL 内层 LLM 用量（由工具写入、loop 并入整轮 token 预算）
    inner_prompt_tokens: int = 0
    inner_completion_tokens: int = 0
    # 取消探测：传给 Text2SQL 内层，在模型/上游调用边界协作停止
    cancel_probe: Any = None

    def exclude_case_ids(self) -> set[str] | None:
        """当前归因对象自身的案例卡必须在检索层剔除。"""
        return {self.case_id} if self.case_id else None


def reject(reason: str, *, retryable: bool = False) -> dict:
    return {
        "ok": False,
        "reason": reason,
        "retryable": retryable,
        "traceId": new_trace_id(),
        "layer": "tool",
    }


def _compact_reason(exc: ValidationError) -> str:
    parts = [
        f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}"
        for err in exc.errors()[:4]
    ]
    return "参数校验失败：" + "；".join(parts)


def _call(name: str, args: Any, context: ToolContext) -> dict:
    if name == "query_metric":
        summary = metrics.query_metric(args)
        return {"ok": True, **summary.model_dump(), "traceId": new_trace_id()}
    if name == "drill_dimension":
        result = metrics.drill_dimension(args, parent_path=args.parent_path)
        return {"ok": True, **result, "traceId": new_trace_id()}
    if name == "compare_period":
        result = metrics.compare_period(**args.model_dump())
        return {"ok": True, **result, "traceId": new_trace_id()}
    if name == "list_dimensions":
        result = metrics.list_dimensions(
            scope=args.scope, metric_id=args.metric_id
        )
        if args.subtree:
            result["dimensions"] = [
                d for d in result["dimensions"] if d["subtree"] == args.subtree
            ]
        return {"ok": True, **result, "traceId": new_trace_id()}
    if name == "get_metric_definition":
        result = metrics.get_metric_definition(metric_id=args.metric_id, metric_name=args.metric_name)
        return {"ok": "error" not in result, **result, "traceId": new_trace_id()}
    if name == "fetch_evidence_doc":
        result = evidence.fetch_evidence_doc(args, holdout_family=context.holdout_family)
        return {"ok": bool(result.get("found")), **result}
    if name == "create_ticket_draft":
        if not args.session_id:
            args = args.model_copy(update={"session_id": context.session_id})
        if context.enforce_evidence_refs:
            refs = list(args.plan.evidence_refs or [])
            invalid = [ref for ref in refs if ref not in context.seen_evidence_refs]
            if invalid:
                return reject(
                    "证据引用必须来自本轮工具实际返回的 ref；以下 ref 本轮未返回："
                    + "、".join(invalid[:6])
                    + "。请先用 query_metric/drill_dimension/fetch_evidence_doc 等实际取证，或按完成契约弃权/澄清。",
                    retryable=True,
                )
        draft = actions.create_ticket_draft(args)
        # 回传冻结计划原文：编排层做 HITL 批准与 digest 校验时不能再从台账反解；
        # digest 一律以服务端落库值为准，模型提交的原始 digest 不可信
        plan = dict(draft.get("plan") or args.plan.model_dump())
        if draft.get("plan_digest"):
            plan["digest"] = draft["plan_digest"]
        return {"ok": True, **draft, "plan": plan}
    if name == "get_ticket_status":
        result = actions.get_ticket_status(args)
        return {"ok": bool(result.get("found")), **result}
    if name == "run_sql_readonly":
        if not args.scope_region and context.scope.get("region"):
            args = args.model_copy(update={"scope_region": context.scope["region"]})
        return sql.run_sql_readonly(args)
    if name == "search_knowledge":
        return search_knowledge(
            args,
            holdout_family=context.holdout_family,
            exclude_case_ids=context.exclude_case_ids(),
        )
    if name == "search_experience":
        from app.tools.experience import search_experience

        return search_experience(args, context)
    if name == "query_database":
        if not (
            context.query_db_enabled
            and context.full_mode
            and context.data_source == "project_one"
            and "OPS_ADMIN" in context.roles
            and bool(context.project_one_token)
        ):
            return reject(
                "query_database 仅对 full 模式 + data_source=project_one 的已登录 OPS_ADMIN、"
                "且当前用户项目一 token 可用时开放；当前上下文不可用，请改用其他工具或向用户说明限制。",
                retryable=False,
            )
        from app.tools.text2sql import execute_query_database

        return execute_query_database(args, context)
    if name == "generate_report":
        from app.tools.report import generate_report

        return generate_report(args, context)
    if name == "search_policy_chunks":
        return search_policy_chunks_tool(args, context)
    if name == "search_contract_clauses":
        return search_contract_clauses(args, context)
    if name == "calculate_contract_compensation":
        return calculate_contract_compensation(args, context)
    return reject(f"未实现的工具: {name}")


def execute_tool(name: str, arguments: dict | str | None, *, context: ToolContext | None = None) -> dict:
    """校验并执行一次模型工具调用；永不向模型抛异常。"""
    context = context or ToolContext()
    spec = tool_spec(name)
    if spec is None or spec.layer != "A" or name not in ARGS_MODELS:
        return reject(f"工具不可调用: {name}；写动作由人工批准后由编排层执行")

    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments) if arguments.strip() else {}
        except json.JSONDecodeError:
            return reject("工具入参不是合法 JSON", retryable=True)
    if not isinstance(arguments, dict):
        return reject("工具入参必须是对象", retryable=True)

    try:
        args = ARGS_MODELS[name].model_validate(arguments)
    except ValidationError as exc:
        return reject(_compact_reason(exc), retryable=True)

    # before_tool 钩子：策略/工具面检查在参数校验之后、任何执行副作用之前。
    # 钩子异常或拒绝都返回结构化 reason，绝不进入 _call。
    hook_rejection = hook_registry.run_before(name, args.model_dump(mode="json"), context)
    if hook_rejection is not None:
        return hook_rejection

    try:
        result = _call(name, args, context)
    except Exception as exc:  # noqa: BLE001 - 工具失败统一回结构化 reason，主链路不中断
        return reject(f"{type(exc).__name__}: {exc}")
    if not isinstance(result, dict):
        return reject("工具返回值不是对象")
    # after_tool 钩子：证据收集、脱敏等后处理；后置钩子失败按工具失败处理。
    return hook_registry.run_after(name, args.model_dump(mode="json"), result, context)
