"""sentinelops_data_v1 的 DQ / 验收（对冻结 SQLite 包；D2 后另有 MySQL 复核脚本）。

输出结构：{"allPassed": bool, "checkedAt": null, "summary": {...}, "checks": [{"id","title","passed","actual","expected"}]}
只做读取与断言记录，不修改数据。
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from .metrics_v1 import AVG_METRICS, METRIC_SPECS

AS_OF = date(2026, 9, 30)
WINDOW_START = date(2025, 7, 1)


def _jsonable(value: Any) -> Any:
    """报告落 JSON 前的归一化：set→排序 list、tuple→list、Decimal→float。"""
    from decimal import Decimal
    if isinstance(value, set):
        return sorted((_jsonable(x) for x in value), key=lambda x: str(x))
    if isinstance(value, (tuple, list)):
        return [_jsonable(x) for x in value]
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return str(value)
    return value


class Checks:
    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def add(self, cid: str, title: str, passed: bool, actual: Any, expected: Any = None) -> None:
        item = {"id": cid, "title": title, "passed": bool(passed), "actual": _jsonable(actual)}
        if expected is not None:
            item["expected"] = _jsonable(expected)
        self.items.append(item)

    def eq(self, cid: str, title: str, actual: Any, expected: Any) -> None:
        self.add(cid, title, actual == expected, actual, expected)

    @property
    def all_passed(self) -> bool:
        return all(i["passed"] for i in self.items)


def _scalar(con: sqlite3.Connection, sql: str, params: tuple = ()) -> Any:
    row = con.execute(sql, params).fetchone()
    return row[0] if row else None


def _rows(con: sqlite3.Connection, sql: str, params: tuple = ()) -> list[tuple]:
    return [tuple(r) for r in con.execute(sql, params).fetchall()]


def verify_pack(out: Path) -> dict:
    out = Path(out)
    sqlite_path = out / "sentinelops_data_v1.sqlite"
    con = sqlite3.connect(str(sqlite_path))
    con.row_factory = sqlite3.Row
    c = Checks()
    def q(sql: str, params: tuple = ()) -> Any:
        return _scalar(con, sql, params)
    def rows(sql: str, params: tuple = ()) -> list[tuple]:
        return _rows(con, sql, params)

    # ---- DQ-01 规模 ----
    counts = {t: q(f"SELECT COUNT(*) FROM {t}") for t in (
        "enterprise_customer", "product_package", "marketing_campaign", "sales_lead", "sales_order",
        "service_contract", "service_ticket", "ticket_satisfaction", "user_account", "user_role",
        "customer_manager_assignment", "agent_metric_daily", "agent_runtime_anomaly",
        "contract_document", "contract_version", "contract_clause", "contract_sla_term", "contract_penalty_tier",
    )}
    target = {"enterprise_customer": 72, "product_package": 8, "marketing_campaign": 54, "sales_lead": 216,
              "sales_order": 864, "service_contract": 560, "service_ticket": 1728, "ticket_satisfaction": 720,
              "user_account": 16, "user_role": 2, "customer_manager_assignment": 72,
              "agent_runtime_anomaly": 50, "contract_document": 24, "contract_version": 37,
              "contract_clause": 5151, "contract_sla_term": 259, "contract_penalty_tier": 148}
    for t, want in target.items():
        c.eq(f"DQ-01:{t}", f"{t} 行数目标", counts[t], want)
    c.add("DQ-01:contract-approx", "service_contract 约 550（500–620）", 500 <= counts["service_contract"] <= 620, counts["service_contract"])

    # ---- DQ-01b 6×6 客户矩阵 ----
    bad_industry = rows("SELECT industry, COUNT(*) FROM enterprise_customer GROUP BY industry HAVING COUNT(*)<>12")
    bad_region = rows("SELECT region, COUNT(*) FROM enterprise_customer GROUP BY region HAVING COUNT(*)<>12")
    cells = rows("SELECT region, industry, COUNT(*) FROM enterprise_customer GROUP BY region, industry HAVING COUNT(*)<>2")
    c.eq("DQ-01b:industry", "6 个行业各 12 家", bad_industry, [])
    c.eq("DQ-01b:region", "6 个区域各 12 家", bad_region, [])
    c.eq("DQ-01b:cell", "6 行业×6 区域每格 2 家（共 36 格）", cells, [])
    c.eq("DQ-01b:customers-kept", "保留旧 24 家客户 id/名称/行业/区域（id 1..24 客户企业01..24）",
         q("SELECT COUNT(*) FROM enterprise_customer WHERE id BETWEEN 1 AND 24 AND enterprise_name=printf('客户企业%02d', id)"), 24)

    # ---- DQ-02 测试残留与自造状态（SQLite 无 REGEXP，用 Python）----
    bad_ent = [r[0] for r in rows("SELECT enterprise_name||'|'||credit_code FROM enterprise_customer")
               if re.search(r"冒烟|闭环|测试|E2E|SMOKE", r[0], re.I) or re.match(r"^(SMOKE|E2E|DEMO|TEST)", r[0].split("|")[1], re.I)]
    bad_prod = [r[0] for r in rows("SELECT product_name||'|'||product_code FROM product_package")
                if re.search(r"冒烟|闭环|测试|E2E|SMOKE", r[0], re.I) or re.match(r"^(SMOKE|E2E|DEMO|TEST)", r[0].split("|")[1], re.I)]
    bad_order_no = q("SELECT COUNT(*) FROM sales_order WHERE order_no GLOB 'LOAD*' OR order_no GLOB 'E2E*' OR order_no GLOB 'SMOKE*' OR order_no GLOB 'TEST*'")
    c.eq("DQ-02:enterprise", "企业无测试残留", bad_ent, [])
    c.eq("DQ-02:product", "产品无测试残留", bad_prod, [])
    c.eq("DQ-02:order-no", "订单号无 LOAD/E2E/SMOKE/TEST 前缀", bad_order_no, 0)
    c.eq("DQ-02:amounts", "订单金额均为正", q("SELECT COUNT(*) FROM sales_order WHERE total_amount<=0"), 0)
    c.eq("DQ-02:no-completed", "sales_order 无 COMPLETED", q("SELECT COUNT(*) FROM sales_order WHERE status='COMPLETED'"), 0)

    # ---- 枚举 & 覆盖 ----
    order_status = dict(rows("SELECT status, COUNT(*) FROM sales_order GROUP BY status"))
    c.eq("ENUM:order-statuses", "订单四态齐全且无自造值", set(order_status), {"PENDING_APPROVAL", "APPROVED", "REJECTED", "CANCELLED"})
    appr_rate = order_status.get("APPROVED", 0) / counts["sales_order"]
    c.add("ENUM:approved-rate", "APPROVED 占 60%–70%", 0.60 <= appr_rate <= 0.70, round(appr_rate, 4))
    c.eq("ENUM:approved-count", "APPROVED 订单数 560", order_status.get("APPROVED"), 560)
    contract_status = dict(rows("SELECT status, COUNT(*) FROM service_contract GROUP BY status"))
    c.eq("ENUM:contract-statuses", "合同 ACTIVE/EXPIRED/TERMINATED 均出现且无 DRAFT", set(contract_status), {"ACTIVE", "EXPIRED", "TERMINATED"})
    ticket_status = dict(rows("SELECT status, COUNT(*) FROM service_ticket GROUP BY status"))
    n_ticket = counts["service_ticket"]
    c.eq("ENUM:ticket-statuses", "工单四态齐全", set(ticket_status), {"OPEN", "IN_PROGRESS", "RESOLVED", "CLOSED"})
    c.add("ENUM:closed-rate", "CLOSED 占 40%–55%", 0.40 <= ticket_status["CLOSED"] / n_ticket <= 0.55, round(ticket_status["CLOSED"] / n_ticket, 4))
    c.add("ENUM:resolved-rate", "RESOLVED 占 20%–30%", 0.20 <= ticket_status["RESOLVED"] / n_ticket <= 0.30, round(ticket_status["RESOLVED"] / n_ticket, 4))
    c.add("ENUM:inprogress-rate", "IN_PROGRESS 占 10%–20%", 0.10 <= ticket_status["IN_PROGRESS"] / n_ticket <= 0.20, round(ticket_status["IN_PROGRESS"] / n_ticket, 4))
    c.add("ENUM:open-rate", "OPEN 占 5%–15%", 0.05 <= ticket_status["OPEN"] / n_ticket <= 0.15, round(ticket_status["OPEN"] / n_ticket, 4))
    c.eq("ENUM:ticket-category", "四类工单均出现", set(dict(rows("SELECT category, COUNT(*) FROM service_ticket GROUP BY category"))), {"CLOUD", "IOT", "NETWORK", "ACCOUNT"})
    c.eq("ENUM:ticket-priority", "四档优先级均出现", set(dict(rows("SELECT priority, COUNT(*) FROM service_ticket GROUP BY priority"))), {"LOW", "NORMAL", "HIGH", "URGENT"})
    sat_scores = dict(rows("SELECT score, COUNT(*) FROM ticket_satisfaction GROUP BY score"))
    c.eq("ENUM:sat-scores", "满意度 1–5 分均出现", set(sat_scores), {1, 2, 3, 4, 5})
    c.add("ENUM:sat-not-2-3", "满意度非 2/3 分集中（2+3 占比 <60%）", (sat_scores[2] + sat_scores[3]) / counts["ticket_satisfaction"] < 0.60,
          round((sat_scores[2] + sat_scores[3]) / counts["ticket_satisfaction"], 4))
    c.eq("ENUM:lead-stage", "线索五态齐全", set(dict(rows("SELECT stage, COUNT(*) FROM sales_lead GROUP BY stage"))), {"NEW", "QUALIFIED", "PROPOSAL", "WON", "LOST"})
    c.eq("ENUM:campaign-type", "活动三类齐全", set(dict(rows("SELECT campaign_type, COUNT(*) FROM marketing_campaign GROUP BY campaign_type"))), {"DISCOUNT", "COUPON", "REFERRAL"})
    c.eq("ENUM:campaign-status", "活动三态齐全", set(dict(rows("SELECT status, COUNT(*) FROM marketing_campaign GROUP BY status"))), {"DRAFT", "ACTIVE", "ENDED"})
    c.eq("ENUM:campaign-region", "活动 6 区域×9", rows("SELECT region, COUNT(*) FROM marketing_campaign GROUP BY region HAVING COUNT(*)<>9"), [])
    c.eq("ENUM:campaign-types-per-region", "每区域活动三类均出现", rows("SELECT region, COUNT(DISTINCT campaign_type) FROM marketing_campaign GROUP BY region HAVING COUNT(DISTINCT campaign_type)<>3"), [])
    c.eq("ENUM:customer-status", "客户状态非单一枚举值", len(rows("SELECT DISTINCT status FROM enterprise_customer")), 2)
    c.eq("ENUM:product-status", "产品状态非单一枚举值", len(rows("SELECT DISTINCT status FROM product_package")), 2)
    # 产品均有订单和合同
    c.eq("COVER:product-orders", "8 个产品均有订单", rows("SELECT p.id FROM product_package p LEFT JOIN sales_order o ON o.product_id=p.id GROUP BY p.id HAVING COUNT(o.id)=0"), [])
    c.eq("COVER:product-contracts", "8 个产品均有合同", rows("SELECT p.id FROM product_package p LEFT JOIN sales_order o ON o.product_id=p.id LEFT JOIN service_contract c ON c.order_id=o.id GROUP BY p.id HAVING COUNT(c.id)=0"), [])
    c.eq("COVER:manager-count", "6 位经理各负责 12 家", rows("SELECT manager_id, COUNT(*) FROM customer_manager_assignment GROUP BY manager_id HAVING COUNT(*)<>12"), [])
    c.eq("COVER:one-manager-per-enterprise", "每企业仅 1 位基线经理", rows("SELECT enterprise_id, COUNT(*) FROM customer_manager_assignment GROUP BY enterprise_id HAVING COUNT(*)<>1"), [])
    c.eq("COVER:manager-region", "每位经理覆盖 6 个区域、各 2 家", rows("SELECT a.manager_id, COUNT(DISTINCT e.region) FROM customer_manager_assignment a JOIN enterprise_customer e ON e.id=a.enterprise_id GROUP BY a.manager_id HAVING COUNT(DISTINCT e.region)<>6"), [])
    c.eq("COVER:manager-industry", "每位经理覆盖 6 个行业、各 2 家", rows("SELECT a.manager_id, COUNT(DISTINCT e.industry) FROM customer_manager_assignment a JOIN enterprise_customer e ON e.id=a.enterprise_id GROUP BY a.manager_id HAVING COUNT(DISTINCT e.industry)<>6"), [])
    c.eq("COVER:leads-per-enterprise", "每企业 3 条线索", rows("SELECT enterprise_id, COUNT(*) FROM sales_lead GROUP BY enterprise_id HAVING COUNT(*)<>3"), [])
    c.eq("COVER:tickets-per-enterprise", "每企业 24 张工单", rows("SELECT enterprise_id, COUNT(*) FROM service_ticket GROUP BY enterprise_id HAVING COUNT(*)<>24"), [])
    c.eq("COVER:orders-per-enterprise", "每企业 12 笔订单", rows("SELECT enterprise_id, COUNT(*) FROM sales_order GROUP BY enterprise_id HAVING COUNT(*)<>12"), [])
    c.eq("COVER:leads-manager", "线索经理=企业分配经理", q("SELECT COUNT(*) FROM sales_lead l LEFT JOIN customer_manager_assignment a ON a.enterprise_id=l.enterprise_id AND a.manager_id=l.manager_id WHERE a.manager_id IS NULL"), 0)
    c.eq("COVER:orders-manager", "订单经理=企业分配经理", q("SELECT COUNT(*) FROM sales_order o LEFT JOIN customer_manager_assignment a ON a.enterprise_id=o.enterprise_id AND a.manager_id=o.manager_id WHERE a.manager_id IS NULL"), 0)
    c.add("COVER:manager-orders", "每位经理有多条订单/线索/工单样本",
          q("SELECT COUNT(DISTINCT manager_id) FROM sales_order") == 6 and q("SELECT COUNT(DISTINCT manager_id) FROM sales_lead") == 6 and q("SELECT COUNT(DISTINCT assignee_id) FROM service_ticket") == 6, True)

    # ---- DQ-03 订单↔合同 ----
    bad_pair = rows("""SELECT o.id FROM sales_order o LEFT JOIN service_contract c ON c.order_id=o.id
                       GROUP BY o.id HAVING (o.status='APPROVED' AND COUNT(c.id)<>1) OR (o.status<>'APPROVED' AND COUNT(c.id)<>0)""")
    c.eq("DQ-03:pair", "APPROVED 订单↔合同严格 1:1；非批准订单 0 合同", bad_pair, [])
    c.eq("DQ-03:cross-enterprise", "合同企业与订单企业一致", q("SELECT COUNT(*) FROM sales_order o JOIN service_contract c ON c.order_id=o.id WHERE c.enterprise_id<>o.enterprise_id"), 0)
    c.eq("DQ-03:amount", "合同金额=订单 total_amount", q("SELECT COUNT(*) FROM sales_order o JOIN service_contract c ON c.order_id=o.id WHERE ABS(c.amount-o.total_amount)>0.0001"), 0)
    c.eq("DQ-03:order-id-unique", "service_contract.order_id 唯一", q("SELECT COUNT(*) FROM (SELECT order_id FROM service_contract GROUP BY order_id HAVING COUNT(*)>1)"), 0)
    c.eq("DQ-03:bad-status-date", "合同状态与到期日逻辑（非 TERMINATED：end<as_of↔EXPIRED，end>=as_of↔ACTIVE）",
         q("SELECT COUNT(*) FROM service_contract WHERE status<>'TERMINATED' AND ((end_date<date('2026-09-30') AND status<>'EXPIRED') OR (end_date>=date('2026-09-30') AND status<>'ACTIVE'))"), 0)
    c.eq("DQ-03:positive", "合同金额/订单数量/订单金额均为正", q("SELECT COUNT(*) FROM service_contract WHERE amount<=0") + q("SELECT COUNT(*) FROM sales_order WHERE quantity<=0 OR total_amount<=0"), 0)

    # ---- DQ-04 工单 ----
    null_contract_rate = q("SELECT 1.0*COUNT(*)/(SELECT COUNT(*) FROM service_ticket) FROM service_ticket WHERE contract_id IS NULL")
    c.add("DQ-04:contract-nonnull", "工单 contract_id 非空率 ≥95%", null_contract_rate <= 0.05, round(null_contract_rate, 4), "≤0.05")
    c.eq("DQ-04:cross-enterprise", "工单企业=合同企业", q("SELECT COUNT(*) FROM service_ticket t JOIN service_contract c ON c.id=t.contract_id WHERE t.enterprise_id<>c.enterprise_id"), 0)
    c.eq("DQ-04:bad-state-time", "status↔resolved_at 一致、resolved_at≥created_at、sla_deadline>created_at",
         q("""SELECT COUNT(*) FROM service_ticket WHERE (status IN ('RESOLVED','CLOSED') AND resolved_at IS NULL)
              OR (status NOT IN ('RESOLVED','CLOSED') AND resolved_at IS NOT NULL)
              OR (resolved_at IS NOT NULL AND resolved_at<created_at) OR sla_deadline<=created_at"""), 0)
    breach_q = q("""SELECT COUNT(*) FROM service_ticket WHERE status IN ('RESOLVED','CLOSED') AND resolved_at>sla_deadline""")
    settled = q("SELECT COUNT(*) FROM service_ticket WHERE status IN ('RESOLVED','CLOSED')")
    breach_rate = breach_q / settled
    c.add("DQ-04:sla-rate", "SLA 超期率 15%–25%", 0.15 <= breach_rate <= 0.25, round(breach_rate, 4), "0.15–0.25")
    c.eq("DQ-04:breach-count", "SLA 超期工单数=288", breach_q, 288)
    assignee_rate = q("SELECT 1.0*COUNT(*)/(SELECT COUNT(*) FROM service_ticket) FROM service_ticket WHERE assignee_id IS NULL")
    c.add("DQ-04:assignee-nonnull", "assignee_id 非空率 ≥95%", assignee_rate <= 0.05, round(assignee_rate, 4), "≤0.05")
    c.eq("DQ-04:assignee-role", "assignee_id 均为客服参照用户 (9..14)", q("SELECT COUNT(*) FROM service_ticket WHERE assignee_id IS NULL OR assignee_id NOT BETWEEN 9 AND 14"), 0)
    c.eq("DQ-04:created-by", "created_by 存在且为参照用户", q("SELECT COUNT(*) FROM service_ticket t LEFT JOIN user_account u ON u.id=t.created_by WHERE u.id IS NULL"), 0)
    c.eq("DQ-04:contract-orphan", "工单 contract_id/enterprise 无孤儿", q("SELECT COUNT(*) FROM service_ticket t LEFT JOIN service_contract c ON c.id=t.contract_id WHERE t.contract_id IS NOT NULL AND c.id IS NULL"), 0)

    # ---- DQ-05 满意度 ----
    c.eq("DQ-05:invalid", "满意度只挂 CLOSED 且 score∈1..5", q("""SELECT COUNT(*) FROM ticket_satisfaction s JOIN service_ticket t ON t.id=s.ticket_id
              WHERE t.status<>'CLOSED' OR s.score NOT BETWEEN 1 AND 5"""), 0)
    c.eq("DQ-05:distinct-scores", "满意度不同分值数=5", q("SELECT COUNT(DISTINCT score) FROM ticket_satisfaction"), 5)
    rated_rate = q("""SELECT COUNT(s.id)*1.0/COUNT(*) FROM service_ticket t LEFT JOIN ticket_satisfaction s ON s.ticket_id=t.id WHERE t.status='CLOSED'""")
    c.add("DQ-05:coverage", "CLOSED 工单评价覆盖率 70%–85%", 0.70 <= rated_rate <= 0.85, round(rated_rate, 4), "0.70–0.85")
    c.eq("DQ-05:created-after-resolved", "满意度时间晚于 resolved_at", q("SELECT COUNT(*) FROM ticket_satisfaction s JOIN service_ticket t ON t.id=s.ticket_id WHERE s.created_at<=t.resolved_at"), 0)
    c.eq("DQ-05:unique-per-ticket", "每单最多一条满意度", q("SELECT COUNT(*) FROM (SELECT ticket_id FROM ticket_satisfaction GROUP BY ticket_id HAVING COUNT(*)>1)"), 0)

    # ---- DQ-06 活动关联 ----
    c.eq("DQ-06:bad-link", "活动关联区域/时间不匹配=0", q("""SELECT COUNT(*) FROM sales_order o JOIN marketing_campaign c ON c.id=o.campaign_id JOIN enterprise_customer e ON e.id=o.enterprise_id
              WHERE c.region<>e.region OR o.ordered_at<c.start_at OR o.ordered_at>c.end_at"""), 0)
    linked_rate = q("SELECT COUNT(campaign_id)*1.0/COUNT(*) FROM sales_order")
    c.add("DQ-06:linked-rate", "有活动订单占比 50%–70%", 0.50 <= linked_rate <= 0.70, round(linked_rate, 4), "0.50–0.70")
    c.eq("DQ-06:draft-not-linked", "DRAFT 活动不被订单引用", q("SELECT COUNT(*) FROM sales_order o JOIN marketing_campaign c ON c.id=o.campaign_id WHERE c.status='DRAFT'"), 0)
    c.eq("DQ-06:campaign-used", "每个非 DRAFT 活动至少 1 笔订单", q("SELECT COUNT(*) FROM marketing_campaign c WHERE c.status<>'DRAFT' AND NOT EXISTS (SELECT 1 FROM sales_order o WHERE o.campaign_id=c.id)"), 0)
    c.eq("DQ-06:linked-status", "有活动订单只关联 ENDED/ACTIVE 活动", q("SELECT COUNT(*) FROM sales_order o JOIN marketing_campaign c ON c.id=o.campaign_id WHERE c.status NOT IN ('ENDED','ACTIVE')"), 0)

    # ---- DQ-07 时间窗 ----
    c.eq("DQ-07:order-window", "订单不在窗口外", q("SELECT COUNT(*) FROM sales_order WHERE ordered_at<'2025-07-01 00:00:00' OR ordered_at>='2026-10-01 00:00:00'"), 0)
    c.eq("DQ-07:ticket-window", "工单不在窗口外", q("SELECT COUNT(*) FROM service_ticket WHERE created_at<'2025-07-01 00:00:00' OR created_at>='2026-10-01 00:00:00'"), 0)
    c.eq("DQ-07:other-window", "线索/满意度/活动/合同开始均不晚于 as_of",
         q("SELECT COUNT(*) FROM sales_lead WHERE created_at>'2026-09-30 23:59:59' OR updated_at>'2026-09-30 23:59:59' OR (next_follow_up_at IS NOT NULL AND next_follow_up_at>'2026-09-30 23:59:59')")
         + q("SELECT COUNT(*) FROM ticket_satisfaction WHERE created_at>'2026-09-30 23:59:59'")
         + q("SELECT COUNT(*) FROM marketing_campaign WHERE start_at>'2026-09-30 23:59:59' OR end_at>'2026-09-30 23:59:59' OR created_at>'2026-09-30 23:59:59'")
         + q("SELECT COUNT(*) FROM service_contract WHERE start_date>'2026-09-30'")
         + q("SELECT COUNT(*) FROM sales_order WHERE updated_at>'2026-09-30 23:59:59'")
         + q("SELECT COUNT(*) FROM service_ticket WHERE updated_at>'2026-09-30 23:59:59' OR (resolved_at IS NOT NULL AND resolved_at>'2026-09-30 23:59:59')"), 0)
    c.eq("DQ-07:order-window-lower", "订单不早于窗口起点", q("SELECT COUNT(*) FROM sales_order WHERE ordered_at<'2025-07-01 00:00:00'"), 0)

    # ---- DQ-08 指标 ----
    known = {m["metricId"] for m in METRIC_SPECS}
    c.eq("DQ-08:unknown-metric", "agent_metric_daily 无未知 metric_id", q("SELECT COUNT(*) FROM agent_metric_daily WHERE metric_id NOT IN (" + ",".join("?" * len(known)) + ")", tuple(sorted(known))), 0)
    c.eq("DQ-08:window", "指标 stat_date 全在窗口", q("SELECT COUNT(*) FROM agent_metric_daily WHERE stat_date<'2025-07-01' OR stat_date>'2026-09-30'"), 0)
    c.eq("DQ-08:ten-metrics", "10 个指标均出现", q("SELECT COUNT(DISTINCT metric_id) FROM agent_metric_daily"), 10)
    metric_rows = dict(rows("SELECT metric_id, COUNT(*) FROM agent_metric_daily GROUP BY metric_id"))
    expected_metric_rows = {"sales_order_count": 864, "sales_amount_by_product": 864, "ticket_count": 1728,
                            "active_contract_amount": 121345, "ticket_sla_breach_rate": 1368,
                            "ticket_satisfaction_avg": 720, "contract_expiring_amount": 4067,
                            "lead_conversion_rate": 216, "renewal_amount": 69, "ticket_backlog_count": 177181}
    c.eq("DQ-08:row-counts", "10 个指标 fact-grain 行数符合预期", metric_rows, expected_metric_rows)
    c.eq("DQ-08:null-enterprise", "指标行无 enterprise_id 归属缺失", q("SELECT COUNT(*) FROM agent_metric_daily WHERE enterprise_id IS NULL OR enterprise_id<=0"), 0)
    # 每个指标允许维度至少有一个非空值（物化）
    dim_cols = {"region": "region", "industry": "industry", "category": "category", "priority": "priority",
                "assignee_id": "assignee_id", "product": "product_code", "campaign": "campaign_id", "stat_date": "stat_date"}
    missing_dims = []
    for spec in METRIC_SPECS:
        for dim in spec["allowedDimensions"]:
            col = dim_cols[dim]
            if q(f"SELECT COUNT(*) FROM agent_metric_daily WHERE metric_id=? AND \"{col}\" IS NOT NULL", (spec["metricId"],)) == 0:
                missing_dims.append((spec["metricId"], dim))
    c.eq("DQ-08:dims-materialized", "每个指标声明的维度均物化（非全空）", missing_dims, [])

    # ---- 指标对账 ----
    checks_recon = []
    def recon(name: str, actual: float, expected: float, tol: float = 1e-6) -> None:
        ok = abs(actual - expected) <= tol
        checks_recon.append({"metricId": name, "actual": round(actual, 6), "expected": round(expected, 6), "passed": ok})
        c.add(f"RECON:{name}", f"指标 {name} 与业务事实对账", ok, round(actual, 6), round(expected, 6))

    recon("sales_order_count", q("SELECT COALESCE(SUM(value),0) FROM agent_metric_daily WHERE metric_id='sales_order_count'"), q("SELECT COUNT(*) FROM sales_order"))
    recon("sales_amount_by_product", q("SELECT COALESCE(SUM(value),0) FROM agent_metric_daily WHERE metric_id='sales_amount_by_product'"), q("SELECT COALESCE(SUM(total_amount),0) FROM sales_order"), 0.01)
    recon("ticket_count", q("SELECT COALESCE(SUM(value),0) FROM agent_metric_daily WHERE metric_id='ticket_count'"), q("SELECT COUNT(*) FROM service_ticket"))
    recon("ticket_sla_breach_rate", q("SELECT AVG(value) FROM agent_metric_daily WHERE metric_id='ticket_sla_breach_rate'"), breach_q / settled, 1e-4)
    recon("ticket_satisfaction_avg", q("SELECT AVG(value) FROM agent_metric_daily WHERE metric_id='ticket_satisfaction_avg'"), q("SELECT AVG(score) FROM ticket_satisfaction"), 1e-4)
    recon("lead_conversion_rate", q("SELECT AVG(value) FROM agent_metric_daily WHERE metric_id='lead_conversion_rate'"), q("SELECT COUNT(*)*1.0/ (SELECT COUNT(*) FROM sales_lead) FROM sales_lead WHERE stage='WON'"), 1e-4)
    exp_active = q("SELECT COALESCE(SUM(amount),0) FROM service_contract WHERE status<>'TERMINATED' AND start_date<='2026-09-30' AND end_date>='2026-09-30'")
    recon("active_contract_amount@2026-09-30", q("SELECT COALESCE(SUM(value),0) FROM agent_metric_daily WHERE metric_id='active_contract_amount' AND stat_date='2026-09-30'"), exp_active, 0.01)
    exp_expiring = q("SELECT COALESCE(SUM(amount),0) FROM service_contract WHERE status<>'TERMINATED' AND start_date<='2026-09-30' AND end_date>='2026-09-30' AND (julianday(end_date)-julianday('2026-09-30'))>0 AND (julianday(end_date)-julianday('2026-09-30'))<=30")
    recon("contract_expiring_amount@2026-09-30", q("SELECT COALESCE(SUM(value),0) FROM agent_metric_daily WHERE metric_id='contract_expiring_amount' AND stat_date='2026-09-30'"), exp_expiring, 0.01)
    exp_backlog = q("""SELECT COUNT(*) FROM service_ticket WHERE date(created_at)<='2026-09-30' AND (status<>'CLOSED' OR (resolved_at IS NOT NULL AND date(resolved_at)>'2026-09-30'))""")
    recon("ticket_backlog_count@2026-09-30", q("SELECT COALESCE(SUM(value),0) FROM agent_metric_daily WHERE metric_id='ticket_backlog_count' AND stat_date='2026-09-30'"), exp_backlog)
    exp_renewal = q("""SELECT COALESCE(SUM(c.amount),0) FROM service_contract c WHERE EXISTS (
        SELECT 1 FROM service_contract p WHERE p.enterprise_id=c.enterprise_id AND p.id<>c.id AND p.status<>'TERMINATED'
        AND p.end_date<c.start_date AND (julianday(c.start_date)-julianday(p.end_date))<=30 AND (julianday(c.start_date)-julianday(p.end_date))>0)""")
    recon("renewal_amount", q("SELECT COALESCE(SUM(value),0) FROM agent_metric_daily WHERE metric_id='renewal_amount'"), exp_renewal, 0.01)
    # 逐指标多维对账：按 region 分组的总和/均值 == 事实同口径
    # sales_order_count by region
    ok_slice = True
    for region, cnt in rows("SELECT region, COUNT(*) FROM sales_order o JOIN enterprise_customer e ON e.id=o.enterprise_id GROUP BY region"):
        if abs(q("SELECT COALESCE(SUM(value),0) FROM agent_metric_daily WHERE metric_id='sales_order_count' AND region=?", (region,)) - cnt) > 1e-6:
            ok_slice = False
    c.add("RECON:sales-region-slice", "sales_order_count 按 region 切片对账", ok_slice, True)
    # SLA by priority slice
    ok_rate = True
    for pr, n, b in rows("""SELECT priority, COUNT(*), SUM(CASE WHEN resolved_at>sla_deadline THEN 1 ELSE 0 END)
                             FROM service_ticket WHERE status IN ('RESOLVED','CLOSED') GROUP BY priority"""):
        actual = q("SELECT AVG(value) FROM agent_metric_daily WHERE metric_id='ticket_sla_breach_rate' AND priority=?", (pr,))
        if actual is None or abs(actual - b / n) > 1e-4:
            ok_rate = False
    c.add("RECON:sla-priority-slice", "ticket_sla_breach_rate 按 priority 切片对账", ok_rate, True)

    # ---- 合同数据 ----
    anchors = [f"CT-{i:05d}" for i in range(1, 20, 2)]
    c.eq("CONTRACT:anchor-exist", "10 个锚点合同主数据存在", q("SELECT COUNT(*) FROM service_contract WHERE contract_no IN (" + ",".join("?" * 10) + ")", tuple(anchors)), 10)
    c.eq("CONTRACT:doc-orphan", "contract_document.contract_no 均在 service_contract", q("SELECT COUNT(*) FROM contract_document d LEFT JOIN service_contract s ON s.contract_no=d.contract_no WHERE s.id IS NULL"), 0)
    c.eq("CONTRACT:doc-enterprise", "文档 enterprise_id 非空且与合同一致", q("SELECT COUNT(*) FROM contract_document d JOIN service_contract s ON s.contract_no=d.contract_no WHERE d.enterprise_id IS NULL OR d.enterprise_id<>s.enterprise_id"), 0)
    c.eq("CONTRACT:version-dates", "版本 effective_from<=effective_to 且非空", q("SELECT COUNT(*) FROM contract_version WHERE effective_from IS NULL OR effective_to IS NULL OR effective_from>effective_to"), 0)
    c.eq("CONTRACT:version-document", "contract_version.document_id/contract_no 均可追溯且一致", q("SELECT COUNT(*) FROM contract_version v LEFT JOIN contract_document d ON d.document_id=v.document_id WHERE d.document_id IS NULL OR d.contract_no<>v.contract_no"), 0)
    c.eq("CONTRACT:version-service", "contract_version.contract_no 均在 service_contract", q("SELECT COUNT(*) FROM contract_version v LEFT JOIN service_contract s ON s.contract_no=v.contract_no WHERE s.id IS NULL"), 0)
    c.eq("CONTRACT:clause-orphan", "contract_clause.version_id 均可追溯", q("SELECT COUNT(*) FROM contract_clause c LEFT JOIN contract_version v ON v.version_id=c.version_id WHERE v.version_id IS NULL"), 0)
    c.eq("CONTRACT:clause-duplicate", "同版本同 clause_no 不重复", q("SELECT COUNT(*) FROM (SELECT version_id, clause_no, COUNT(*) c FROM contract_clause GROUP BY version_id, clause_no HAVING c>1)"), 0)
    c.eq("CONTRACT:sla-orphan", "contract_sla_term 的 version/contract 可追溯", q("SELECT COUNT(*) FROM contract_sla_term t LEFT JOIN contract_version v ON v.version_id=t.version_id LEFT JOIN service_contract s ON s.contract_no=t.contract_no WHERE v.version_id IS NULL OR s.id IS NULL OR v.contract_no<>t.contract_no"), 0)
    c.eq("CONTRACT:tier-orphan", "contract_penalty_tier 的 version/contract 可追溯", q("SELECT COUNT(*) FROM contract_penalty_tier t LEFT JOIN contract_version v ON v.version_id=t.version_id LEFT JOIN service_contract s ON s.contract_no=t.contract_no WHERE v.version_id IS NULL OR s.id IS NULL OR v.contract_no<>t.contract_no"), 0)
    c.eq("CONTRACT:term-dup", "同版本同 term_code 不重复", q("SELECT COUNT(*) FROM (SELECT version_id, term_code, COUNT(*) c FROM contract_sla_term GROUP BY version_id, term_code HAVING c>1)"), 0)
    c.eq("CONTRACT:term-per-version", "每个版本恰 7 个 term_code", rows("SELECT version_id, COUNT(*) FROM contract_sla_term GROUP BY version_id HAVING COUNT(*)<>7"), [])
    c.eq("CONTRACT:tier-per-version", "每个版本恰 4 档赔付阶梯", rows("SELECT version_id, COUNT(*) FROM contract_penalty_tier GROUP BY version_id HAVING COUNT(*)<>4"), [])
    c.eq("CONTRACT:term-source-clause", "term 的 source_clause 在 source_version 中可追溯", q("""SELECT COUNT(*) FROM contract_sla_term t WHERE NOT EXISTS (SELECT 1 FROM contract_clause c WHERE c.version_id=t.source_version_id AND c.clause_no=t.source_clause_no)"""), 0)
    c.eq("CONTRACT:term-source-version", "term 的 source_version_id 存在", q("SELECT COUNT(*) FROM contract_sla_term t LEFT JOIN contract_version v ON v.version_id=t.source_version_id WHERE v.version_id IS NULL"), 0)
    c.eq("CONTRACT:doc-coverage-main", "文档覆盖主合同数=24", q("SELECT COUNT(DISTINCT contract_no) FROM contract_version WHERE doc_type='MAIN'"), 24)
    c.eq("CONTRACT:supplement-count", "补充协议版本=13", q("SELECT COUNT(*) FROM contract_version WHERE doc_type='SUPPLEMENT'"), 13)
    c.eq("CONTRACT:doc-industry-region", "24 份文档覆盖 6 行业、6 区域且各≥4 家",
         q("SELECT COUNT(DISTINCT e.industry) FROM contract_version v JOIN service_contract s ON s.contract_no=v.contract_no JOIN enterprise_customer e ON e.id=s.enterprise_id WHERE v.doc_type='MAIN'") == 6
         and q("SELECT COUNT(DISTINCT e.region) FROM contract_version v JOIN service_contract s ON s.contract_no=v.contract_no JOIN enterprise_customer e ON e.id=s.enterprise_id WHERE v.doc_type='MAIN'") == 6, True)
    c.eq("CONTRACT:doc-coverage-counts", "每个行业/区域文档数≥4", rows("""SELECT e.industry, COUNT(DISTINCT v.contract_no) n FROM contract_version v JOIN service_contract s ON s.contract_no=v.contract_no JOIN enterprise_customer e ON e.id=s.enterprise_id WHERE v.doc_type='MAIN' GROUP BY e.industry HAVING n<4""")
           + rows("""SELECT e.region, COUNT(DISTINCT v.contract_no) n FROM contract_version v JOIN service_contract s ON s.contract_no=v.contract_no JOIN enterprise_customer e ON e.id=s.enterprise_id WHERE v.doc_type='MAIN' GROUP BY e.region HAVING n<4"""), [])
    # 新文本合同层：37 份原文 sha256 与文件一致、主合同 200 款/8 表、补充协议 27 款
    import hashlib

    file_dir = out / "contract_files"
    clauses_per_version = {
        r["version_id"]: r["n"]
        for r in con.execute("SELECT version_id, COUNT(*) AS n FROM contract_clause GROUP BY version_id")
    }
    newtext_bad = []
    tables_ok = 0
    for r in con.execute("SELECT version_id, source_name, sha256, doc_type, tables_json FROM contract_version"):
        f = file_dir / r["source_name"]
        want_clauses = 200 if r["doc_type"] == "MAIN" else 27
        if not f.is_file() or hashlib.sha256(f.read_bytes()).hexdigest() != r["sha256"]:
            newtext_bad.append(r["version_id"] + ":sha")
        elif clauses_per_version.get(r["version_id"]) != want_clauses:
            newtext_bad.append(r["version_id"] + ":clauses")
        if r["doc_type"] == "MAIN":
            if len(json.loads(r["tables_json"] or "[]")) == 8:
                tables_ok += 1
    c.eq("CONTRACT:newtext", "37 份原文 sha256/条款数（24 主×200 + 13 补×27）与新文本规格一致", newtext_bad, [])
    c.eq("CONTRACT:tables-newtext", "24 份主合同各 8 张表（tables_json）", tables_ok, 24)
    # 赔付阶梯连续、无重叠、无空档
    tier_bad = []
    terms_by_version = {(r["version_id"], r["term_code"]): r["value_num"] for r in con.execute("SELECT version_id, term_code, value_num FROM contract_sla_term")}
    tiers_by_version: dict[str, list[dict]] = defaultdict(list)
    for r in con.execute("SELECT * FROM contract_penalty_tier ORDER BY version_id, tier_order"):
        tiers_by_version[r["version_id"]].append(dict(r))
    for vid, tiers in tiers_by_version.items():
        ts = sorted(tiers, key=lambda x: x["availability_min"])
        # 连续起点 0 闭、终点 100 闭；相邻上/下界必须相等且开闭互补
        ok = ts[0]["availability_min"] == 0 and ts[0]["lower_inclusive"] == 1 and ts[-1]["availability_max"] == 100 and ts[-1]["upper_inclusive"] == 1
        for a, b in zip(ts, ts[1:]):
            if abs(a["availability_max"] - b["availability_min"]) > 1e-6 or a["upper_inclusive"] + b["lower_inclusive"] != 1:
                ok = False
        # 档位减比：0 档=0，其余>0；top tier min 等于该版本可用性目标
        red = {t["tier_order"]: t["reduction_pct"] for t in tiers}
        if red.get(1) != 0 or any(red.get(k, 0) <= 0 for k in (2, 3, 4)):
            ok = False
        top = next(t for t in tiers if t["tier_order"] == 1)
        target = terms_by_version.get((vid, "monthly_availability"))
        if target is None or abs(top["availability_min"] - target) > 1e-6:
            ok = False
        if not ok:
            tier_bad.append(vid)
    c.eq("CONTRACT:tier-partition", "每版 4 档赔付阶梯连续覆盖 0–100、无重叠无空档，顶档下界=可用性目标", tier_bad, [])
    # 补充协议覆盖示例：CT-00001 V2 可用性 99.90，V1 99.50；CT-00001 V3 赔付上限 25/40
    v2 = q("SELECT s.value_num FROM contract_sla_term s JOIN contract_version v ON v.version_id=s.version_id WHERE s.contract_no='CT-00001' AND v.version='V2.0' AND s.term_code='monthly_availability'")
    v3cap = q("SELECT s.value_num FROM contract_sla_term s JOIN contract_version v ON v.version_id=s.version_id WHERE s.contract_no='CT-00001' AND v.version='V3.0' AND s.term_code='penalty_single_incident_cap'")
    c.add("CONTRACT:snapshot-override", "补充协议覆盖生效：CT-00001 V2 可用性 99.90、V3 单次减免上限 25", abs(v2 - 99.9) < 1e-6 and abs(v3cap - 25) < 1e-6, {"v2": v2, "v3cap": v3cap})

    # ---- 其他不变量 ----
    c.eq("INV:no-fk-orphan", "关键外键无孤儿（用户/分配/线索/订单/合同/工单/满意度/合同表）",
         sum(q(sql) for sql in [
             "SELECT COUNT(*) FROM user_account u LEFT JOIN enterprise_customer e ON e.id=u.enterprise_id WHERE u.enterprise_id IS NOT NULL AND e.id IS NULL",
             "SELECT COUNT(*) FROM user_role r LEFT JOIN user_account u ON u.id=r.user_id WHERE u.id IS NULL",
             "SELECT COUNT(*) FROM customer_manager_assignment a LEFT JOIN user_account u ON u.id=a.manager_id WHERE u.id IS NULL",
             "SELECT COUNT(*) FROM sales_lead l LEFT JOIN enterprise_customer e ON e.id=l.enterprise_id LEFT JOIN user_account u ON u.id=l.manager_id WHERE e.id IS NULL OR u.id IS NULL",
             "SELECT COUNT(*) FROM sales_order o LEFT JOIN enterprise_customer e ON e.id=o.enterprise_id LEFT JOIN product_package p ON p.id=o.product_id LEFT JOIN user_account u ON u.id=o.manager_id LEFT JOIN marketing_campaign c ON c.id=o.campaign_id WHERE e.id IS NULL OR p.id IS NULL OR u.id IS NULL OR (o.campaign_id IS NOT NULL AND c.id IS NULL)",
             "SELECT COUNT(*) FROM contract_document d LEFT JOIN enterprise_customer e ON e.id=d.enterprise_id LEFT JOIN service_contract s ON s.contract_no=d.contract_no WHERE e.id IS NULL OR s.id IS NULL",
             "SELECT COUNT(*) FROM contract_clause c LEFT JOIN contract_version v ON v.version_id=c.version_id WHERE v.version_id IS NULL",
             "SELECT COUNT(*) FROM ticket_satisfaction s LEFT JOIN service_ticket t ON t.id=s.ticket_id WHERE t.id IS NULL",
         ]), 0)
    c.eq("INV:unique-keys", "订单号/合同号/工单号/用户名/产品码/信用代码唯一",
         sum(q(f"SELECT COUNT(*) FROM (SELECT {col} FROM {t} GROUP BY {col} HAVING COUNT(*)>1)") for t, col in [
             ("sales_order", "order_no"), ("service_contract", "contract_no"), ("service_ticket", "ticket_no"),
             ("user_account", "username"), ("product_package", "product_code"), ("enterprise_customer", "credit_code"),
         ]), 0)
    c.eq("INV:manager-role", "只有 2 个 OPS_ADMIN 角色账号（user_role 2 行，均为 OPS_ADMIN）",
         rows("SELECT user_id, role_code FROM user_role ORDER BY user_id"), [(1, "OPS_ADMIN"), (2, "OPS_ADMIN")])
    c.eq("INV:reference-users-no-role", "业务参照用户（经理/客服/企业管理员）不授予登录角色",
         q("SELECT COUNT(*) FROM user_account u JOIN user_role r ON r.user_id=u.id WHERE u.id>2"), 0)
    c.eq("INV:ref-user-counts", "6 经理 + 6 客服 + 2 企业管理员参照用户",
         [q("SELECT COUNT(*) FROM user_account WHERE username LIKE 'manager_%'"),
          q("SELECT COUNT(*) FROM user_account WHERE username LIKE 'service_%'"),
          q("SELECT COUNT(*) FROM user_account WHERE username LIKE 'enterprise_admin_%'")], [6, 6, 2])
    c.eq("INV:no-service-account", "无独立 Agent 服务账号（svc_/agent reader/writer）", q("SELECT COUNT(*) FROM user_account WHERE lower(username) LIKE 'svc%' OR role_code LIKE 'SERVICE_ACCOUNT%'" ) if False else q("SELECT COUNT(*) FROM user_account WHERE lower(username) LIKE 'svc%' OR lower(username) LIKE '%agent%'"), 0)
    c.eq("INV:order-status-version", "订单版本号与状态基本一致（非负）", q("SELECT COUNT(*) FROM sales_order WHERE version<0"), 0)
    c.eq("INV:lead-follow", "线索跟进时间有效（开放线索有下次跟进；WON/LOST 为空；下一跟进≥创建）",
         q("SELECT COUNT(*) FROM sales_lead WHERE stage IN ('WON','LOST') AND next_follow_up_at IS NOT NULL") + q("SELECT COUNT(*) FROM sales_lead WHERE stage NOT IN ('WON','LOST') AND (next_follow_up_at IS NULL OR next_follow_up_at<created_at)"), 0)
    c.eq("INV:lead-phone", "线索联系人手机号为 11 位手机格式", q("SELECT COUNT(*) FROM sales_lead WHERE NOT (length(contact_phone)=11 AND contact_phone GLOB '1[3-9]*')"), 0)
    c.eq("INV:lead-source", "线索来源均为定义内的来源", q("SELECT COUNT(*) FROM sales_lead WHERE source NOT IN ('WEB_CAMPAIGN','PARTNER','EXHIBITION','REFERRAL','OUTBOUND')"), 0)

    # ---- 异常 ----
    anom_rows = [dict(r) for r in con.execute("SELECT * FROM agent_runtime_anomaly ORDER BY case_id")]
    c.eq("ANOM:count", "agent_runtime_anomaly ≥45 且 case_id 唯一", (len(anom_rows), len({r["case_id"] for r in anom_rows})), (50, 50))
    c.eq("ANOM:date-window", "异常 detected/window 日期在基线窗口内", q("SELECT COUNT(*) FROM agent_runtime_anomaly WHERE detected_at<'2025-07-01' OR detected_at>'2026-09-30 23:59:59' OR window_start<'2025-07-01' OR window_end>'2026-09-30 23:59:59'"), 0)
    valid_region = {r[0] for r in rows("SELECT DISTINCT region FROM enterprise_customer")}
    valid_industry = {r[0] for r in rows("SELECT DISTINCT industry FROM enterprise_customer")}
    valid_category = {r[0] for r in rows("SELECT DISTINCT category FROM service_ticket")}
    valid_priority = {r[0] for r in rows("SELECT DISTINCT priority FROM service_ticket")}
    valid_product = {r[0] for r in rows("SELECT DISTINCT product_code FROM product_package")}
    bad_scope = []
    for r in anom_rows:
        sc = json.loads(r["scope_json"])
        if "region" in sc and sc["region"] not in valid_region: bad_scope.append(r["case_id"])
        if "industry" in sc and sc["industry"] not in valid_industry: bad_scope.append(r["case_id"])
        if "category" in sc and sc["category"] not in valid_category: bad_scope.append(r["case_id"])
        if "priority" in sc and sc["priority"] not in valid_priority: bad_scope.append(r["case_id"])
        if "product" in sc and sc["product"] not in valid_product: bad_scope.append(r["case_id"])
    c.eq("ANOM:scope-values", "异常 scope 取值均存在于基线", bad_scope, [])
    # ground truth 文件一一对应
    gt_events = [json.loads(line) for line in (out / "anomaly_events.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    c.eq("ANOM:gt-count", "anomaly_events.jsonl 与运行态 50 条一一对应", (len(gt_events), sorted(e["case_id"] for e in gt_events) == sorted(r["case_id"] for r in anom_rows)), (50, True))
    required_gt = {"case_id", "root_cause_family", "root_cause_label", "root_cause_text", "expected_drill_path",
                   "expected_owner", "expected_sop", "expected_evidence_refs", "cross_subtree_jump", "variant_axis",
                   "variant_value", "difficulty_tier"}
    gt_bad = [e["case_id"] for e in gt_events if not required_gt <= set(e.get("ground_truth", {})) or not e["ground_truth"].get("expected_evidence_refs")]
    c.eq("ANOM:gt-fields", "每个异常 ground truth 字段完整且证据引用非空", gt_bad, [])
    fam_counts = Counter(e["ground_truth"]["root_cause_family"] for e in gt_events)
    c.eq("ANOM:families", "异常覆盖 5 个根因族各 10 条", dict(fam_counts), {"FIRMWARE_ONBOARDING": 10, "SLA_BREACH": 10, "SATISFACTION_DROP": 10, "CAMPAIGN_EXPIRY": 10, "CONTRACT_RISK": 10})
    c.eq("ANOM:new-ids", "case_id 不复用 pre_v1 的 CASE-001..045", [e["case_id"] for e in gt_events if e["case_id"] in {f"CASE-{i:03d}" for i in range(1, 46)}], [])
    # evidence refs 存在性
    ref_bad = []
    for e in gt_events:
        for ref in e["ground_truth"]["expected_evidence_refs"]:
            kind, _, ident = ref.partition("#")
            if kind == "service_ticket":
                if q("SELECT COUNT(*) FROM service_ticket WHERE ticket_no=?", (ident,)) != 1: ref_bad.append(ref)
            elif kind == "ticket_satisfaction":
                if q("SELECT COUNT(*) FROM ticket_satisfaction s JOIN service_ticket t ON t.id=s.ticket_id WHERE t.ticket_no=?", (ident,)) != 1: ref_bad.append(ref)
            elif kind == "sales_order":
                if q("SELECT COUNT(*) FROM sales_order WHERE order_no=?", (ident,)) != 1: ref_bad.append(ref)
            elif kind == "service_contract":
                if q("SELECT COUNT(*) FROM service_contract WHERE contract_no=?", (ident,)) != 1: ref_bad.append(ref)
            else:
                ref_bad.append(ref)
    c.eq("ANOM:evidence-refs", "ground truth 的 expected_evidence_refs 均指向真实业务记录", ref_bad, [])
    # observed/baseline 可由 agent_metric_daily 复算
    recalc_bad = []
    col_alias = {"region": "region", "industry": "industry", "category": "category", "product": "product_code",
                 "campaign": "campaign_id", "priority": "priority", "assignee_id": "assignee_id"}
    from datetime import datetime
    for e in gt_events:
        sc = e["scope"]; metric = e["metric_id"]
        ws = datetime.strptime(e["window_start"], "%Y-%m-%d %H:%M:%S").date()
        we = datetime.strptime(e["window_end"], "%Y-%m-%d %H:%M:%S").date()
        L = (we - ws).days + 1
        bs = ws - timedelta(days=L); be = ws - timedelta(days=1)
        where = " AND ".join(f'"{col_alias[k]}"=?' for k in sc)
        params = tuple(sc[k] for k in sc)
        sql = f"SELECT {'AVG' if metric in AVG_METRICS else 'SUM'}(value), COUNT(*) FROM agent_metric_daily WHERE metric_id=? AND stat_date BETWEEN ? AND ?" + (" AND " + where if where else "")
        ow, on = rows(sql, (metric, ws.isoformat(), we.isoformat(), *params))[0]
        ob, bn = rows(sql, (metric, bs.isoformat(), be.isoformat(), *params))[0]
        if ow is None or ob is None or on == 0 or bn == 0 or abs(ow - e["observed_value"]) > 0.0002 or abs(ob - e["baseline_value"]) > 0.0002:
            recalc_bad.append(e["case_id"])
    c.eq("ANOM:recalc", "每个异常的 observed_value/baseline_value 可由 agent_metric_daily 同 scope 同聚合复算", recalc_bad, [])

    # ---- D3 数据字典一致性 ----
    dict_path = out / "catalog" / "data_dictionary.json"
    dd = json.loads(dict_path.read_text(encoding="utf-8"))
    c.eq("D3:tables", "数据字典覆盖 18 张表", len(dd["tables"]), 18)
    allowed = [t["name"] for t in dd["tables"] if t["text2sqlAllowed"]]
    c.eq("D3:allowed-tables", "text2sql 白名单 16 张（业务 11 + 合同 5）", len(allowed), 16)
    c.eq("D3:excluded-tables", "agent_metric_daily/agent_runtime_anomaly 不在 sql-query 白名单", [t["name"] for t in dd["tables"] if not t["text2sqlAllowed"]], ["agent_metric_daily", "agent_runtime_anomaly"])
    # 表列与 sqlite 实际列一致
    mismatch = []
    for t in dd["tables"]:
        actual_cols = [r[1] for r in rows(f'PRAGMA table_info("{t["name"]}")')]
        dict_cols = [col["name"] for col in t["columns"]]
        if actual_cols != dict_cols: mismatch.append(t["name"])
    c.eq("D3:columns-match", "字典的表/列与 SQLite 实际 schema 完全一致", mismatch, [])
    excluded_cols = {(x["table"], x["column"]) for x in dd["text2sqlWhitelist"]["excludedColumns"]}
    c.eq("D3:sensitive-excluded", "敏感列已排除：password_hash/contact_phone/source_path",
         {("user_account", "password_hash"), ("sales_lead", "contact_phone"), ("contract_version", "source_path")} <= excluded_cols, True)
    # 白名单表的所有列都标了 allow；敏感列 false
    flag_bad = []
    for t in dd["tables"]:
        for col in t["columns"]:
            if col["name"] in ("password_hash", "contact_phone", "source_path") and col["text2sqlAllowed"]: flag_bad.append((t["name"], col["name"]))
            if not t["text2sqlAllowed"] and col["text2sqlAllowed"]: flag_bad.append((t["name"], col["name"]))
            if col.get("text2sql_allowed") != col["text2sqlAllowed"]:
                flag_bad.append((t["name"], col["name"], "alias-mismatch"))
        if t.get("text2sql_allowed") != t["text2sqlAllowed"]:
            flag_bad.append((t["name"], "table-alias-mismatch"))
    c.eq("D3:column-flags", "敏感列 text2sql_allowed=false；非白名单表所有列 false；snake/camel 别名一致", flag_bad, [])
    c.add("D3:allowed-functions-alias", "text2sql_allowed_functions 别名与白名单函数同源",
          dd.get("text2sql_allowed_functions") == dd["text2sqlWhitelist"]["functions"], True)
    c.eq("D3:metric-catalog", "数据字典含 10 个指标目录与函数白名单", (len(dd["metricCatalog"]), set(dd["text2sqlWhitelist"]["functions"]["aggregates"]), len(dd["text2sqlWhitelist"]["functions"]["scalar"])), (10, {"COUNT", "SUM", "AVG", "MIN", "MAX"}, 10))
    c.eq("D3:relationships", "关系数组非空并包含主外键 join", len(dd["relationships"]) > 20, True)

    # ---- 汇总 ----
    failed = [x for x in c.items if not x["passed"]]
    report = {
        "allPassed": c.all_passed,
        "datasetVersion": "sentinelops_data_v1",
        "checksTotal": len(c.items),
        "checksPassed": len(c.items) - len(failed),
        "checksFailed": len(failed),
        "counts": counts,
        "metricRowCounts": metric_rows,
        "reconciliation": checks_recon,
        "families": dict(fam_counts),
        "failed": failed,
        "checks": c.items,
    }
    con.close()
    return report


if __name__ == "__main__":
    import sys
    pack = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parents[2] / "data" / "baseline_v1"
    rep = verify_pack(pack)
    print(json.dumps({k: rep[k] for k in ("allPassed", "checksTotal", "checksPassed", "checksFailed")}, ensure_ascii=False))
    if rep["failed"]:
        for f in rep["failed"]:
            print("FAIL", f["id"], "-", f["title"], "| actual:", f.get("actual"), "| expected:", f.get("expected"))
    raise SystemExit(0 if rep["allPassed"] else 1)
