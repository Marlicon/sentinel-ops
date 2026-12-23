"""语料仓库：加载 corpus.jsonl，提供按 kind / scope / 留出组的过滤视图。

单例缓存，避免每次检索都重读文件。防泄漏规则在检索层强制：案例卡与证据文档按
leakage_group 过滤；留出某根因族时，该族 anomaly_case / evidence_doc 整体不可见，
但 metric_def / dimension_node / sop / owner_policy 这类通用卡仍可见。
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from app.common import data_paths
from app.domain.agent import RetrievalHit
from app.knowledge.overlay import apply_overlay

ROOT = Path(__file__).resolve().parents[3]
CORPUS_PATH = data_paths.CORPUS_PATH

GENERIC_KINDS = {"metric_def", "dimension_node", "sop", "owner_policy"}
SENSITIVE_KINDS = {"anomaly_case", "evidence_doc"}


def _maps_to_family(doc: dict, family: str) -> bool:
    """该卡是否需要随该根因族一并留出。

    L2 §3.4：SOP 的 `is_generic=true` 表示通用 SOP（人工编写的处置规则），
    留出某族时**不**排除；`is_generic=false` 表示从某案例具体结论派生，随该族留出。
    通用 SOP 保留后，OOD 测的是「无同族先例时能否靠维度层级 + 通用规则泛化」
    （L2 §394），而不是「族名是否在候选里」——若把通用 SOP 也留出，真值族在候选
    假设中结构性不可达，OOD 准确率恒为 0，评测失去区分度。
    字段缺省时按通用卡处理（只有显式标注为派生卡才留出）。
    """
    payload = doc.get("payload", {})
    if payload.get("is_generic", True):
        return False
    families = (payload.get("applies_to") or {}).get("root_cause_families") or []
    if family in families:
        return True
    return family in (payload.get("root_cause_families") or [])


@lru_cache(maxsize=4)
def load_docs(path: str | None = None, use_overlay: bool = True) -> tuple[dict, ...]:
    """加载语料；use_overlay=False 供知识运营台做影响面重跑模拟。"""
    # 默认路径在调用时解析（而非定义时绑定），便于 v2 默认与历史测试显式切换语料。
    p = Path(path) if path else Path(CORPUS_PATH)
    if not p.exists():
        return ()
    docs = [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]
    return tuple(apply_overlay(docs) if use_overlay else docs)


def invalidate_cache() -> None:
    load_docs.cache_clear()


def docs_for_task(
    holdout_family: str | None = None,
    allowed_kinds: set[str] | None = None,
    scope: dict | None = None,
    exclude_case_ids: set[str] | None = None,
) -> list[dict]:
    """返回对当前任务可见的语料文档。

    holdout_family 非空时排除该根因族的案例卡与证据文档（leave-one-root-cause-out），
    同时排除从该族案例结论派生的 SOP / 派单规则卡（is_generic=false）；
    通用 SOP（is_generic=true）、口径、维度层级这类通用先验仍可见。
    exclude_case_ids 排除指定 case 自身的案例卡：案例卡正文由该 case 的现象与指标拼成，
    payload 直接带 root_cause_label 与 drill_path，in-distribution 下检索到自身卡等于读答案。
    证据文档不在排除范围内——它是归因要去找的目标，不是答案。
    技术 RAG 消融只允许通用卡；无 RAG 返回空列表。
    """
    out = []
    for doc in apply_overlay(list(load_docs(use_overlay=False)), scope=scope):
        kind = doc["kind"]
        if allowed_kinds is not None and kind not in allowed_kinds:
            continue
        guard = doc.get("eval_guard", {})
        family = guard.get("root_cause_family", "*")
        if kind in SENSITIVE_KINDS and holdout_family and family == holdout_family:
            continue
        if holdout_family and kind in {"sop", "owner_policy"} and _maps_to_family(doc, holdout_family):
            continue
        if (
            exclude_case_ids
            and kind == "anomaly_case"
            and doc.get("payload", {}).get("case_id") in exclude_case_ids
        ):
            continue
        out.append(doc)
    return out


def to_hit(
    doc: dict,
    rrf_score: float = 0.0,
    channel: str | None = None,
    tiebreak: float = 0.0,
) -> RetrievalHit:
    guard = doc.get("eval_guard", {})
    payload = doc.get("payload", {})
    hit_channel = channel or ("evidence" if doc["kind"] == "evidence_doc" else "hypothesis")
    evidence_refs: list[str] = []
    if doc["kind"] == "evidence_doc":
        ref = payload.get("source_ref")
        if ref:
            evidence_refs.append(ref)
    elif doc["kind"] == "anomaly_case":
        evidence_refs = list(payload.get("evidence_refs", []))
    return RetrievalHit(
        doc_id=doc["id"],
        kind=doc["kind"],
        title=doc["title"],
        body=doc["body"],
        rrf_score=rrf_score,
        tiebreak=tiebreak,
        channel=hit_channel,
        evidence_refs=evidence_refs,
        root_cause_family=guard.get("root_cause_family", "*"),
        payload=payload,
    )
