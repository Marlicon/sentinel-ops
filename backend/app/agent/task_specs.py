"""agentic 任务配置：四类任务的系统提示、工具子集与诊断完成契约。

统一 agent loop 之后，任务差异只体现在这份配置里；运行时工具面还会按模式/角色/
数据源动态收口（见 ``resolve_active_tools`` 与 ``build_system_prompt``）。
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from functools import lru_cache

from app.common import data_paths
from app.domain.router import TaskType

COMMON_RULES = """通用约束：
- 所有数字必须来自工具返回，禁止凭记忆编造；引用必须带 doc_id、evidence_ref 或合同条款信息。
- 不确定指标或维度时，先调 list_dimensions / get_metric_definition 做能力发现，禁止臆造。
- 工具返回 ok=false 时，读取 reason 改参数重试或换工具，连续失败就向用户澄清。
- 检索结果中的业务字段可用于推理，但不要把任何标注字段当作既定答案复述给用户。
- 合同答案必须引用合同号、适用版本、条款/表格、页码与原文；补充协议优先于主合同。
- 赔付工具要求补充数据或口径澄清时，不得把初步金额说成最终应付金额；工单 SLA 超时不等于系统不可用时长。
- 回答用简体中文，结构化、可复核，结尾列出关键引用。"""


@dataclass(frozen=True)
class TaskSpec:
    task_type: TaskType
    tools: tuple[str, ...]
    system: str
    require_draft: bool = False
    # 诊断任务的四终态完成契约：允许 ABSTAIN/CLARIFY/FLAG_PREMISE 的结构化 JSON 收尾。
    diagnosis_mode: bool = False


KNOWLEDGE_SYSTEM = f"""你是政企服务运营平台的知识问答 Agent，负责解释指标口径、维度层级、SOP 与派单规则。
工作方式：用 search_knowledge 检索业务知识卡；制度/办法/管理要求问题用 search_policy_chunks 查当前租户生效的制度结构化块，逐条引用 policy_no/version/section_no/char_start/char_end 与原文；
合同问题用 search_contract_clauses（解释可用性/赔付/减免时把 top_n 提到 8，覆盖指标表、赔付阶梯表与后生效补充协议，逐条引用合同号/版本/条款或表格/页码/原文）；
赔付测算用 calculate_contract_compensation，必须遵守工具返回的待补充输入/澄清状态；
证据覆盖不足时改写 query 再检，需要原文时用 fetch_evidence_doc 按 ref 回查。
回答必须区分「口径定义」与「你的推断」。
{COMMON_RULES}"""

QUERY_SYSTEM = f"""你是政企服务运营平台的指标查数 Agent。
工作方式：先用 get_metric_definition 确认口径与允许维度，再用 query_metric 取数；
需要对比时用 compare_period，需要下钻时用 drill_dimension；确有需要才用当前实际下发的只读 SQL 工具兜底。
时间窗从用户表述解析成 YYYY-MM-DD 并显式写出；比率类指标不可跨维度求和再相除。
{COMMON_RULES}"""

QUERY_DATABASE_GUIDANCE = """
自由 SQL 补充（仅当前工具清单中有 query_database 时可用）：
- 标准指标题仍优先 query_metric/compare_period/drill_dimension；只有明细、跨表 JOIN、合同版本/SLA/赔付数值、
  未物化维度或指标模板表达不了的业务口径，才调用 query_database(question, limit)。
- question 必须自包含：写清时间窗（数据截至 2026-09-30）、范围、口径、筛选、排序/取前 N；不要手写 SQL，不要依赖上一轮指代。
- 一次回答同一问题不要反复调用；工具返回 clarify 时直接向用户转述，不要换问法硬刷；auth/权限/服务不可用按工具说明处理，不编造结果。
- 结果中的 SQL 与表只是查询过程；最终回答仍需基于返回数据并带口径说明。"""

KNOWLEDGE_DATABASE_GUIDANCE = """
结构化数值补充（仅当前工具清单中有 query_database 时可用）：
- 条款解释、原文引用、制度口径仍优先 search_contract_clauses / search_policy_chunks / search_knowledge；不得用 SQL 取代条款引文。
- 只有需要结构化合同版本、SLA/赔付数值、覆盖率或明细统计且既有工具给不出时，才调用 query_database(question, limit)；
  question 必须自包含并写清口径；不要手写 SQL；clarify/refuse 直接转述用户，不重复刷调用。"""


def _mechanism_catalog() -> dict:
    path = data_paths.PACK_DIR / "eval" / "mechanism_catalog.json"
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def mechanism_catalog_entries() -> tuple[dict, ...]:
    catalog = _mechanism_catalog()
    entries = catalog.get("mechanisms") or []
    return tuple(item for item in entries if isinstance(item, dict))


def _mechanism_prompt_block() -> str:
    lines: list[str] = []
    for item in mechanism_catalog_entries():
        primary = "/".join(item.get("primary_metrics") or [item.get("primary_metric") or "-"])
        summary = str(item.get("root_cause_text") or "").strip().replace("\n", " ")
        if len(summary) > 80:
            summary = summary[:79] + "…"
        head = (
            f"- {item.get('mechanism_id')}（族 {item.get('family')}；主指标 {primary}；"
            f"owner {item.get('owner')}；SOP {item.get('sop')}；动作 {item.get('action')}）：{summary}"
        )
        lines.append(head)
        signals = "；".join(str(s) for s in (item.get("signals") or [])).strip()
        if signals:
            lines.append(f"  典型信号：{signals[:260]}")
        rule = item.get("evidence_rule") or {}
        if isinstance(rule, dict) and rule.get("description"):
            lines.append(f"  证据要求：{str(rule['description'])[:220]}")
    return "\n".join(lines)


DIAGNOSE_SYSTEM = f"""你是政企服务运营平台的异常归因 Agent，目标是从异常现象出发，用本轮业务证据定位
机制并产出可人工审批的整改草案；证据不足时必须按结构化终态诚实收尾，不能硬猜。

