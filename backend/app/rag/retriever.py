"""三路混合检索：本地 bge 向量 + BM25 + 关键词 → RRF → 双通道。

向量索引在语料构建期持久化；模型与索引均在本地，首次准备后 lite 可离线运行。
防泄漏与 kind/scope 过滤先于三路打分，留出族不会进入向量候选或模型上下文。
"""

from __future__ import annotations

import math
import re
from collections import Counter

from app.config import settings
from app.domain.agent import RetrievalHit
from app.rag.priors import RetrievalPrior, evidence_entity_type, infer_retrieval_prior
from app.rag.store import docs_for_task, to_hit
from app.rag.vector_index import VectorIndexUnavailable, vector_scores

TOKEN_RE = re.compile(r"[\w\u4e00-\u9fff]+")
RRF_K = 60
CARD_POOL_KINDS = frozenset({"anomaly_case", "evidence_doc"})


def tokenize(text: str) -> list[str]:
    """中文按单字 + 连续词、英文按词切分，兼顾中文无分词的召回。"""
    tokens: list[str] = []
    for match in TOKEN_RE.findall(text.lower()):
        if re.match(r"[\u4e00-\u9fff]", match):
            tokens.extend(match)  # 中文逐字
            tokens.append(match)  # 完整词也保留
        else:
            tokens.append(match)
    return tokens


def _bm25_scores(query: str, doc_texts: list[str]) -> list[float]:
    """标准 BM25，k1=1.5 b=0.75；空语料返回空列表。"""
    if not doc_texts:
        return []
    corpus_tokens = [tokenize(t) for t in doc_texts]
    avgdl = sum(len(t) for t in corpus_tokens) / len(corpus_tokens) or 1.0
    df: Counter[str] = Counter()
    for toks in corpus_tokens:
        df.update(set(toks))
    n = len(corpus_tokens)
    q_tokens = tokenize(query)
    k1, b = 1.5, 0.75
    scores = []
    for toks in corpus_tokens:
        tf = Counter(toks)
        score = 0.0
        for q in q_tokens:
            if q not in tf:
                continue
            idf = math.log(1 + (n - df[q] + 0.5) / (df[q] + 0.5))
            score += idf * (tf[q] * (k1 + 1)) / (tf[q] + k1 * (1 - b + b * len(toks) / avgdl))
        scores.append(score)
    return scores


def _keyword_scores(query: str, doc_texts: list[str], doc_keywords: list[list[str]]) -> list[float]:
    """关键词/标签精确命中打分：命中一个关键词 +1，命中标题词 +0.5。"""
    q_tokens = set(tokenize(query))
    scores = []
    for text, kws in zip(doc_texts, doc_keywords):
        score = 0.0
        for kw in kws:
            kw_tokens = set(tokenize(kw))
            if kw_tokens and kw_tokens <= q_tokens:
                score += 1.0
            elif kw_tokens & q_tokens:
                score += 0.3
        scores.append(score)
    return scores


def _rrf(rankings: list[list[int]], weights: list[float] | None = None) -> dict[int, float]:
    """加权 Reciprocal Rank Fusion：score(d) = Σ w_i / (K + rank_i)。

    权重让语义通道可以弱于稀疏通道：SOP / 责任人这类人工规则卡靠精确词命中，
    若被向量相似度带偏会直接翻转根因排序，因此向量路默认只作补充。
    """
    fused: dict[int, float] = {}
    for position, ranking in enumerate(rankings):
        weight = 1.0 if weights is None else weights[position]
        if weight <= 0:
            continue
        for rank, idx in enumerate(ranking, start=1):
            fused[idx] = fused.get(idx, 0.0) + weight / (RRF_K + rank)
    return fused


