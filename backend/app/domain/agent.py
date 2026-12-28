"""Agent 状态图契约（四类任务 + 短期跨轮状态）。

AgentState 是本轮工作状态与短期会话状态的载体，由 RunStateStore 按 session 持久化；
跨会话长期知识在 RAG 语料中，不在这里。``confirmed_conclusions`` 只在人工批准整改后
由会话层写入、下一轮注入；它是轻量的已确认事实，不是自动抽取的长期记忆。
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field

from app.domain.anomaly import AnomalyEvent
from app.domain.router import RouterResult, TaskType


class RunStatus(str, Enum):
    PENDING = "pending"
    ROUTED = "routed"
    RETRIEVING = "retrieving"
    DRILLING = "drilling"
    VERIFYING = "verifying"
    AWAITING_APPROVAL = "awaiting_approval"
    DONE = "done"
    CANCELLED = "cancelled"
    REJECTED = "rejected"
    CLARIFY = "clarify"
    FAILED = "failed"


class DiagnosisDisposition(str, Enum):
    """诊断完成契约的四种结构化终态（经验回流规划 §2.2/§4.2）。"""

    ATTRIBUTE = "ATTRIBUTE"
    ABSTAIN = "ABSTAIN"
    CLARIFY = "CLARIFY"
    FLAG_PREMISE = "FLAG_PREMISE"


class DiagnosisConclusion(BaseModel):
    """诊断终态的结构化结果；判分/前端只读它，不读回答正文关键词。

    ATTRIBUTE 以成功的 FrozenPlan 为准；其余三种不产生整改单。
    """

    disposition: DiagnosisDisposition
    mechanism_id: str | None = None
    reason: str = ""
    question: str = ""
    evidence_refs: list[str] = Field(default_factory=list)


class MemoryLayer(str, Enum):
    WORKING = "working"
    SESSION = "session"
    LONG_TERM = "long_term"


class TraceEvent(BaseModel):
    """单步可回放事件，写进 trace 与 run_metrics.jsonl。"""

    seq: int
    node: str
    layer: str = Field(description="路由/规划/检索/跳转编排/取数/验证/结论")
    status: str = "ok"
    summary: str
    detail: dict[str, Any] = Field(default_factory=dict)
    at: str = Field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))


class RetrievalHit(BaseModel):
    """一条检索命中，进入上下文前按 RRF 分排序。"""

    doc_id: str
    kind: str
    title: str
    body: str
    rrf_score: float
    tiebreak: float = Field(
        default=0.0,
        description="RRF 平局时的确定性次级键（BM25 归一化幅度）；不参与排序主分",
    )
    channel: str = Field(default="hypothesis", description="hypothesis / evidence；证据通道只供引用")
    evidence_refs: list[str] = Field(default_factory=list)
    root_cause_family: str = "*"
    payload: dict[str, Any] = Field(default_factory=dict)


class ResultSummary(BaseModel):
    """取数结果降维摘要（L1 §1.2），模型只读摘要不读原始行。"""

    metric_id: str
    total: float
    slices: list[dict[str, Any]] = Field(default_factory=list)
    others_share: float = 0.0
    stats: dict[str, Any] = Field(default_factory=dict)
    agg: str = Field(default="sum", description="sum=可加总量；avg=比率/均值，跨切片不可相加")
    raw_ref: str = ""

    @classmethod
    def empty(cls, metric_id: str) -> ResultSummary:
        return cls(metric_id=metric_id, total=0.0, raw_ref=f"result#empty/{metric_id}")


class Hypothesis(BaseModel):
    """根因假设：由检索到的结构化标签排序生成。"""

    label: str
    family: str
    score: float
    rationale: str
    evidence_refs: list[str] = Field(default_factory=list)
    verified: bool = False


class JumpStep(BaseModel):
    """一次维度跳转（含跨子树跳转）。"""

    step: int
    dim: str
    subtree: str
    observation: str
    decision: str
    cross_subtree: bool = False
    from_subtree: str | None = None


class PlanAction(BaseModel):
    """整改方案中的单步动作说明（与 actions 中的 action_code 对应）。"""

    action_code: str
    action_name: str = ""
    detail: str = ""
    owner_role: str = ""


class FrozenPlan(BaseModel):
    """不可变整改草案（HITL）：digest 用于批准一致性校验。"""

    case_id: str
    root_cause_label: str
    owner_role: str
    sop_ref: str
    root_cause_name: str = ""
    summary: str = ""
    actions: list[str] = Field(default_factory=list)
    action_steps: list[PlanAction] = Field(default_factory=list)
    evidence_refs: list[str] = Field(default_factory=list)
    impact: dict[str, Any] = Field(default_factory=dict)
    expected_outcome: str = ""
    verification: str = ""
    precautions: list[str] = Field(default_factory=list)
    digest: str = ""


class TaskAnswer(BaseModel):
    """四类任务统一输出契约。"""

    task_type: TaskType
    headline: str
    narrative: str
    # 兼容旧调用方：业务侧可读的引用键（文档 ID / chunk / 合同条款等），不再放 traceId。
    citations: list[str] = Field(default_factory=list)
    # 结构化通用依据（知识/制度/证据原文）；合同引文仍走 contract_citations。
    evidence_citations: list[dict[str, Any]] = Field(default_factory=list)
    # 工具调用链路 ID，与业务引用严格分开，供排查/回放使用。
    tool_trace_ids: list[str] = Field(default_factory=list)
    contract_citations: list[dict[str, Any]] = Field(default_factory=list)
    contract_ticket_refs: list[dict[str, Any]] = Field(default_factory=list)
    pending_inputs: list[dict[str, Any]] = Field(default_factory=list)
    result_summary: ResultSummary | None = None
    hypotheses: list[Hypothesis] = Field(default_factory=list)
    jump_path: list[JumpStep] = Field(default_factory=list)
    frozen_plan: FrozenPlan | None = None
    # 诊断终态（DIAGNOSE 任务）：ATTRIBUTE/ABSTAIN/CLARIFY/FLAG_PREMISE
    diagnosis: DiagnosisConclusion | None = None
    # Text2SQL query_database 的完整结构化结果（模型只看紧凑预览；工件卡读这里）
    sql_results: list[dict[str, Any]] = Field(default_factory=list)
    # 一句话生成的报告卡载荷 + 引用 refs（正文仍在 /reports；导出仍走报告服务）
    report: dict[str, Any] | None = None
    report_evidence_refs: list[str] = Field(default_factory=list)
    pending_questions: list[str] = Field(default_factory=list)
    metrics: dict[str, Any] = Field(default_factory=dict)


class AgentState(BaseModel):
    """状态图流转状态 = 工作记忆 + 会话记忆摘要 + 本轮中间产物。"""

    session_id: str
    trace_id: str
    turn_id: int = 0
    user_text: str = ""
    rewritten_intent: dict[str, Any] = Field(default_factory=dict)
    context_block: str = Field(
        default="",
        description="多轮上下文块（最近轮原文 + 早期摘要 + scope），两条执行路径共用",
    )

    status: RunStatus = RunStatus.PENDING
    router: RouterResult | None = None
    task_type: TaskType | None = None
    anomaly: AnomalyEvent | None = None

    # 会话记忆（跨轮，checkpointer 持久化）
    confirmed_conclusions: list[str] = Field(default_factory=list)
    excluded_dimensions: list[dict[str, str]] = Field(default_factory=list)
    current_scope: dict[str, str] = Field(default_factory=dict)
    drift_detected: bool = False

    # 本轮中间产物
    plan: dict[str, Any] | None = None
    retrieval_hits: list[RetrievalHit] = Field(default_factory=list)
    retrieval_rounds: int = 0
    evidence_coverage: dict[str, float] = Field(default_factory=dict)
    tool_calls: list[dict[str, Any]] = Field(default_factory=list)
    drill_path: list[JumpStep] = Field(default_factory=list)
    result_summaries: list[ResultSummary] = Field(default_factory=list)

    # 输出
    answer: TaskAnswer | None = None
    trace: list[TraceEvent] = Field(default_factory=list)
    error: dict[str, Any] | None = None

    def emit(self, node: str, layer: str, summary: str, **detail: Any) -> None:
        self.trace.append(
            TraceEvent(seq=len(self.trace) + 1, node=node, layer=layer, summary=summary, detail=detail)
        )