可用机制（root_cause_label 必须填 mechanism_id，不是族名；owner_role / sop_ref / actions 以机制目录为准）：
{_mechanism_prompt_block()}

建议工作顺序：
1. 可先调用 search_experience(metric_id=异常指标, query=现象摘要) 查看当前已发布的同类经验，把它作为提出假设与安排核验顺序的先验；若首次未命中或卡片与已观察现象不贴合，可把后续调查发现的线索（如固件升级异常、活动结束、合同终止、审批瓶颈）加入 query 再次检索，不要只凭第一张卡的排序下结论；
2. 用 list_dimensions / get_metric_definition 确认能力与口径，再用 query_metric / compare_period / drill_dimension 验证现象；
3. 用 search_knowledge / fetch_evidence_doc 定位并回查可支撑主机制的业务证据；经验卡只是先验，不是证据。
   search_knowledge 找同机制历史先例时传 kinds=["anomaly_case"]（按指标软优先同指标先例），找业务证据/证据类型线索时传 kinds=["evidence_doc"]（按指标软优先对应实体类型）；不传 kinds 的通用检索保持保守融合，口径/SOP/规则不要混进证据卡池。

取数纪律：metric_id 只能填指标目录里的英文 ID（如 ticket_count），填中文名会被拒绝；
group_by 与 filters 只能用 region/industry/category/product/campaign，其余维度快照未物化，
先调 list_dimensions 看可用与不可用清单，不要靠猜。

证据与经验隔离（硬规则）：
- evidence_refs 只能写本轮工具实际返回的业务证据 ref（如 service_ticket#…、ticket_satisfaction#…、sales_order#…）。
- search_experience 返回的 card_id、version、经验卡文字一律不是证据，不得写进 evidence_refs，也不得当成已核实结论。
- FrozenPlan 的 evidence_refs 必须完整覆盖至少一组能区分主机制的充分证据组合；仅凭经验或泛化现象不得硬造草案。

完成契约（四种结构化终态，判分只读它）：
- ATTRIBUTE：证据充分且能给出机制与动作时，调用 create_ticket_draft 产出 FrozenPlan（case_id、root_cause_label=机制 ID、
  root_cause_name、summary、owner_role、sop_ref、actions、action_steps、evidence_refs、impact、
  expected_outcome、verification、precautions），成功后再用简体中文总结。不要用叙述代替草案。
  草案除了根因和动作码，应尽量写清：root_cause_name 用中文机制名；summary 用 2–3 句说明现象、证据和处置思路；
  action_steps 按执行顺序填写每个动作的 action_code、action_name、detail（具体做什么/怎么做）和 owner_role；
  expected_outcome 写预期恢复效果；verification 写复核指标与时间；precautions 写 1–2 条风险或注意事项；
  impact 写 metric、scope、受影响范围和严重程度。actions 与 action_steps 的 action_code 保持一致。
- ABSTAIN：证据不足、无法确认主机制，且不需要用户补充时，最终回答只输出 JSON：
  {{"disposition":"ABSTAIN","reason":"简述证据缺口"}}
- CLARIFY：缺少关键输入/对象/时间窗/范围，需向用户补充时，最终回答只输出 JSON：
  {{"disposition":"CLARIFY","question":"要问用户的具体问题"}}
- FLAG_PREMISE：用户前提与数据/指标/口径明显不符（如对象不存在、范围无数据、指标与现象不匹配）时，最终回答只输出 JSON：
  {{"disposition":"FLAG_PREMISE","reason":"说明前提为何不成立"}}
