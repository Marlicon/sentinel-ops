"""18 个工具的分层契约清单（含经验查询、Text2SQL、制度块检索、合同测算与一句话报告）。

口径：16 个 A 类模型可调用（含本地草稿/报告这类受控写入）、2 个 B 类最终写动作编排层专用、
C 类流程逻辑留在节点内部。
本模块是清单的单一来源：API / MCP 白名单都从这里读取，避免文档与代码漂移。
模型实际看到的参数 schema 由 app.tools.schema 按本清单的 A 类子集导出。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ToolSpec:
    name: str
    layer: str  # A / B
    tasks: tuple[str, ...]
    impl: str
    idempotency: str
    mcp_exposed: bool  # 是否进入无状态只读 MCP 工具面；仅 A 类可为 True，B 类必须 False
    description: str


A_TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec("query_metric", "A", ("T2", "T3", "T4"), "app.tools.metrics.query_metric",
             "sha256(session,turn,tool,canonical(args))", True, "按指标/维度/时间窗取降维摘要"),
    ToolSpec("drill_dimension", "A", ("T3", "T4"), "app.tools.metrics.drill_dimension",
             "sha256(session,turn,tool,canonical(args))", True, "贡献度分解与建议下一层"),
    ToolSpec("compare_period", "A", ("T2", "T3", "T4"), "app.tools.metrics.compare_period",
             "sha256(session,turn,tool,canonical(args))", True, "同期/环比差异矩阵与显著项"),
    ToolSpec("list_dimensions", "A", ("T1", "T2", "T3"), "app.tools.metrics.list_dimensions",
             "sha256(session,turn,tool,canonical(args))", True, "能力发现：可用维度、子树与层级"),
    ToolSpec("get_metric_definition", "A", ("T1", "T2", "T3"), "app.tools.metrics.get_metric_definition",
             "sha256(session,turn,tool,canonical(args))", True, "口径语义、消歧与常见误用"),
    ToolSpec("fetch_evidence_doc", "A", ("T1", "T3", "T4"), "app.tools.evidence.fetch_evidence_doc",
             "sha256(session,turn,tool,canonical(args))", True, "证据文档原文回查（只走证据通道）"),
    ToolSpec("create_ticket_draft", "A", ("T3", "T4"), "app.tools.actions.create_ticket_draft",
             "sha256(session,turn,tool,canonical(args))", False, "生成不可变 FrozenPlan 草案"),
    ToolSpec("get_ticket_status", "A", ("T3", "T4"), "app.tools.actions.get_ticket_status",
             "sha256(session,turn,tool,canonical(args))", False, "读取工单状态与 SLA 倒计时"),
    ToolSpec("run_sql_readonly", "A", ("T2", "T3"), "app.tools.sql.run_sql_readonly",
             "sha256(session,turn,tool,canonical(args))", True, "AST 白名单只读 SELECT + EXPLAIN 双阈值"),
    ToolSpec("search_knowledge", "A", ("T1", "T2", "T3", "T4"), "app.tools.knowledge.search_knowledge",
             "sha256(session,turn,tool,canonical(args))", True, "业务语料混合检索，防泄漏在工具层强制"),
    ToolSpec("search_policy_chunks", "A", ("T1", "T3"), "app.tools.knowledge.search_policy_chunks",
             "sha256(session,turn,tool,canonical(args))", False, "按可信作用域检索制度结构化块并返回条文章节引用"),
    ToolSpec("search_contract_clauses", "A", ("T1", "T3"), "app.tools.contracts.search_contract_clauses",
             "sha256(session,turn,tool,canonical(args))", False, "按授权范围与适用版本混合检索合同原文"),
    ToolSpec("calculate_contract_compensation", "A", ("T1", "T3"), "app.tools.contracts.calculate_contract_compensation",
             "sha256(session,turn,tool,canonical(args))", False, "确定性计算合同减免并返回公式、引用与澄清项"),
    ToolSpec("search_experience", "A", ("T3",), "app.tools.experience.search_experience",
             "read-only", True, "诊断前查询当前已发布经验卡（先验非证据）"),
    ToolSpec("query_database", "A", ("T1", "T2"), "app.tools.text2sql.execute_query_database",
             "read-only / project_one sql-query", False, "自然语言自由只读 SQL（仅 full+project_one+OPS）"),
    ToolSpec("generate_report", "A", ("T4",), "app.tools.report.generate_report",
             "报告快照 digest + 租户", False, "会话内一句话生成月报/单异常报告，返回报告卡数据"),
)

B_TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec("submit_ticket", "B", ("T3", "T4"), "app.actions.store.approve",
             "planDigest", False, "人工批准后落库；模型不可触达"),
    ToolSpec("record_outcome", "B", ("T4",), "app.tools.actions.record_outcome",
             "ticketId", False, "有效性判定通过后的经验回流唯一入口"),
)

INTERNAL_CAPABILITIES: tuple[str, ...] = (
    "Router 意图分类与复杂度判断",
    "Reflection 充分性判断与补检索 query 生成", "巡检异常检测",
    "业务语料 RRF 融合与 Rerank", "贡献度计算", "派单对象解析",
    "SQL 静态校验", "上下文压缩", "指代消解重写",
)


def manifest() -> dict:
    return {
        "a_tools": [t.__dict__ | {"tasks": list(t.tasks)} for t in A_TOOLS],
        "b_tools": [t.__dict__ | {"tasks": list(t.tasks)} for t in B_TOOLS],
        "internal_capabilities": list(INTERNAL_CAPABILITIES),
        "counts": {"a": len(A_TOOLS), "b": len(B_TOOLS), "internal": len(INTERNAL_CAPABILITIES)},
        "rule": "写权限完全不给模型；B 类仅在 interrupt 恢复后由编排层调用。",
    }


def tool_spec(name: str) -> ToolSpec | None:
    return next((t for t in (*A_TOOLS, *B_TOOLS) if t.name == name), None)
