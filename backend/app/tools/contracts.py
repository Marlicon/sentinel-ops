"""Contract retrieval and compensation tools with server-side authorization context."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.common.errors import new_trace_id
from app.contracts.calculator import calculate_contract_compensation as calculate
from app.contracts.retrieval import (
    ContractPrincipal,
    configured_demo_principal,
)
from app.contracts.retrieval import (
    search_contract_clauses as search,
)
from app.tools.schema import CalculateContractCompensationArgs, SearchContractArgs

if TYPE_CHECKING:
    from app.tools.executor import ToolContext


def _reject(reason: str, *, retryable: bool = False) -> dict[str, Any]:
    return {
        "ok": False,
        "reason": reason,
        "retryable": retryable,
        "traceId": new_trace_id(),
        "layer": "tool",
    }


def _contract_window(contract_no: str | None) -> tuple[dict[str, str] | None, list[str]]:
    """合同有效期与可选业务日期建议；查询失败时返回空，不阻断工具主流程。"""
    if not contract_no:
        return None, []
    try:
        from app.contracts.service import get_store

        store = get_store()
        document = store.get_document(contract_no)
        if not document:
            return None, []
        versions = [
            item
            for item in store.list_versions(document["document_id"])
            if item.get("parse_status") == "PARSED"
            and item.get("effective_from")
            and item.get("effective_to")
        ]
    except Exception:  # noqa: BLE001 - 提示信息是增强项，失败不能影响主流程
        return None, []
    if not versions:
        return None, []
    validity = {
        "from": min(item["effective_from"] for item in versions),
        "to": max(item["effective_to"] for item in versions),
    }
    suggestions = sorted({item["effective_from"] for item in versions})
    return validity, suggestions


def _needs_business_date(context: ToolContext, requested: str | None) -> dict[str, Any]:
    """业务日期缺失：返回结构化待补充输入，让模型一次问清而不是反复重试。"""
    contract_no = context.scope.get("contract_no") or requested
    validity, suggestions = _contract_window(contract_no)
    if contract_no and validity:
        question = (
            f"请选择业务日期（{validity['from']} 至 {validity['to']} 内），"
            f"用于确定 {contract_no} 的适用版本。"
        )
    elif contract_no:
        question = f"请选择业务日期，用于确定 {contract_no} 的适用版本。"
    else:
        question = "请选择业务日期，用于确定合同适用版本。"
    return {
        "ok": False,
        "status": "NEEDS_INPUT",
        "reason": "需要业务日期",
        "message": question,
        "questions": [question],
        "missing_inputs": ["business_date"],
        "contract_no": contract_no,
        "validity": validity,
        "suggestions": suggestions,
        "retryable": False,
        "traceId": new_trace_id(),
        "layer": "tool",
    }


def _principal(context: ToolContext) -> ContractPrincipal | dict[str, Any]:
    principal = context.contract_principal or configured_demo_principal()
    if principal is None:
        return _reject(
            "合同演示授权未配置；请由服务端配置允许的 enterprise ID，不能从请求参数授权。"
        )
    return principal


def _selected_contract(
    context: ToolContext,
    requested: str | None,
) -> str | None | dict[str, Any]:
    selected = context.scope.get("contract_no")
    if selected and requested and requested != selected:
        return _reject("工具合同号与会话已选合同不一致；请先更新会话选择。", retryable=True)
    return selected or requested


def search_contract_clauses(args: SearchContractArgs, context: ToolContext) -> dict[str, Any]:
    principal = _principal(context)
    if isinstance(principal, dict):
        return principal
    business_date = context.scope.get("business_date")
    if not business_date:
        return _needs_business_date(context, args.contract_no)
    contract_no = _selected_contract(context, args.contract_no)
    if isinstance(contract_no, dict):
        return contract_no
    result = search(
        args.query,
        business_date,
        principal,
        contract_no=contract_no,
        top_n=args.top_n,
    )
    return {"ok": result["status"] == "OK", **result, "traceId": new_trace_id()}


def calculate_contract_compensation(
    args: CalculateContractCompensationArgs,
    context: ToolContext,
) -> dict[str, Any]:
    principal = _principal(context)
    if isinstance(principal, dict):
        return principal
    business_date = context.scope.get("business_date")
    if not business_date:
        return _needs_business_date(context, args.contract_no)
    contract_no = _selected_contract(context, args.contract_no)
    if isinstance(contract_no, dict):
        return contract_no
    if not contract_no:
        return {
            "ok": False,
            "status": "NEEDS_INPUT",
            "reason": "需要选择合同",
            "message": "请先选择合同。",
            "questions": ["本次测算适用哪份合同？"],
            "missing_inputs": ["contract_no"],
            "citations": [],
            "ticket_refs": [],
            "retryable": False,
            "traceId": new_trace_id(),
        }
    result = calculate(contract_no, business_date, args.unavailable_minutes, principal)
    return {"ok": result["status"] == "OK", **result, "traceId": new_trace_id()}
