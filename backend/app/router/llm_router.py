"""LLM 语义路由器（整改 R2）。

模型输出任务类型 + 复杂度 + 置信度 + 理由；结构校验不合法、调用失败或密钥
缺失时回退到关键词规则路由（app.router.engine.route），保证 lite 可跑。
路由来源写入 evidence（llm / rule_fallback / rule），供 trace 与评测对照。
"""

from __future__ import annotations

from collections.abc import Callable

from app.domain.router import Complexity, RouteDecision, RouterResult, TaskType
from app.llm.client import (
    LlmCallError,
    LlmResponse,
    LlmUnavailable,
    chat_or_none,
    enabled,
    parse_json,
)
from app.router.engine import CONFIDENCE_THRESHOLD, route

ROUTER_SYSTEM = """你是政企服务运营平台的任务路由器。把用户输入分类为四类之一（不支持自然语言写操作）：
- knowledge：问口径、定义、流程、SOP、派单规则、历史处置
- query：问指标数值、趋势、对比、占比、排行
- diagnose：问异常原因、根因排查、为什么激增/下滑/超期
- compose：复合任务，如多步数据汇总、批量复盘、一句话生成月报/周报/报告（由 generate_report 完成）

同时判断复杂度：single（单步可答）或 composite（需拆解多步）。
涉及合同条款、月度可用性、赔付/减免、补充协议、服务级别解释的问题一律归 knowledge，
confidence 不低于 0.8，不要因问法口语化判成无法理解。
若用户要求生成月报/周报/报告：归 compose（compose 会用 generate_report 生成报告），
不要因为“只是问数”而把明确的报告生成请求归成 query/knowledge。
若用户要求建工单、派单、批准、回滚等写动作：不要归到可执行类别，task_type 给最接近的只读类别
（通常 knowledge），confidence 降到 0.3 以下，reason 写明“不支持自然语言写操作”。
只输出 JSON：{"task_type":"knowledge|query|diagnose|compose","complexity":"single|composite","confidence":0到1的小数,"reason":"分类依据，不超过40字"}
无法判断时 task_type 给最接近的一类，confidence 降到 0.3 以下。"""

# 合同条款解释的强信号：模型低置信度时按知识问答兜底，避免把明确问题打成「把握不准」
CONTRACT_KNOWLEDGE_HINTS = (
    "条款", "赔付", "减免", "可用性", "补充协议", "服务级别",
    "合同约定", "合同规定", "合同怎么", "合同解释", "解释合同", "所选合同",
)


def _is_contract_question(text: str) -> bool:
    return any(hint in text for hint in CONTRACT_KNOWLEDGE_HINTS)


def _rule(text: str, source: str) -> RouterResult:
    result = route(text)
    result.evidence = [*result.evidence, f"source={source}"]
    return result


def _from_payload(text: str, payload: dict) -> RouterResult:
    task = TaskType(str(payload["task_type"]))
    complexity = Complexity(str(payload.get("complexity", "single")))
    confidence = float(payload["confidence"])
    reason = str(payload.get("reason", ""))[:80]
    if confidence < CONFIDENCE_THRESHOLD:
        if _is_contract_question(text):
            return RouterResult(
                task_type=TaskType.KNOWLEDGE,
                complexity=complexity,
                confidence=round(max(confidence, 0.62), 3),
                decision=RouteDecision.ROUTE,
                evidence=[
                    f"llm={reason}",
                    "source=llm",
                    "合同条款问法兜底→knowledge",
                ],
            )
        return RouterResult(
            task_type=task,
            complexity=complexity,
            confidence=round(confidence, 3),
            decision=RouteDecision.CLARIFY,
            clarify_question="我对你的意图把握不准：是想查口径、查数字、排查异常，还是要生成报告或执行动作？请补充一句。",
            evidence=[f"llm={reason}", "source=llm", "低置信度转澄清"],
        )
    return RouterResult(
        task_type=task,
        complexity=complexity,
        confidence=round(confidence, 3),
        decision=RouteDecision.ROUTE,
        evidence=[f"llm={reason}", "source=llm"],
    )


def route_with_llm(text: str, *, model_fn: Callable[..., LlmResponse] | None = None) -> RouterResult:
    """语义路由入口；任何异常都回退规则路由，不让分类失败阻断主链路。"""
    if not text.strip():
        return _rule(text, "rule")
    try:
        if model_fn is not None:
            response = model_fn(ROUTER_SYSTEM, text)
        else:
            if not enabled("router"):
                return _rule(text, "rule")
            response = chat_or_none(ROUTER_SYSTEM, text, feature="router", json_mode=True, max_tokens=600)
        if response is None:
            return _rule(text, "rule_fallback")
        return _from_payload(text, parse_json(response.text))
    except (LlmUnavailable, LlmCallError, KeyError, ValueError, TypeError):
        return _rule(text, "rule_fallback")
