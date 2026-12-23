"""唯一在线 Agent 运行时入口。

收口后只有一条路径：Router → LangGraph agentic 图 → 模型工具循环。
没有「有 Key 走 Agent、没 Key 走规则图」的分叉；无模型能力时明确报错
``LLM_NOT_CONFIGURED``，不返回规则拼装的假答案。确定性归因仅作为显式规则引擎
（``app.attribution.engine``）供离线基线、影响面图谱与规则草案使用。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from app.agent.agentic_graph import run_agentic_task
from app.common.errors import ApiError
from app.domain.agent import AgentState
from app.llm.client import enabled

LLM_NOT_CONFIGURED_REASON = "LLM_NOT_CONFIGURED"
LLM_NOT_CONFIGURED_MESSAGE = (
    "未配置可用的 Agent 模型（SENTINEL_LLM_API_KEY 为空或 SENTINEL_LLM_USE_FOR_AGENT=false），"
    "在线任务不可用。离线确定性评测请直接运行 eval/attribution_eval.py，不经过本入口。"
)


def agent_model_ready() -> bool:
    return enabled("agent")


def require_agent_model() -> None:
    """无模型能力时在入口显式失败；模型调用期错误仍由 loop 落 failed 状态。"""
    if not agent_model_ready():
        raise ApiError(
            LLM_NOT_CONFIGURED_REASON,
            LLM_NOT_CONFIGURED_MESSAGE,
            status_code=503,
            retryable=False,
            layer="模型",
        )


def run_task(
    text: str,
    session_id: str | None = None,
    on_trace: Callable[[Any], None] | None = None,
    model_fn: Callable[..., Any] | None = None,
    holdout_family: str | None = None,
    case_id: str | None = None,
    history: list[dict] | None = None,
    turn: int | None = None,
    thread_id: str | None = None,
    prior_state: AgentState | None = None,
    cancel_event: object | None = None,
    scope_update: Mapping[str, str | None] | None = None,
    on_delta: Callable[[str], None] | None = None,
) -> AgentState:
    """在线任务统一入口；测试可通过 ``model_fn`` 注入脚本化模型。

    所有 API/会话调用只经这里进入 agentic 图。无模型（且未注入 model_fn）时
    直接抛 ``LLM_NOT_CONFIGURED``，不再静默回退到旧确定性图。
    """
    if model_fn is None:
        require_agent_model()
    return run_agentic_task(
        text,
        session_id,
        on_trace=on_trace,
        model_fn=model_fn,
        holdout_family=holdout_family,
        case_id=case_id,
        history=history,
        turn=turn,
        thread_id=thread_id,
        prior_state=prior_state,
        cancel_event=cancel_event,
        scope_update=scope_update,
        on_delta=on_delta,
    )