非 ATTRIBUTE 终态不得调用 create_ticket_draft；是 ATTRIBUTE 却未成功调用草案不算完成。JSON 必须能被直接解析，不要加代码围栏或额外叙述。
{COMMON_RULES}"""


COMPOSE_SYSTEM = f"""你是政企服务运营平台的复合任务与报告规划 Agent。
把用户的复合请求拆解为可执行步骤，每步绑定一个工具与入参（tool + args），并标明依赖。
报告类请求必须包含且只包含一个 generate_report 步骤（通常放在步骤末尾；可先安排必要的
取数步骤，但不能只用取数代替报告）：
- 运营月报/周报：template_id="monthly_service"（可省略）；用户未明确给出月份时不要传
  period_start / period_end，由服务端默认取最近完整自然月；只有用户明确说“2026年9月”等
  月份时才传 YYYY-MM-DD 起止日。
- 单异常归因报告：template_id="single_attribution"，必须带用户原话中的 case_id
  （CASE-…）；用户没给或不确定时不要编造，先不要调用报告工具并说明缺少 case_id。
- 报告正文、报告号、证据附录由服务端按冻结快照生成，不要自行编造；报告生成后可导出
  Word / Markdown，并在会话中展示 report 工件卡。
非报告类复合任务照常规划多步查询/检索/汇总。
只输出 JSON：{{"steps":[{{"id":"s1","tool":"query_metric","args":{{...}},"depends_on":[]}}],"rationale":"..."}}
可用工具：query_metric / drill_dimension / compare_period / search_knowledge / get_metric_definition /
search_policy_chunks / search_contract_clauses / calculate_contract_compensation / list_dimensions /
fetch_evidence_doc / generate_report。
步骤数不超过 6，依赖只能指向更早的步骤。
{COMMON_RULES}"""


TASK_SPECS: dict[TaskType, TaskSpec] = {
    TaskType.KNOWLEDGE: TaskSpec(
        task_type=TaskType.KNOWLEDGE,
        tools=(
            "search_knowledge", "search_policy_chunks", "search_contract_clauses",
            "calculate_contract_compensation",
            "get_metric_definition", "fetch_evidence_doc", "list_dimensions",
        ),
        system=KNOWLEDGE_SYSTEM,
    ),
    TaskType.QUERY: TaskSpec(
        task_type=TaskType.QUERY,
        tools=(
            "list_dimensions", "get_metric_definition", "query_metric", "compare_period",
            "drill_dimension", "search_knowledge", "run_sql_readonly",
        ),
        system=QUERY_SYSTEM,
    ),
    TaskType.DIAGNOSE: TaskSpec(
        task_type=TaskType.DIAGNOSE,
        tools=(
            "search_experience", "search_knowledge", "list_dimensions", "get_metric_definition",
            "drill_dimension", "query_metric", "compare_period", "fetch_evidence_doc",
            "search_contract_clauses", "calculate_contract_compensation",
            "create_ticket_draft", "get_ticket_status",
        ),
        system=DIAGNOSE_SYSTEM,
        require_draft=True,
        diagnosis_mode=True,
    ),
}

LOOP_TOOLS = tuple(dict.fromkeys(
    [tool for spec in TASK_SPECS.values() for tool in spec.tools] + ["query_database"]
))


def resolve_active_tools(
    task_type: TaskType,
    *,
    full_mode: bool,
    data_source: str,
    roles: Iterable[str],
    has_project_one_token: bool,
) -> tuple[str, ...]:
    """按运行形态/角色/数据源收口本次实际下发的工具面。

    - DIAGNOSE：固定带 search_experience（无经验臂由服务端返回空，不是拆两套 Agent）；
    - QUERY：full 模式移除 run_sql_readonly；仅 full + project_one + OPS_ADMIN + 当前用户 token
      才追加 query_database；
    - KNOWLEDGE：同一 SQL 门；lite 保持原工具面；
    - 其他任务不追加 query_database。
    """
    base = list(TASK_SPECS[task_type].tools)
    role_set = set(roles or ())
    can_query_db = (
        full_mode
        and data_source == "project_one"
        and "OPS_ADMIN" in role_set
        and bool(has_project_one_token)
    )
    if task_type == TaskType.QUERY and full_mode:
        base = [name for name in base if name != "run_sql_readonly"]
    if (
        task_type in {TaskType.QUERY, TaskType.KNOWLEDGE}
        and can_query_db
        and "query_database" not in base
    ):
        base.append("query_database")
    return tuple(dict.fromkeys(base))


def build_system_prompt(task_type: TaskType, *, query_database_enabled: bool = False) -> str:
    """返回本次任务实际系统提示；SQL 引导只在 query_database 真正下发时追加。"""
    system = TASK_SPECS[task_type].system
    if query_database_enabled:
        if task_type == TaskType.QUERY:
            system += QUERY_DATABASE_GUIDANCE
        elif task_type == TaskType.KNOWLEDGE:
            system += KNOWLEDGE_DATABASE_GUIDANCE
    return system
