"""运行态 query → 业务检索先验（metric_id / 证据实体类型）。

只从 query 文本与运行的指标口径推导，不读取 ground_truth / eval_guard：
- 机制先例检索（anomaly_case）：同一机制的历史案例通常共享同一指标（v2 实测约 88%），
  软提升同 ``metric_id`` 的案例卡，帮助先例排序；不硬过滤，保留跨指标同机制案例。
- 证据检索（evidence_doc）：不同指标对应不同业务实体记录（工单数→service_ticket，
  满意度→ticket_satisfaction，合同金额→service_contract，销售订单数→sales_order
  + 来源活动/线索）。类型先验只调整融合分的软权重，不替代精确记录回查。

这些先验是领域映射/实验后配置，不改变事实数据，也不把类型线索当证据结论。
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class RetrievalPrior:
    metric_id: str | None = None
    primary_types: tuple[str, ...] = ()
    secondary_types: tuple[str, ...] = ()
    source: str = "none"

    @property
    def is_empty(self) -> bool:
        return not self.metric_id and not self.primary_types and not self.secondary_types


# 每个指标的中文名/异常摘要常见写法；同时接受英文 metric_id。
METRIC_ALIASES: dict[str, tuple[str, ...]] = {
    "active_contract_amount": ("有效合同金额", "active_contract_amount"),
    "contract_expiring_amount": ("到期合同金额", "contract_expiring_amount"),
    "renewal_amount": ("续约金额", "renewal_amount"),
    "lead_conversion_rate": ("线索转化率", "lead_conversion_rate"),
    "sales_order_count": ("销售订单数", "sales_order_count"),
    "ticket_count": ("服务工单数", "ticket_count"),
    "ticket_satisfaction_avg": ("工单满意度均分", "工单满意度", "ticket_satisfaction_avg"),
    "ticket_sla_breach_rate": ("SLA超期率", "SLA 超期率", "ticket_sla_breach_rate"),
}

# metric_id -> (primary entity types, secondary entity types)
METRIC_EVIDENCE_TYPES: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "active_contract_amount": (("service_contract",), ()),
    "contract_expiring_amount": (("service_contract",), ()),
    "renewal_amount": (("service_contract",), ()),
    "lead_conversion_rate": (("sales_lead",), ("sales_order",)),
    "sales_order_count": (("sales_order",), ("marketing_campaign", "sales_lead")),
    "ticket_count": (("service_ticket",), ("service_contract", "sales_order")),
    "ticket_satisfaction_avg": (("ticket_satisfaction",), ("service_ticket",)),
    "ticket_sla_breach_rate": (("service_ticket",), ()),
}

# 没识别到具体指标时的实体关键词回退（仍只来自 query 文本）。
_KEYWORD_FALLBACK: tuple[tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]], ...] = (
    (("满意度", "评价"), ("ticket_satisfaction",), ("service_ticket",)),
    (("sla", "超期"), ("service_ticket",), ()),
    (("工单",), ("service_ticket",), ()),
    (("合同", "续约", "到期"), ("service_contract",), ()),
    (("订单",), ("sales_order",), ("marketing_campaign", "sales_lead")),
    (("线索", "转化"), ("sales_lead",), ("sales_order",)),
    (("活动", "营销"), ("marketing_campaign",), ("sales_order",)),
)


def infer_metric_id(query: str) -> str | None:
    """从 query（运行态 symptom/工具入参）识别 metric_id；识别不到返回 None。"""
    raw = (query or "").strip()
    if not raw:
        return None
    compact = re.sub(r"\s+", "", raw).lower()
    # 先匹配具体指标名/ID；顺序按先验表，避免“工单满意度”先被泛词“工单”截走。
    for metric_id, aliases in METRIC_ALIASES.items():
        for alias in aliases:
            needle = re.sub(r"\s+", "", alias).lower()
            if needle and needle in compact:
                return metric_id
    return None


def infer_retrieval_prior(query: str) -> RetrievalPrior:
    """返回 query 对应的 metric_id 与证据实体类型先验（不读 GT/eval_guard）。"""
    metric_id = infer_metric_id(query)
    if metric_id and metric_id in METRIC_EVIDENCE_TYPES:
        primary, secondary = METRIC_EVIDENCE_TYPES[metric_id]
        return RetrievalPrior(metric_id, primary, secondary, "metric_catalog")
    compact = (query or "").lower()
    for keywords, primary, secondary in _KEYWORD_FALLBACK:
        if any(keyword in compact for keyword in keywords):
            return RetrievalPrior(metric_id, primary, secondary, "entity_keyword")
    return RetrievalPrior(metric_id=metric_id)


def evidence_entity_type(doc: dict) -> str:
    """证据文档来源实体类型（service_ticket/service_contract/...）；未知返回空串。"""
    if doc.get("kind") != "evidence_doc":
        return ""
    provenance = doc.get("provenance") or {}
    ref = str(provenance.get("ref") or "")
    if "#" in ref:
        return ref.split("#", 1)[0]
    source = str(provenance.get("source") or "")
    return source.rsplit("_", 1)[0] if "_" in source else source
