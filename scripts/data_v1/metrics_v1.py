"""sentinelops_data_v1 的 10 个指标：目录口径 + 由业务事实逐行观测的 agent_metric_daily。

粒度（2026-12-18 用户确认）：
- 计数/金额：每条订单/工单/合同观测一行，value=1 或金额；查询 SUM(value)。
- SLA 超期率：每张 RESOLVED/CLOSED 工单一一行 0/1，AVG(value) 即加权超期率。
- 满意度：每条满意度评价一行分数；AVG(value) 即评价均分。
- 线索转化率：每条线索一行 0/1（WON=1）；AVG(value)=WON/全部。
- 有效合同额 / 到期合同额 / 工单积压：按日存量快照，每合同/工单每日一行 value=金额/1，查询 SUM(value)。
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal

from . import AS_OF_DATE, WINDOW_START, WINDOW_END

METRIC_COLUMNS = [
    "enterprise_id", "metric_id", "stat_date", "region", "industry", "category",
    "product_code", "campaign_id", "priority", "assignee_id", "value", "anomaly_case_id",
]

_SALES_DIMS = ["region", "industry", "product", "campaign", "stat_date"]
_TICKET_DIMS = ["region", "industry", "category", "priority", "assignee_id", "product", "stat_date"]
_CONTRACT_DIMS = ["region", "industry", "stat_date"]

METRIC_SPECS: list[dict] = [
    {
        "metricId": "sales_order_count", "domain": "SALES", "metricName": "销售订单数",
        "definition": "统计期内销售订单笔数，四态全部计入；按 ordered_at 的业务日期归属。",
        "businessDefinition": "统计期内 sales_order 行数。状态口径为全部四态（PENDING_APPROVAL/APPROVED/REJECTED/CANCELLED），不是只算已批准订单；日期口径为 DATE(ordered_at)。",
        "grain": "一笔订单一行观测，value=1；聚合 SUM(value)", "aggregation": "sum",
        "allowedDimensions": _SALES_DIMS, "allowedFilters": [*_SALES_DIMS, "anomaly_case_id"],
        "timeDimension": "stat_date", "eventTimeBasis": "DATE(ordered_at)", "owner": "sales-ops",
        "version": 2, "unit": "笔",
        "formula": "COUNT(sales_order.id) WHERE DATE(ordered_at) BETWEEN start AND end",
        "commonMistakes": ["不要只筛 APPROVED；获批订单数是另一个子集口径。", "status 没有 COMPLETED。"],
    },
    {
        "metricId": "sales_amount_by_product", "domain": "SALES", "metricName": "产品订单金额",
        "definition": "统计期内订单金额合计（total_amount），按 ordered_at 的业务日期归属。",
        "businessDefinition": "统计期内 sales_order.total_amount 之和，四态订单均计入；可按产品编码（维度名 product）分组。金额是订单快照 total_amount，不是 product_package.monthly_price。",
        "grain": "一笔订单一行观测，value=total_amount；聚合 SUM(value)", "aggregation": "sum",
        "allowedDimensions": _SALES_DIMS, "allowedFilters": [*_SALES_DIMS, "anomaly_case_id"],
        "timeDimension": "stat_date", "eventTimeBasis": "DATE(ordered_at)", "owner": "sales-ops",
        "version": 2, "unit": "元",
        "formula": "SUM(sales_order.total_amount) WHERE DATE(ordered_at) BETWEEN start AND end",
        "commonMistakes": ["不要用 product_package.monthly_price 代替订单 total_amount。", "折扣已体现在 total_amount 快照中。"],
    },
    {
        "metricId": "ticket_count", "domain": "SERVICE", "metricName": "服务工单数",
        "definition": "统计期内新建的服务工单数，按 created_at 的业务日期归属。",
        "businessDefinition": "统计期内 service_ticket 行数，四态工单全部计入；按 DATE(created_at) 归属。",
        "grain": "一张工单一行观测，value=1；聚合 SUM(value)", "aggregation": "sum",
        "allowedDimensions": _TICKET_DIMS, "allowedFilters": [*_TICKET_DIMS, "anomaly_case_id"],
        "timeDimension": "stat_date", "eventTimeBasis": "DATE(created_at)", "owner": "service-ops",
        "version": 2, "unit": "张",
        "formula": "COUNT(service_ticket.id) WHERE DATE(created_at) BETWEEN start AND end",
        "commonMistakes": ["状态四态全部计入，不要默认只算 OPEN。"],
    },
    {
        "metricId": "active_contract_amount", "domain": "CONTRACT", "metricName": "有效合同金额",
        "definition": "统计日处于有效期内且未终止的合同金额存量（逐日快照的均值/合计按日值）。",
        "businessDefinition": "对每个统计日 d，取 service_contract 中 start_date<=d<=end_date 且 status<>'TERMINATED' 的 amount 之和。EXPIRED 指截至 as_of 已到期，其在有效期内的历史日期仍计入当日有效合同金额。",
        "grain": "一合同一日一行存量快照，value=amount；聚合 SUM(value) 得到该日合同金额存量", "aggregation": "sum",
        "allowedDimensions": _CONTRACT_DIMS, "allowedFilters": [*_CONTRACT_DIMS, "anomaly_case_id"],
        "timeDimension": "stat_date", "eventTimeBasis": "按日存量（start_date..end_date，截至 as_of）", "owner": "contract-ops",
        "version": 2, "unit": "元",
        "formula": "每日 SUM(amount) WHERE start_date<=d<=end_date AND status<>'TERMINATED'",
        "commonMistakes": ["时间范围跨多天时，SUM(value) 是每日存量之和，不是任一天的有效金额；取某日存量请把 stat_date 限定为单日。", "不能把多个 contract_version 当多份合同；此指标来自 service_contract，一份合同一行。"],
    },
    {
        "metricId": "ticket_sla_breach_rate", "domain": "SERVICE", "metricName": "SLA超期率",
        "definition": "已解决/已关闭工单中 resolved_at > sla_deadline 的占比，按解决日的业务日期归属。",
        "businessDefinition": "分母为状态 RESOLVED/CLOSED 的工单（有解决时间）；分子为 resolved_at 晚于 sla_deadline 的工单。按 DATE(resolved_at) 归属。OPEN/IN_PROGRESS 且未解决的不在分母。每张工单一行 0/1，value 的 AVG 即比率（不是对日比率再平均）。",
        "grain": "一张已解决/已关闭工单一行 0/1；聚合 AVG(value)", "aggregation": "avg",
        "allowedDimensions": _TICKET_DIMS, "allowedFilters": [*_TICKET_DIMS, "anomaly_case_id"],
        "timeDimension": "stat_date", "eventTimeBasis": "DATE(resolved_at)", "owner": "service-ops",
        "version": 2, "unit": "比例（0–1）",
        "formula": "AVG(CASE WHEN resolved_at > sla_deadline THEN 1 ELSE 0 END) OVER 已解决/已关闭工单",
        "commonMistakes": ["不要用 ticket_count 作分母（它包含 OPEN/IN_PROGRESS）；分母是 RESOLVED/CLOSED。", "SLA 超期率是 AVG(value)，跨切片不可直接相加。"],
    },
    {
        "metricId": "ticket_satisfaction_avg", "domain": "SERVICE", "metricName": "工单满意度均分",
        "definition": "已关闭工单的满意度评价分数均值，按评价时间的业务日期归属。",
        "businessDefinition": "对 ticket_satisfaction.score（1–5）取平均，按 DATE(ticket_satisfaction.created_at) 归属；只覆盖有评价的 CLOSED 工单（720/936），没有评价的工单不补 0。",
        "grain": "一条满意度评价一行，value=score；聚合 AVG(value)", "aggregation": "avg",
        "allowedDimensions": _TICKET_DIMS, "allowedFilters": [*_TICKET_DIMS, "anomaly_case_id"],
        "timeDimension": "stat_date", "eventTimeBasis": "DATE(ticket_satisfaction.created_at)", "owner": "service-ops",
        "version": 2, "unit": "分（1–5）",
        "formula": "AVG(ticket_satisfaction.score) WHERE DATE(s.created_at) BETWEEN start AND end",
        "commonMistakes": ["不要用全部工单数作分母；只有已评价工单参与均值。", "不能用 satisfaction 行数反推全部 CLOSED 工单数。"],
    },
    {
        "metricId": "contract_expiring_amount", "domain": "CONTRACT", "metricName": "到期合同金额",
        "definition": "统计日在有效期内且未来 30 天内到期（不含已终止）的合同金额。",
        "businessDefinition": "对每个统计日 d，取 start_date<=d<=end_date 且 status<>'TERMINATED' 且 0 < end_date-d <= 30 天的合同 amount 之和。",
        "grain": "一合同一日一行到期窗口快照，value=amount；聚合 SUM(value) 得到该日到期金额", "aggregation": "sum",
        "allowedDimensions": _CONTRACT_DIMS, "allowedFilters": [*_CONTRACT_DIMS, "anomaly_case_id"],
        "timeDimension": "stat_date", "eventTimeBasis": "按日存量窗口（stat_date..stat_date+30 天内到期）", "owner": "contract-ops",
        "version": 2, "unit": "元",
        "formula": "每日 SUM(amount) WHERE start_date<=d<=end_date AND 0<DATEDIFF(end_date,d)<=30 AND status<>'TERMINATED'",
        "commonMistakes": ["跨多天时 SUM(value) 是每日到期金额之和；取某日到期金额请限定 stat_date 为单日。", "不要只按 status='ACTIVE' 过滤，否则无法得到历史日期。"],
    },
    {
        "metricId": "lead_conversion_rate", "domain": "SALES", "metricName": "线索转化率",
        "definition": "WON 线索数 / 全部线索数，按线索创建日期归属。",
        "businessDefinition": "以每条 sales_lead 一行 0/1（stage='WON' 为 1，其余四态为 0）；AVG(value)=WON/全部线索。按 DATE(sales_lead.created_at) 归属。不是 WON/(WON+QUALIFIED)。",
        "grain": "一条线索一行 0/1；聚合 AVG(value)", "aggregation": "avg",
        "allowedDimensions": _CONTRACT_DIMS, "allowedFilters": [*_CONTRACT_DIMS, "anomaly_case_id"],
        "timeDimension": "stat_date", "eventTimeBasis": "DATE(sales_lead.created_at)", "owner": "sales-ops",
        "version": 2, "unit": "比例（0–1）",
        "formula": "AVG(CASE WHEN stage='WON' THEN 1 ELSE 0 END) OVER sales_lead",
        "commonMistakes": ["分母是全部线索，不是仅 NEW/QUALIFIED。", "比率指标用 AVG(value)，不要 SUM。"],
    },
    {
        "metricId": "renewal_amount", "domain": "CONTRACT", "metricName": "续约金额",
        "definition": "原合同到期后 30 天内生效的新合同金额（同一企业），按新合同生效日归属。",
        "businessDefinition": "若同一企业存在另一份非 TERMINATED 合同 p，使其 end_date < c.start_date 且 (c.start_date - p.end_date)<=30 天，则 c 是一条续约合同，在 DATE(c.start_date) 记 c.amount。每份新合同最多记一次。",
        "grain": "一份续约合同一行，value=amount；聚合 SUM(value)", "aggregation": "sum",
        "allowedDimensions": _CONTRACT_DIMS, "allowedFilters": [*_CONTRACT_DIMS, "anomaly_case_id"],
        "timeDimension": "stat_date", "eventTimeBasis": "DATE(c.start_date)（新合同生效日）", "owner": "contract-ops",
        "version": 2, "unit": "元",
        "formula": "SUM(c.amount) WHERE EXISTS p 同企业、p.status<>'TERMINATED'、0<DATEDIFF(c.start_date,p.end_date)<=30",
        "commonMistakes": ["不是所有合同金额，只有满足 30 天内续约识别规则的新合同。", "原合同 TERMINATED 不算正常到期续约。"],
    },
    {
        "metricId": "ticket_backlog_count", "domain": "SERVICE", "metricName": "工单积压量",
        "definition": "截至统计日结束仍未关闭的工单存量（按终态回推的逐日快照）。",
        "businessDefinition": "对每张工单从创建日到退出日逐日计 1：CLOSED 在 resolved_at 当日退出（统计 d<DATE(resolved_at)）；RESOLVED 仍计（状态未关闭）；OPEN/IN_PROGRESS 自创建日起一直计到 as_of。按企业/类别/优先级/处理人/产品切片。",
        "grain": "一张未关闭工单一日一行，value=1；聚合 SUM(value) 得到该日积压量", "aggregation": "sum",
        "allowedDimensions": _TICKET_DIMS, "allowedFilters": [*_TICKET_DIMS, "anomaly_case_id"],
        "timeDimension": "stat_date", "eventTimeBasis": "按日存量（创建日..退出日/as_of）", "owner": "service-ops",
        "version": 2, "unit": "张",
        "formula": "每日 SUM(1) OVER 工单：DATE(created_at)<=d AND (status!='CLOSED' OR d<DATE(resolved_at))",
        "commonMistakes": ["跨多天时 SUM(value) 是每日积压量之和；取某日积压请把 stat_date 限定为单日。", "CLOSED 工单在 resolved_at 日退出；RESOLVED 未关闭仍计。"],
    },
]


def metric_catalog_for_export() -> list[dict]:
    """导出给项目二/P1 网关的目录（兼容旧字段并带口径扩展）。"""
    out = []
    for spec in METRIC_SPECS:
        out.append({
            "metricId": spec["metricId"], "domain": spec["domain"], "metricName": spec["metricName"],
            "definition": spec["definition"], "allowedDimensions": spec["allowedDimensions"],
            "aggregation": spec["aggregation"], "owner": spec["owner"], "version": spec["version"],
            "allowedFilters": spec["allowedFilters"], "timeDimension": spec["timeDimension"],
            "eventTimeBasis": spec["eventTimeBasis"], "unit": spec["unit"],
            "businessDefinition": spec["businessDefinition"], "grain": spec["grain"],
            "formula": spec["formula"], "commonMistakes": spec["commonMistakes"],
        })
    return out


def _val(value) -> Decimal:
    return Decimal(value)


def build_metric_rows(core: dict[str, list[dict]]) -> list[tuple]:
    """从 core 事实生成 agent_metric_daily 行（列顺序 METRIC_COLUMNS，id 由落库时补）。"""
    customers = {c["id"]: c for c in core["enterprise_customer"]}
    orders = core["sales_order"]
    contracts = core["service_contract"]
    tickets = core["service_ticket"]
    sats = core["ticket_satisfaction"]
    leads = core["sales_lead"]

    orders_by_id = {o["id"]: o for o in orders}
    contracts_by_id = {c["id"]: c for c in contracts}
    products_by_id = {p["id"]: p for p in core["product_package"]}
    ticket_by_id = {t["id"]: t for t in tickets}

    def ticket_product_code(ticket: dict) -> str | None:
        cid = ticket.get("contract_id")
        if cid is None:
            return None
        contract = contracts_by_id[cid]
        order = orders_by_id[contract["order_id"]]
        return products_by_id[order["product_id"]]["product_code"]

    def base_ent(enterprise_id: int) -> dict:
        return customers[enterprise_id]

    rows: list[tuple] = []
    # 1/2 销售订单数、销售金额
    for o in orders:
        c = base_ent(o["enterprise_id"])
        date_s = o["ordered_at"][:10]
        rows.append((o["enterprise_id"], "sales_order_count", date_s, c["region"], c["industry"], None,
                     products_by_id[o["product_id"]]["product_code"], o["campaign_id"], None, None,
                     Decimal("1.0000"), None))
        rows.append((o["enterprise_id"], "sales_amount_by_product", date_s, c["region"], c["industry"], None,
                     products_by_id[o["product_id"]]["product_code"], o["campaign_id"], None, None,
                     _val(o["total_amount"]), None))
    # 3/4/5/6 工单相关
    for t in tickets:
        c = base_ent(t["enterprise_id"])
        pcode = ticket_product_code(t)
        common = (t["enterprise_id"], c["region"], c["industry"], t["category"], pcode, None,
                  t["priority"], t["assignee_id"])
        rows.append((common[0], "ticket_count", t["created_at"][:10], *common[1:], Decimal("1.0000"), None))
        if t["status"] in ("RESOLVED", "CLOSED") and t["resolved_at"]:
            breach = Decimal("1.0000") if t["resolved_at"] > t["sla_deadline"] else Decimal("0.0000")
            rows.append((common[0], "ticket_sla_breach_rate", t["resolved_at"][:10], *common[1:], breach, None))
    for s in sats:
        t = ticket_by_id[s["ticket_id"]]
        c = base_ent(t["enterprise_id"])
        pcode = ticket_product_code(t)
        rows.append((t["enterprise_id"], "ticket_satisfaction_avg", s["created_at"][:10], c["region"],
                     c["industry"], t["category"], pcode, None, t["priority"], t["assignee_id"],
                     Decimal(s["score"]).quantize(Decimal("0.0001")), None))
    # 7 工单积压（逐日）
    as_of = date.fromisoformat(AS_OF_DATE)
    for t in tickets:
        start_d = date.fromisoformat(t["created_at"][:10])
        if t["status"] == "CLOSED" and t["resolved_at"]:
            stop_d = date.fromisoformat(t["resolved_at"][:10]) - timedelta(days=1)
        else:
            stop_d = as_of
        if stop_d < start_d:
            continue
        c = base_ent(t["enterprise_id"])
        pcode = ticket_product_code(t)
        d = start_d
        prefix = (t["enterprise_id"], "ticket_backlog_count")
        dims = (c["region"], c["industry"], t["category"], pcode, None, t["priority"], t["assignee_id"])
        while d <= stop_d:
            rows.append((prefix[0], prefix[1], d.isoformat(), *dims, Decimal("1.0000"), None))
            d += timedelta(days=1)
    # 8/9/10 合同类：有效合同、到期合同、续约
    window_start = date.fromisoformat(WINDOW_START)
    for c in contracts:
        ent = base_ent(c["enterprise_id"])
        start_d = date.fromisoformat(c["start_date"])
        end_d = date.fromisoformat(c["end_date"])
        if c["status"] == "TERMINATED":
            continue
        # active_contract_amount: [max(start,window_start), min(end,as_of)]
        d0 = max(start_d, window_start)
        d1 = min(end_d, as_of)
        d = d0
        while d <= d1:
            rows.append((c["enterprise_id"], "active_contract_amount", d.isoformat(), ent["region"],
                         ent["industry"], None, None, None, None, None, _val(c["amount"]), None))
            d += timedelta(days=1)
        # contract_expiring_amount: d in [max(start, end-30, window_start), min(end-1, as_of)]
        e0 = max(start_d, end_d - timedelta(days=30), window_start)
        e1 = min(end_d - timedelta(days=1), as_of)
        d = e0
        while d <= e1:
            rows.append((c["enterprise_id"], "contract_expiring_amount", d.isoformat(), ent["region"],
                         ent["industry"], None, None, None, None, None, _val(c["amount"]), None))
            d += timedelta(days=1)
    # renewal：同企业非 TERMINATED 原合同到期后 30 天内生效的新合同
    contracts_by_ent: dict[int, list[dict]] = defaultdict(list)
    for c in contracts:
        contracts_by_ent[c["enterprise_id"]].append(c)
    for c in contracts:
        start_d = date.fromisoformat(c["start_date"])
        is_renewal = False
        for p in contracts_by_ent[c["enterprise_id"]]:
            if p["id"] == c["id"] or p["status"] == "TERMINATED":
                continue
            p_end = date.fromisoformat(p["end_date"])
            if 0 < (start_d - p_end).days <= 30:
                is_renewal = True
                break
        if is_renewal:
            ent = base_ent(c["enterprise_id"])
            rows.append((c["enterprise_id"], "renewal_amount", c["start_date"], ent["region"], ent["industry"],
                         None, None, None, None, None, _val(c["amount"]), None))
    # 11 线索转化率
    for l in leads:
        c = base_ent(l["enterprise_id"])
        win = Decimal("1.0000") if l["stage"] == "WON" else Decimal("0.0000")
        rows.append((l["enterprise_id"], "lead_conversion_rate", l["created_at"][:10], c["region"], c["industry"],
                     None, None, None, None, None, win, None))

    return rows


# metrics whose declared aggregation is average (for reconciliation / query tests)
AVG_METRICS = {s["metricId"] for s in METRIC_SPECS if s["aggregation"] == "avg"}
SUM_METRICS = {s["metricId"] for s in METRIC_SPECS if s["aggregation"] == "sum"}
