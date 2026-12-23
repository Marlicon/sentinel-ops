"""Agent 失败恢复的判定与文案（批次 2）。

四类失败与对应动作（状态机与预算在 app.agent.loop）：

- ``empty_result``：工具调用成功但结果为空（0 命中 / 0 行）→ 回喂一句「空结果不是无异常」，
  要求模型改写查询或切换检索策略后重试一次；同一工具再次为空则停止重试、转向其他工具。
- ``schema_error``：参数校验失败 → 把压缩后的 schema 错误回喂模型，只修正出错字段。
- ``budget_near``：轮次 / 工具调用 / token 预算任一项将尽 → 提前收敛；缺草案时把下一轮
  工具面收窄到 create_ticket_draft，最终回答必须说明证据缺口。
- ``repeated_failure``：连续两次相同失败 → 停用该工具并降级到可用替代工具；
  没有替代工具时锁定工具面，转用户澄清，之前成功的工具调用与证据原样保留。

本模块只做纯判定与文案，不碰模型与状态；因此可以单测。
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

RECOVERY_LABELS: dict[str, str] = {
    "empty_result": "空结果重试",
    "schema_error": "参数纠错",
    "budget_near": "预算收敛",
    "repeated_failure": "连续失败降级",
}

# 连续相同失败后的替代工具候选（按顺序取第一个仍在本次任务工具面里的）。
# 只做同能力圈的降级：检索换检索、查数换查数/只读 SQL、口径发现换维度发现。
FALLBACK_TOOLS: dict[str, tuple[str, ...]] = {
    "search_knowledge": ("search_policy_chunks", "search_contract_clauses"),
    "search_policy_chunks": ("search_knowledge",),
    "search_contract_clauses": ("search_knowledge",),
    "query_metric": ("run_sql_readonly", "search_knowledge"),
    "drill_dimension": ("query_metric",),
    "compare_period": ("query_metric",),
    "get_metric_definition": ("list_dimensions",),
    "list_dimensions": ("get_metric_definition",),
    "fetch_evidence_doc": ("search_knowledge",),
    "calculate_contract_compensation": ("search_contract_clauses",),
    "run_sql_readonly": ("query_metric",),
}

RETRIEVAL_TOOLS = frozenset({"search_knowledge", "search_policy_chunks", "search_contract_clauses"})
CONVERGE_TOOL = "create_ticket_draft"


def is_empty_result(name: str, result: Any) -> bool:
    """工具「成功但结果为空」的判定；失败（ok=false）不算空结果，另有恢复分支。"""
    if not isinstance(result, dict) or not result.get("ok"):
        return False
    # 经验为空/被禁用、SQL 查询 0 行都是合法结果：不触发「空结果==没有异常」的通用重试。
    if name in {"search_experience", "query_database"}:
        return False
    if name == "search_knowledge":
        return int(result.get("hit_count") or 0) == 0
    if name in {"search_policy_chunks", "search_contract_clauses"}:
        if result.get("hit_count") is not None:
            return int(result.get("hit_count") or 0) == 0
        return not (result.get("hits") or result.get("citations"))
    if name == "query_metric":
        return not (result.get("slices") or []) and float(result.get("total") or 0) == 0
    if name == "drill_dimension":
        return not (result.get("contributions") or [])
    if name == "compare_period":
        return not (result.get("rows") or [])
    if name == "run_sql_readonly":
        return int(result.get("row_count") or 0) == 0
    if name == "list_dimensions":
        return not (result.get("dimensions") or [])
    return False


def compress_schema_error(reason: Any, *, max_chars: int = 260) -> str:
    """把 Pydantic/校验器给出的错误压成一行：折叠空白、去掉前缀、限长。"""
    text = " ".join(str(reason or "").split())
    text = text.removeprefix("参数校验失败：")
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 1] + "…"


def schema_recovery_message(tool: str, reason: Any) -> str:
    compact = compress_schema_error(reason)
    return (
        f"参数校验未通过（{tool}）：{compact}。\n"
        "请只修正上述出错字段后重新调用同一工具，不要原样重发相同入参。"
        "若不确定允许的取值，先调用 list_dimensions / get_metric_definition 做能力发现。"
    )


def empty_result_message(tool: str, *, retry_available: bool = True) -> str:
    if retry_available:
        return (
            f"工具 {tool} 调用成功但结果为空（0 条）。空结果不等于「没有异常」。"
            "请改写查询（更短的关键词、去掉 kinds 等过滤条件）或切换检索策略后重试一次；"
            "不要把空结果当作证据下结论。"
        )
    return (
        f"工具 {tool} 再次返回空结果，重试额度已用完。请停止用同一工具重复空检索："
        "改用其他可用工具，或向用户说明当前证据缺口。"
    )


def choose_fallback(
    failed_tool: str,
    available_tools: Iterable[str],
    disabled_tools: Iterable[str] = (),
) -> str | None:
    available = set(available_tools)
    disabled = set(disabled_tools)
    for candidate in FALLBACK_TOOLS.get(failed_tool, ()):
        if candidate in available and candidate not in disabled:
            return candidate
    return None


def repeated_failure_message(tool: str, reason: Any, fallback: str | None) -> str:
    compact = " ".join(str(reason or "").split())[:160]
    if fallback:
        return (
            f"工具 {tool} 已连续两次相同失败（{compact}），已停用该工具。"
            f"请改用可用替代工具 {fallback} 继续，或基于此前已成功获取的证据向用户说明限制并请其补充输入。"
            "此前已完成的工具结果仍然有效，请保留引用，不要编造未取到的数据。"
        )
    return (
        f"工具 {tool} 已连续两次相同失败（{compact}），且没有可用的替代工具，已停止调用工具。"
        "请直接用简体中文向用户说明当前限制、需要补充哪些输入，并保留此前已成功取得的证据与结论。"
    )


def budget_near_message(
    *,
    iteration: int,
    remaining_iterations: int,
    remaining_tool_calls: int,
    tokens_used: int,
    token_budget: int,
    require_draft: bool,
    has_draft: bool,
) -> str:
    head = (
        f"预算将尽（第 {iteration} 轮；剩余 {remaining_iterations} 轮 / "
        f"{remaining_tool_calls} 次工具调用 / 已用 {tokens_used} 共 {token_budget} token）。"
    )
    if require_draft and not has_draft:
        return (
            head + "请立即收敛：本轮只允许调用 create_ticket_draft，"
            "基于已有证据产出整改草案，不要再检索、下钻或对比。"
            "若证据不足以确认某个字段，在草案后的总结中如实说明缺口，禁止编造。"
        )
    return (
        head + "请立即收敛：不要再调用工具，直接给出最终结论；"
        "必须说明仍有哪些证据缺口或未验证的推断，禁止编造未取到的数据。"
    )
