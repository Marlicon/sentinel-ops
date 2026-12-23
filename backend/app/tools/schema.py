"""模型可调用工具的参数契约与 OpenAI tools schema 导出（整改 R1）。

registry.py 回答「工具分几层、谁能调」；本模块回答「模型看到的参数长什么样」。
两者按工具名关联：只有 registry 中的 A 类且在此登记参数模型的工具才会下发给模型。
字段级提示（FIELD_HINTS）合并进 JSON Schema，约束模型不臆造指标与维度。
"""

from __future__ import annotations

from collections.abc import Iterable

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.tools.actions import CreateDraftArgs, TicketStatusArgs
from app.tools.evidence import FetchEvidenceArgs
from app.tools.metrics import QueryMetricArgs, queryable_dimensions, validate_metric_id
from app.tools.report import GenerateReportArgs
from app.tools.sql import ReadonlySqlArgs


class DrillArgs(QueryMetricArgs):
    """drill_dimension：在 query_metric 入参上加父路径与贡献度口径。"""

    parent_path: dict[str, str] = Field(default_factory=dict)


class ComparePeriodArgs(BaseModel):
    metric_id: str
    base_start: str
    base_end: str
    cmp_start: str
    cmp_end: str
    group_by: list[str] = Field(default_factory=list)
    limit: int = Field(default=5, ge=1, le=20)

    @model_validator(mode="after")
    def valid_args(self) -> ComparePeriodArgs:
        validate_metric_id(self.metric_id)
        allowed = queryable_dimensions(self.metric_id)
        unknown = [x for x in self.group_by if x not in allowed]
        if unknown:
            raise ValueError(f"维度 {unknown} 在指标 {self.metric_id} 的快照中未物化；可用: {allowed}")
        return self


class ListDimensionsArgs(BaseModel):
    scope: str | None = None
    subtree: str | None = None
    metric_id: str | None = None


class MetricDefinitionArgs(BaseModel):
    metric_id: str | None = None
    metric_name: str | None = None


class SearchKnowledgeArgs(BaseModel):
    """search_knowledge：业务语料检索工具化（整改 R1 新增的第 10 个 A 类工具）。

    ``kinds`` 可按任务限定候选池：历史机制先例用 ["anomaly_case"]、业务证据/证据类型
    线索用 ["evidence_doc"]；卡片池会启用更强的语义融合与运行态指标先验（不改事实/证据），
    通用/SOP/制度查询保持保守融合。``top_n`` 上限 10。
    """

    query: str = Field(min_length=1, max_length=400)
    kinds: list[str] | None = None
    top_n: int = Field(default=8, ge=1, le=10)
    reflect: bool = True
    rerank: bool = False


class SearchExperienceArgs(BaseModel):
    """search_experience：仅 diagnose 的只读经验查询；不接收卡 ID/版本/状态/数据路径/SQL。"""

    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=500)
    metric_id: str | None = None
    top_k: int = Field(default=3, ge=1, le=3)


class QueryDatabaseArgs(BaseModel):
    """query_database：只读自由 SQL 的自然语言入口；不接收 SQL/表名/权限指令。"""

    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=2000)
    limit: int = Field(default=100, ge=1, le=200)


class SearchPolicyChunksArgs(BaseModel):
    """search_policy_chunks：制度结构化块检索；租户/日期/密级只从可信上下文取。"""

    query: str = Field(min_length=1, max_length=400)
    # 与 search_contract_clauses 对齐，默认 8 条覆盖「章节 + 表 + 引用」
    top_n: int = Field(default=8, ge=1, le=10)


class SearchContractArgs(BaseModel):
    query: str = Field(min_length=1, max_length=400)
    contract_no: str | None = Field(default=None, pattern=r"^CT-\d{5}$")
    # 合同解释通常要同时覆盖指标表、赔付阶梯与补充协议，默认给足 8 条
    top_n: int = Field(default=8, ge=1, le=10)


class CalculateContractCompensationArgs(BaseModel):
    contract_no: str | None = Field(default=None, pattern=r"^CT-\d{5}$")
    unavailable_minutes: int | None = Field(default=None, ge=0)


ARGS_MODELS: dict[str, type[BaseModel]] = {
    "query_metric": QueryMetricArgs,
    "drill_dimension": DrillArgs,
    "compare_period": ComparePeriodArgs,
    "list_dimensions": ListDimensionsArgs,
    "get_metric_definition": MetricDefinitionArgs,
    "fetch_evidence_doc": FetchEvidenceArgs,
    "create_ticket_draft": CreateDraftArgs,
    "get_ticket_status": TicketStatusArgs,
    "run_sql_readonly": ReadonlySqlArgs,
    "search_knowledge": SearchKnowledgeArgs,
    "search_policy_chunks": SearchPolicyChunksArgs,
    "search_contract_clauses": SearchContractArgs,
    "calculate_contract_compensation": CalculateContractCompensationArgs,
    "search_experience": SearchExperienceArgs,
    "query_database": QueryDatabaseArgs,
    "generate_report": GenerateReportArgs,
}

