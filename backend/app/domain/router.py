"""任务路由契约（L1 §4.1）。

一级意图 4 类：knowledge / query / diagnose / compose。
自然语言写操作（action）不在能力内；整改动作走既有 `/api/v1/actions/*` 端点。
二级复杂度：single（单步直达） / composite（需 Planner 拆解）；
低置信度进 clarify，误分派进 fallback 兜底路径。
"""

from __future__ import annotations

from enum import Enum

from pydantic import BaseModel, Field


class TaskType(str, Enum):
    KNOWLEDGE = "knowledge"
    QUERY = "query"
    DIAGNOSE = "diagnose"
    COMPOSE = "compose"


class Complexity(str, Enum):
    SINGLE = "single"
    COMPOSITE = "composite"


class RouteDecision(str, Enum):
    ROUTE = "route"
    CLARIFY = "clarify"
    FALLBACK = "fallback"


class RouterResult(BaseModel):
    task_type: TaskType | None = Field(default=None, description="分类结果；clarify 时可为空")
    complexity: Complexity = Complexity.SINGLE
    confidence: float = Field(ge=0.0, le=1.0)
    decision: RouteDecision
    evidence: list[str] = Field(default_factory=list, description="分类依据摘要，随 trace 留档")
    clarify_question: str | None = None
    scores: dict[str, float] = Field(default_factory=dict, description="各类原始得分，供评测与调试")
