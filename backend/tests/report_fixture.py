"""报告测试用的合成快照（批次三 T020）。

golden-file 要逐字节稳定，所以不拿 ``data/`` 下的运行数据做基线：
用一份手写的最小快照，字段覆盖月度与归因两个装配器会读到的全部键。
真实数据的一致性由 ``test_report_snapshot.py`` 单独验证。
"""

from __future__ import annotations

from typing import Any

PERIOD_START = "2026-11-01"
PERIOD_END = "2026-11-30"
SNAPSHOT_DIGEST = "0123456789abcdef"
GENERATED_AT = "2026-12-01T09:30:00"


class FakeContractStore:
    """只实现附录解析会用到的 ``get_clause``，不碰真实合同库。"""

    def get_clause(self, contract_no: str, version: str, clause_no: str) -> dict[str, Any] | None:
        if (contract_no, version, clause_no) != ("HT-2026-001", "v1", "8.2"):
            return None
        return {
            "contract_no": contract_no,
            "version": version,
            "clause_no": clause_no,
            "text": "服务方因自身原因导致系统不可用的，按每 30 分钟 1% 计算服务费扣减。",
            "page": 7,
            "article_title": "服务级别与赔付",
            "confidentiality": "internal",
        }


def build_snapshot() -> dict[str, Any]:
    return {
        "period": {"start": PERIOD_START, "end": PERIOD_END},
        "collected_at": "2026-12-01T09:00:00",
        "snapshot_digest": SNAPSHOT_DIGEST,
        "contract_principal_configured": True,
        "metric_catalog": {
            "sales_order_count": {
                "name": "销售订单数",
                "version": "3",
                "aggregation": "SUM",
                "definition": "统计期内生效的销售订单笔数",
                "owner": "sales-ops",
            },
            "ticket_sla_breach_rate": {
                "name": "SLA 超期率",
                "version": "2",
                "aggregation": "AVG",
                "definition": "超期工单数 / 工单总数",
                "owner": "service-ops",
            },
        },
        "kpis": [
            {
                "metric_id": "sales_order_count",
                "label": "销售订单数",
                "value": 3316.0,
                "previous_value": 3229.7,
                "unit": "笔",
                "delta_ratio": 0.0267,
                "agg": "SUM",
                "metric_version": "3",
                "ref": "metric#sales_order_count@v3",
            },
            {
                "metric_id": "ticket_sla_breach_rate",
                "label": "SLA 超期率",
                "value": 8.87,
                "previous_value": 9.07,
                "unit": "%",
                "delta_ratio": -0.0218,
                "agg": "AVG",
                "metric_version": "2",
                "ref": "metric#ticket_sla_breach_rate@v2",
            },
        ],
        "trends": {
            "ticket_sla_breach_rate": [
                {"date": "2026-11-10", "value": 11.2},
                {"date": "2026-11-11", "value": 12.9},
                {"date": "2026-11-12", "value": 12.4},
            ],
        },
        "anomalies": [
            {
                "case_id": "CASE-004",
                "detected_at": "2026-11-12T09:00:00",
                "metric_id": "ticket_sla_breach_rate",
                "metric_name": "SLA 超期率",
                "scope": {"region": "华东", "industry": "制造"},
                "symptom_text": "SLA 超期率连续三天高于基线",
                "deviation_ratio": 2.35,
                "zscore": 3.1,
                "root_cause_family": "固件版本缺陷",
                "expected_owner": "service-ops",
                "expected_sop": "SOP-IOT-02",
                "observed_value": 12.4,
                "baseline_value": 5.3,
                "window_start": "2026-11-10",
                "window_end": "2026-11-12",
                "ref": "anomaly#CASE-004",
            },
        ],
        "contracts": [
            {
                "contract_no": "HT-2026-001",
                "customer_name": "华东智造",
                "linked": True,
                "link_note": None,
                "ticket_summary": {
                    "ticket_count": 2,
                    "resolved_count": 1,
                    "sla_breach_count": 1,
                    "unresolved_count": 1,
                },
                "tickets": [
                    {
                        "ticket_no": "TK-1001",
                        "created_at": "2026-11-11T10:00:00",
                        "status": "open",
                        "priority": "P2",
                        "category": "fault",
                        "sla_state": "breached",
                        "sla_breached": True,
                    },
                    {
                        "ticket_no": "TK-1002",
                        "created_at": "2026-11-13T14:00:00",
                        "status": "resolved",
                        "priority": "P3",
                        "category": "consult",
                        "sla_state": "on_track",
                        "sla_breached": False,
                    },
                ],
                "ticket_refs": ["service_ticket#TK-1001", "service_ticket#TK-1002"],
                "clause_refs": ["contract_clause#HT-2026-001/v1/8.2"],
                "penalty": {
                    "status": "NOT_CALCULATED",
                    "reason": "未提供经确认的系统不可用分钟数",
                },
            },
        ],
        "rectification": [
            {
                "ticket_id": "ACT-2026-0001",
                "case_id": "CASE-004",
                "status": "open",
                "root_cause_label": "固件版本缺陷",
                "owner_role": "service-ops",
                "sla": {"due_at": "2026-11-20T09:00:00", "sla_hours": 48, "priority": "P2"},
                "verdict": "ineffective",
                "failure_categories": ["结果验证"],
                "created_at": "2026-11-12T12:00:00",
                "ref": "rectification#ACT-2026-0001",
            },
        ],
        "versions": {
            "corpus": "v1",
            "metric_catalog": "cat-0123abcd",
            "contract_store": "store-4567ef89",
            "snapshot_latest_date": PERIOD_END,
        },
    }