DESCRIPTIONS: dict[str, str] = {
    "query_metric": "按指标/维度/过滤/时间窗取数，返回降维摘要（top-N 切片 + 统计特征 + raw_ref）",
    "drill_dimension": "在指定维度上分解贡献度，返回贡献 top-N 与建议下一层，用于异常下钻",
    "compare_period": "两个时间窗对比，返回差异矩阵与显著项",
    "list_dimensions": "能力发现：可用分组维度、所属子树与来源列，防止臆造维度",
    "get_metric_definition": "查指标口径、允许维度、版本与常见误用",
    "fetch_evidence_doc": "按 provenance ref 精确回查证据原文（只走证据通道）",
    "create_ticket_draft": "由当前归因结论生成不可变 FrozenPlan 整改草案；只产草案不落库",
    "get_ticket_status": "读取整改工单状态与 SLA 倒计时",
    "run_sql_readonly": "只读 SELECT 兜底取数：AST 白名单 + 行级谓词注入 + EXPLAIN 阈值",
    "search_knowledge": "检索业务知识卡（口径/维度层级/历史案例/SOP/派单规则/证据文档），返回引用与证据",
    "search_policy_chunks": "检索当前租户在业务日期生效的制度结构化块（章节/表格），返回制度号、版本、章节、字符区间与原文",
    "search_contract_clauses": "按会话中的合同与业务日期检索经授权的适用合同条款，返回原文与页码引用",
    "calculate_contract_compensation": "按合同 SLA 表和赔付条款确定性估算单月服务费减免，并返回工单引用及需澄清项",
    "search_experience": "只读查询当前已发布（active）的经验卡，用于提出诊断假设与安排核验顺序；经验不是证据，不能写入 evidence_refs",
    "query_database": "自然语言自由只读数据查询（仅 full+project_one+OPS 可用）：内部经项目一 sql-query 执行，返回 SQL、结果表与版本信息",
    "generate_report": "按现有报告服务生成运营月报/单异常归因报告，返回可导出的报告工件卡数据；默认取最近完整自然月",
}

FIELD_HINTS: dict[str, dict[str, str]] = {
    "query_metric": {
        "metric_id": "指标 ID（英文，如 ticket_count）；必须来自指标目录，不确定先调 get_metric_definition，禁止臆造或填中文名",
        "group_by": "分组维度；只能用该指标已物化的维度，先调 list_dimensions(metric_id=...) 确认",
        "filters": '维度等值过滤，如 {"region": "华南"}；键只能是该指标已物化的维度',
        "start": "开始日期 YYYY-MM-DD",
        "end": "结束日期 YYYY-MM-DD",
    },
    "drill_dimension": {
        "metric_id": "待下钻指标 ID（英文）",
        "group_by": "本层分解维度；只能用该指标已物化的维度",
        "parent_path": '已下钻路径，如 {"category": "IOT"}',
    },
    "search_knowledge": {
        "query": "检索词：现象 + 指标 + 范围；充分性不足时改写后再检",
        "kinds": "限定语料类型：metric_def/dimension_node/anomaly_case/sop/owner_policy/evidence_doc",
        "reflect": "是否在证据覆盖不足时自动补一轮检索",
        "rerank": "是否用 LLM 对融合候选重排；默认关闭，用于消融对照",
    },
    "search_policy_chunks": {
        "query": "制度问答的检索问题（可含表号、章节号或领域词）",
        "top_n": "返回引用数量，1-10",
    },
    "search_contract_clauses": {
        "query": "合同条款检索问题",
        "contract_no": "可选合同号；会话已选择合同优先，工具不得改变会话选择",
        "top_n": "返回引用数量，1-10",
    },
    "calculate_contract_compensation": {
        "contract_no": "可选合同号；会话已选择合同优先",
        "unavailable_minutes": "本月经确认的系统不可用分钟数；工单 SLA 超时不能替代此值",
    },
    "compare_period": {
        "metric_id": "指标 ID（英文）",
        "base_start": "基准窗开始 YYYY-MM-DD",
        "base_end": "基准窗结束 YYYY-MM-DD",
        "cmp_start": "对比窗开始 YYYY-MM-DD",
        "cmp_end": "对比窗结束 YYYY-MM-DD",
        "group_by": "分组维度；只能用该指标已物化的维度",
    },
    "list_dimensions": {
        "scope": "业务域，如 SERVICE/SALES",
        "subtree": "customer/ticket/order",
        "metric_id": "指定指标时只回该指标已物化的维度；不给则回全部维度及各自适用的指标",
    },
    "run_sql_readonly": {"sql": "单条 SELECT；禁止注释/写操作/UNION", "scope_region": "行级权限大区"},
    "search_experience": {
        "query": "当前异常现象、指标与范围的简短自然语言描述；需要更多细节时改写 query 再搜",
        "metric_id": "可选：当前异常指标英文 ID（如 ticket_count）",
        "top_k": "返回经验卡数量，1–3，默认 3",
    },
    "query_database": {
        "question": "自包含、不依赖上一轮指代的自然语言查数问题；写清时间窗、口径、范围、筛选与排序，不要写 SQL",
        "limit": "返回行数上限，1–200，默认 100",
    },
    "generate_report": {
        "template_id": "monthly_service=运营月报；single_attribution=单异常归因报告（必须给 case_id）",
        "period_start": "YYYY-MM-DD；用户明确指定统计月份/起止日才填，未指定就留空（服务端默认最近完整自然月）",
        "period_end": "YYYY-MM-DD；与 period_start 成对填写",
        "case_id": "single_attribution 时必填：异常 case_id（如 CASE-…），不要编造",
        "contract_no": "可选合同号 CT-xxxxx；用户未提及时留空",
    },
}


def openai_tools(names: Iterable[str]) -> list[dict]:
    """把指定工具导出为 OpenAI function calling schema。"""
    tools: list[dict] = []
    for name in names:
        model = ARGS_MODELS[name]
        schema = model.model_json_schema()
        hints = FIELD_HINTS.get(name, {})
        for field, hint in hints.items():
            prop = schema.get("properties", {}).get(field)
            if isinstance(prop, dict):
                prop["description"] = hint
        tools.append({
            "type": "function",
            "function": {
                "name": name,
                "description": DESCRIPTIONS[name],
                "parameters": schema,
            },
        })
    return tools
