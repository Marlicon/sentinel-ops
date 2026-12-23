"""卡片池检索优化单测：向量单次 kNN 的既有语义、卡片池融合权重与业务先验。

2026-12-22：验证 query 指标/实体类型先验只作用于显式卡片池，不改变通用/SOP 查询的保守融合。
"""

from __future__ import annotations

import pytest

from app.config import settings
from app.rag import retriever
from app.rag.priors import evidence_entity_type, infer_metric_id, infer_retrieval_prior


def _card(doc_id: str, kind: str, title: str, body: str, *, metric_id: str | None = None,
          ref: str | None = None) -> dict:
    payload = {"metric_id": metric_id} if metric_id else {}
    provenance = {"ref": ref} if ref else {}
    return {
        "id": doc_id, "kind": kind, "title": title, "body": body, "keywords": [],
        "eval_guard": {"root_cause_family": "*"}, "payload": payload, "provenance": provenance,
    }


def test_metric_inference_and_entity_type_prior() -> None:
    assert infer_metric_id("region=华东 的 服务工单数 在 2026-08 异常") == "ticket_count"
    assert infer_metric_id("工单满意度均分 下降") == "ticket_satisfaction_avg"
    assert infer_metric_id("有效合同金额 下降") == "active_contract_amount"
    assert infer_metric_id("销售订单数 下降") == "sales_order_count"
    assert infer_metric_id("SLA 超期率 上升") == "ticket_sla_breach_rate"
    assert infer_metric_id("完全无关的问题") is None

    ticket = infer_retrieval_prior("region=华东 的 服务工单数 上升")
    assert ticket.metric_id == "ticket_count"
    assert ticket.primary_types == ("service_ticket",)
    assert ticket.secondary_types == ("service_contract", "sales_order")
    assert ticket.source == "metric_catalog"

    sat = infer_retrieval_prior("工单满意度均分 下降")
    assert sat.primary_types == ("ticket_satisfaction",)
    assert "service_ticket" in sat.secondary_types

    order = infer_retrieval_prior("销售订单数 下降")
    assert order.primary_types == ("sales_order",)
    assert set(order.secondary_types) == {"marketing_campaign", "sales_lead"}

    # 没有指标名时回退到实体关键词，不读 GT
    fallback = infer_retrieval_prior("客户满意度评价很差")
    assert fallback.primary_types == ("ticket_satisfaction",)
    assert evidence_entity_type(_card("e", "evidence_doc", "t", "b", ref="service_ticket#1")) == "service_ticket"
    assert evidence_entity_type(_card("s", "sop", "t", "b")) == ""


def test_card_pool_uses_card_weight_and_metric_prior(monkeypatch) -> None:
    docs = [
        _card("case-other", "anomaly_case", "其他案例", "SLA超期率 工单 激增 华南", metric_id="ticket_count"),
        _card("case-same", "anomaly_case", "同指标案例", "完全不同的现象描述", metric_id="ticket_sla_breach_rate"),
    ]
    monkeypatch.setattr(retriever, "docs_for_task", lambda **kwargs: docs)
    monkeypatch.setattr(settings, "vector_rrf_weight", 0.0)
    monkeypatch.setattr(settings, "vector_rrf_weight_cards", 0.9)
    monkeypatch.setattr(settings, "anomaly_metric_boost", 8.0)

    hits, metadata = retriever.retrieve_with_metadata(
        "SLA超期率 工单 激增 华南", allowed_kinds={"anomaly_case"}, top_n=2, use_vector=False)

    assert metadata["pool_policy"] == "cards"
    assert metadata["prior"]["metric_id"] == "ticket_sla_breach_rate"
    assert hits[0].doc_id == "case-same"
    assert hits[0].payload["metric_id"] == "ticket_sla_breach_rate"


def test_evidence_pool_boosts_target_entity_types(monkeypatch) -> None:
    docs = [
        _card("ev-contract", "evidence_doc", "服务合同 CT-1", "服务工单数 激增 合同异常",
              ref="service_contract#CT-1"),
        _card("ev-ticket", "evidence_doc", "服务工单 TK-1", "服务工单数 激增 工单异常",
              ref="service_ticket#TK-1"),
    ]
    monkeypatch.setattr(retriever, "docs_for_task", lambda **kwargs: docs)
    monkeypatch.setattr(settings, "evidence_type_boost_primary", 3.0)
    monkeypatch.setattr(settings, "evidence_type_boost_secondary", 1.5)

    hits, metadata = retriever.retrieve_with_metadata(
        "服务工单数 激增", allowed_kinds={"evidence_doc"}, top_n=2, use_vector=False)

    assert metadata["pool_policy"] == "cards"
    assert metadata["prior"]["primary_types"] == ["service_ticket"]
    assert hits[0].doc_id == "ev-ticket"
    assert "service_ticket" in metadata["prior"]["primary_types"]


def test_general_pool_keeps_conservative_weight_and_no_prior(monkeypatch) -> None:
    docs = [
        _card("d1", "metric_def", "指标口径", "服务工单数 口径"),
        _card("d2", "sop", "SOP", "工单处置流程"),
    ]
    monkeypatch.setattr(retriever, "docs_for_task", lambda **kwargs: docs)
    monkeypatch.setattr(retriever, "vector_scores", lambda query, docs_: [0.9, 0.1])
    monkeypatch.setattr(settings, "vector_rrf_weight", 0.2)
    monkeypatch.setattr(settings, "vector_rrf_weight_cards", 0.9)

    hits, metadata = retriever.retrieve_with_metadata("服务工单数", top_n=2, use_vector=True)

    assert metadata["pool_policy"] == "general"
    assert metadata["vector_weight"] == 0.2
    assert metadata["prior"]["enabled"] is False
    assert hits


def test_vector_card_pool_honors_card_weight(monkeypatch) -> None:
    docs = [
        _card("a", "anomaly_case", "案例 A", "固件升级", metric_id="ticket_count"),
        _card("b", "anomaly_case", "案例 B", "活动结束", metric_id="ticket_count"),
    ]
    monkeypatch.setattr(retriever, "docs_for_task", lambda **kwargs: docs)
    monkeypatch.setattr(retriever, "vector_scores", lambda query, docs_: [0.9, 0.1])
    monkeypatch.setattr(settings, "vector_rrf_weight", 0.0)
    monkeypatch.setattr(settings, "vector_rrf_weight_cards", 0.8)

    hits, metadata = retriever.retrieve_with_metadata(
        "完全无关的查询词", allowed_kinds={"anomaly_case"}, top_n=2, use_vector=True)

    assert metadata["vector"] is True
    assert metadata["vector_weight"] == pytest.approx(0.8)
    assert metadata["channel_count"] == 3
    assert hits[0].doc_id == "a"