def retrieve_with_metadata(
    query: str,
    *,
    holdout_family: str | None = None,
    allowed_kinds: set[str] | None = None,
    exclude_case_ids: set[str] | None = None,
    top_n: int = 8,
    use_vector: bool = True,
    scope: dict | None = None,
) -> tuple[list[RetrievalHit], dict]:
    """单轮三路检索，同时返回通道状态，禁止把向量降级静默伪装成三路召回。

    use_vector=False 用于人工规则卡（SOP / 责任人）池：这类卡靠精确词命中生效，
    语义相似度会把规则卡带偏并翻转根因排序，语义召回只服务案例与证据池。
    exclude_case_ids 在打分前剔除案例自身卡，避免 in-distribution 自检索。
    """
    docs = docs_for_task(
        holdout_family=holdout_family,
        allowed_kinds=allowed_kinds,
        exclude_case_ids=exclude_case_ids,
        scope=scope,
    )
    metadata: dict = {
        "bm25": True,
        "keyword": True,
        "vector": False,
        "vector_reason": "",
        "doc_count": len(docs),
    }
    if not docs:
        return [], metadata
    doc_kinds = {doc.get("kind") for doc in docs}
    # 仅显式 kinds 限定为卡片池时启用卡片融合权重与业务先验；通用/SOP/制度查询保持原 0.3。
    cards_only = doc_kinds <= CARD_POOL_KINDS
    metadata["pool_policy"] = "cards" if cards_only else "general"
    body_texts = [f"{d.get('title', '')} {d.get('body', '')}" for d in docs]
    keywords = [list(d.get("keywords", [])) for d in docs]

    bm25 = _bm25_scores(query, body_texts)
    kw = _keyword_scores(query, body_texts, keywords)

    def ranking(scores: list[float]) -> list[int]:
        return sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)

    rankings = [ranking(bm25), ranking(kw)]
    weights = [1.0, 1.0]
    if use_vector:
        try:
            vector = vector_scores(query, docs)
        except VectorIndexUnavailable as exc:
            metadata["vector_reason"] = str(exc)[:240]
        else:
            rankings.append(ranking(vector))
            vector_weight = (settings.vector_rrf_weight_cards if cards_only
                             else settings.vector_rrf_weight)
            weights.append(vector_weight)
            metadata["vector"] = True
            metadata["vector_weight"] = vector_weight
    else:
        metadata["vector_reason"] = "规则卡池按设计只用稀疏通道"

    fused = _rrf(rankings, weights)
    # 业务先验只调整融合分（软召回），不改 RRF 公式本身；仅在卡片池启用。
    prior = RetrievalPrior()
    if cards_only:
        prior = infer_retrieval_prior(query)
        if prior.metric_id and settings.anomaly_metric_boost > 1.0:
            for idx, doc in enumerate(docs):
                if (doc.get("kind") == "anomaly_case"
                        and str((doc.get("payload") or {}).get("metric_id") or "") == prior.metric_id):
                    fused[idx] = fused.get(idx, 0.0) * settings.anomaly_metric_boost
        if prior.primary_types and settings.evidence_type_boost_primary > 1.0:
            for idx, doc in enumerate(docs):
                if doc.get("kind") != "evidence_doc":
                    continue
                entity_type = evidence_entity_type(doc)
                if entity_type in prior.primary_types:
                    fused[idx] = fused.get(idx, 0.0) * settings.evidence_type_boost_primary
                elif entity_type in prior.secondary_types:
                    fused[idx] = fused.get(idx, 0.0) * settings.evidence_type_boost_secondary
        metadata["prior"] = {
            "metric_id": prior.metric_id,
            "primary_types": list(prior.primary_types),
            "secondary_types": list(prior.secondary_types),
            "source": prior.source,
            "anomaly_metric_boost": settings.anomaly_metric_boost,
            "evidence_type_boost_primary": settings.evidence_type_boost_primary,
            "evidence_type_boost_secondary": settings.evidence_type_boost_secondary,
        }
    else:
        metadata["prior"] = {"enabled": False, "reason": "general_pool_keeps_conservative_fusion"}
    # RRF 只看名次不看分差，小池子（规则卡池只有 5 张）里两路名次互换会精确打平，
    # 排序退化成依赖候选插入顺序——同一 query 的结果会随无关文档的增减而翻转。
    # 平局用 BM25 归一化幅度决胜：BM25 保留分差信息，权重远小于 RRF 分量，
    # 只在 RRF 完全相等时生效，不改变非平局的名次。
    bm25_max = max(bm25) or 1.0
    top_idx = sorted(
        fused,
        key=lambda i: (round(fused[i], 9), bm25[i] / bm25_max),
        reverse=True,
    )[:top_n]
    hits = [
        to_hit(docs[i], round(fused[i], 6), tiebreak=round(bm25[i] / bm25_max, 6))
        for i in top_idx
        if fused[i] > 0
    ]
    metadata["channel_count"] = len(rankings)
    return hits, metadata


def retrieve(
    query: str,
    *,
    holdout_family: str | None = None,
    allowed_kinds: set[str] | None = None,
    exclude_case_ids: set[str] | None = None,
    top_n: int = 8,
    use_vector: bool = True,
    scope: dict | None = None,
) -> list[RetrievalHit]:
    """保持既有调用契约，仅返回按 RRF 降序的命中。"""
    hits, _ = retrieve_with_metadata(
        query,
        holdout_family=holdout_family,
        allowed_kinds=allowed_kinds,
        exclude_case_ids=exclude_case_ids,
        top_n=top_n,
        use_vector=use_vector,
        scope=scope,
    )
    return hits


def reflect(
    query: str,
    first_hits: list[RetrievalHit],
    *,
    holdout_family: str | None = None,
    allowed_kinds: set[str] | None = None,
    exclude_case_ids: set[str] | None = None,
    max_rounds: int = 2,
    coverage_threshold: float = 0.5,
    scope: dict | None = None,
) -> tuple[list[RetrievalHit], dict[str, float]]:
    """Reflection 充分性判断 + 缺失槽位补检索（L1 §4.2）。

    覆盖率 = 命中里带 evidence_ref 的案例/证据文档占比。低于阈值时，把首轮未覆盖的
    关键词拼成补充 query 再检索一轮（≤max_rounds），返回最终命中与一次/二次覆盖率对照。
    """
    def coverage(hits: list[RetrievalHit]) -> float:
        if not hits:
            return 0.0
        with_ref = sum(1 for h in hits if h.evidence_refs)
        return round(with_ref / len(hits), 4)

    first_cov = coverage(first_hits)
    all_hits = list(first_hits)
    current_cov = first_cov
    rounds = 0
    if first_cov < coverage_threshold:
        covered = set()
        for h in first_hits:
            covered.update(tokenize(h.title + " " + h.body))
        missing = [t for t in tokenize(query) if t not in covered]
        supplement = " ".join(dict.fromkeys(missing))[:120] or query
        rounds = 1
        second = retrieve(
            supplement,
            holdout_family=holdout_family,
            allowed_kinds=allowed_kinds,
            exclude_case_ids=exclude_case_ids,
            top_n=6,
            scope=scope,
        )
        seen = {h.doc_id for h in all_hits}
        all_hits.extend(h for h in second if h.doc_id not in seen)
        current_cov = coverage(all_hits)
        rounds = min(rounds, max_rounds)

    return all_hits[:10], {
        "first_pass": first_cov,
        "final": current_cov,
        "reflection_rounds": float(rounds),
        "threshold": coverage_threshold,
    }
