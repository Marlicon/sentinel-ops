"""逐层 trace 回放与 6 类失败归因（L1 §4.7 / §6）。"""

from __future__ import annotations

from collections import Counter

from app.agent.run_state import run_state_store
from app.domain.agent import AgentState, RunStatus

FAILURE_LABELS = {
    "route_misassignment": "开放式请求误分派",
    "plan_step_explosion": "规划步数爆炸",
    "no_degradation": "失败未降级直接中断",
    "insufficient_retrieval": "检索不足仍作答",
    "drill_non_convergence": "路径钻太深不收敛",
    "stale_scope_after_drift": "改口后沿用旧路径",
}


def replay(session_id: str) -> dict:
    state = run_state_store.load(session_id)
    if state is None:
        return {"session_id": session_id, "found": False}
    steps = [
        {
            "seq": event.seq,
            "node": event.node,
            "layer": event.layer,
            "status": event.status,
            "summary": event.summary,
            "detail": event.detail,
            "at": event.at,
        }
        for event in state.trace
    ]
    return {
        "session_id": session_id,
        "found": True,
        "turn_id": state.turn_id,
        "status": state.status.value,
        "task_type": state.task_type.value if state.task_type else None,
        "steps": steps,
        "layer_counts": dict(Counter(e.layer for e in state.trace)),
        "failures": classify_failures(state),
        "answer": state.answer.model_dump() if state.answer else None,
    }


def classify_failures(state: AgentState) -> list[dict]:
    """从 trace 与 state 判定失败类别，定位到层。"""
    found: list[dict] = []

    def add(code: str, layer: str, evidence: str) -> None:
        found.append({"code": code, "label": FAILURE_LABELS[code], "layer": layer, "evidence": evidence})

    router = next((e for e in state.trace if e.node == "router"), None)
    if router and router.detail.get("confidence", 1.0) < 0.45:
        add("route_misassignment", "路由", f"置信度 {router.detail['confidence']}")

    compose_events = [e for e in state.trace if e.node == "compose" and "步骤" in e.summary]
    if len(compose_events) > 8:
        add("plan_step_explosion", "规划", f"规划事件 {len(compose_events)} 条")

    failed = [e for e in state.trace if e.status == "error"]
    degraded = [e for e in state.trace if "降级" in e.summary or "skip" in e.summary]
    if failed and not degraded and state.status == RunStatus.FAILED:
        add("no_degradation", "规划", "存在错误事件但无降级记录")

    coverage = state.evidence_coverage.get("final") if state.evidence_coverage else None
    if state.answer and coverage is not None and coverage < 0.5:
        add("insufficient_retrieval", "检索", f"证据覆盖 {coverage}")

    jumps = [e for e in state.trace if e.node == "diagnose" and "跳" in e.summary]
    if len(jumps) > 8 or state.status == RunStatus.FAILED and jumps:
        add("drill_non_convergence", "跳转编排", f"跳转事件 {len(jumps)} 条")

    if state.drift_detected and state.current_scope.get("region"):
        stale = [e for e in state.trace if e.node == "diagnose" and e.detail.get("scope") != state.current_scope]
        if stale:
            add("stale_scope_after_drift", "跳转编排", "漂移后仍使用旧 scope")

    return found
