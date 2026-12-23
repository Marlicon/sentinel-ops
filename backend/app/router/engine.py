"""确定性规则 Router。

不依赖模型密钥即可运行，是可评测的路由基线；后续可替换为模型分类而契约不变（L1 §4.1）。
分类依据随 trace 留档；误分派与开放式请求进入兜底/澄清路径。
"""

from __future__ import annotations

from dataclasses import dataclass

from app.domain.router import (
    Complexity,
    RouteDecision,
    RouterResult,
    TaskType,
)

# 每类意图的强/弱信号词。强信号权重 3，弱信号权重 1。
SIGNALS: dict[TaskType, dict[str, float]] = {
    TaskType.KNOWLEDGE: {
        "口径": 3, "定义": 3, "什么意思": 3, "怎么算": 2, "sop": 3, "流程": 2,
        "派单规则": 3, "责任人": 2, "谁负责": 2, "历史处置": 2, "制度": 2,
        "为什么这么算": 2, "标准": 1, "规范": 1,
        # 合同条款解释：可用性/赔付/减免/SLA 等属于制度性口径问答，不按数字查询处理
        "条款": 3, "赔付": 3, "减免": 3, "可用性": 3, "补充协议": 3,
        "合同": 2, "服务级别": 2, "解释": 1, "约定": 1,
    },
    TaskType.QUERY: {
        "多少": 3, "几个": 3, "查询": 3, "查一下": 3, "统计": 2, "趋势": 2,
        "对比": 2, "环比": 2, "同比": 2, "占比": 2, "排行": 2, "列表": 2,
        "工单数": 1, "订单量": 1, "金额": 1, "转化率": 1, "满意度": 1,
    },
    TaskType.DIAGNOSE: {
        "为什么": 3, "归因": 3, "根因": 3, "异常": 3, "激增": 2, "下滑": 2,
        "突增": 2, "超期": 2, "原因": 2, "排查": 2, "定位": 2, "怎么了": 2,
        "出了什么问题": 2, "掉线": 1, "失败": 1,
    },
    TaskType.COMPOSE: {
        "月报": 3, "周报": 3, "批量": 3, "报告": 2, "复盘一遍": 2, "汇总": 2,
        "综合": 2, "一并": 2, "同时": 1, "然后": 1, "再": 1, "全套": 2,
        "生成一份": 2, "整体分析": 2,
    },
}

# 复合复杂度的显式信号：出现多个动作动词或跨任务连接词
COMPOSITE_SIGNALS = ["月报", "周报", "批量", "汇总", "一并", "全套", "综合", "整体分析", "然后", "再"]

CONFIDENCE_THRESHOLD = 0.42
MARGIN_THRESHOLD = 0.08


@dataclass(frozen=True)
class _Score:
    task: TaskType
    raw: float
    hits: list[str]


def _score_task(text: str, task: TaskType) -> _Score:
    lowered = text.lower()
    hits: list[str] = []
    raw = 0.0
    for word, weight in SIGNALS[task].items():
        if word in lowered:
            raw += weight
            hits.append(word)
    return _Score(task=task, raw=raw, hits=hits)


def route(text: str) -> RouterResult:
    """对单条用户输入分类。纯函数，无副作用，便于评测集批量调用。"""
    stripped = text.strip()
    if not stripped:
        return RouterResult(
            decision=RouteDecision.CLARIFY,
            confidence=0.0,
            clarify_question="请描述你想做的运营任务，例如查询指标、排查异常或生成报告。",
            evidence=["空输入"],
        )

    scores = [_score_task(stripped, task) for task in TaskType]
    total = sum(s.raw for s in scores)
    by_task = {s.task.value: round(s.raw, 3) for s in scores}

    if total == 0:
        # 无命中：开放式输入，进澄清而非硬猜
        return RouterResult(
            decision=RouteDecision.CLARIFY,
            confidence=0.0,
            scores=by_task,
            clarify_question="未识别到明确任务类型，请补充你想查询的指标、要排查的异常或要执行的操作。",
            evidence=["无信号词命中"],
        )

    ranked = sorted(scores, key=lambda s: s.raw, reverse=True)
    top = ranked[0]
    runner_up = ranked[1]
    confidence = top.raw / total
    margin = top.raw - runner_up.raw

    # 置信度不足或Top1与Top2接近 → 澄清
    if confidence < CONFIDENCE_THRESHOLD or (margin < MARGIN_THRESHOLD and top.raw < 6):
        return RouterResult(
            task_type=top.task,
            complexity=Complexity.SINGLE,
            confidence=round(confidence, 3),
            decision=RouteDecision.CLARIFY,
            scores=by_task,
            clarify_question=f"你是想「{_task_label(top.task)}」还是「{_task_label(runner_up.task)}」？请补充说明。",
            evidence=[f"命中: {', '.join(top.hits)}", f"次选: {runner_up.task.value}"],
        )

    complexity = (
        Complexity.COMPOSITE
        if any(sig in stripped.lower() for sig in COMPOSITE_SIGNALS)
        else Complexity.SINGLE
    )
    return RouterResult(
        task_type=top.task,
        complexity=complexity,
        confidence=round(confidence, 3),
        decision=RouteDecision.ROUTE,
        scores=by_task,
        evidence=[f"命中: {', '.join(top.hits)}", f"次选: {runner_up.task.value}({runner_up.raw})"],
    )


def _task_label(task: TaskType) -> str:
    return {
        TaskType.KNOWLEDGE: "了解口径或流程",
        TaskType.QUERY: "查询指标数据",
        TaskType.DIAGNOSE: "排查异常原因",
        TaskType.COMPOSE: "多步汇总或生成报告",
    }[task]
