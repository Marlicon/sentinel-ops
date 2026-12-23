"""块级混合检索：BM25 + 关键词 + 向量（块级索引）→ 加权 RRF → 可选重排。

与卡片检索（app.rag.retriever）分开：这里的候选来自结构化分块索引，作用域
（租户、密级、生效日期、文档类型、版本、分块策略）在候选列表与向量查询两侧
同时生效——稀疏通道只看到过滤后的块，向量通道把同一组条件下推进 sqlite-vec。

2026-12-17 第二轮调优（R2）增加三个可消融开关，默认不改变旧口径：
- ``decompose=True``：按问号/分号/明确连接词拆子问题，每个子问题独立检索并
  至少保留 best-1，其余按覆盖 RRF 融合（每子查询追加原问题作领域上下文）；
- ``table_routing=True``：问「表/附表/档位/阶梯/清单」时给表格块加权；问
  「计算/公式/口径」时给条款块加权并压低表格表头词的重叠分；
- ``rerank_mode``：``off`` / ``lexical``（旧词面补丁）/ ``cross_encoder`` /
  ``llm``。后两者不可用时退回 lexical，并写清 ``rerank_status`` 与原因。
"""

from __future__ import annotations

import math
import re
import time
from collections import Counter
from typing import Any

from app.rag.chunk_index import ChunkIndex, ScopeFilter
from app.rag.multi_hop import decompose_query
from app.rag.rerank_models import RerankUnavailable, cross_encoder_scores, llm_rerank
from app.rag.retriever import _rrf
from app.rag.vector_index import EmbedFn, VectorIndexUnavailable

_QUERY_TOKEN_RE = re.compile(r"[一-鿿]+|[a-z0-9]+", re.IGNORECASE)
_DEFAULT_VECTOR_WEIGHT = 0.3
_LEXICAL_RERANK_WEIGHT = 0.04
_TITLE_RERANK_WEIGHT = 0.25
_GOVERNING_VERSION_BONUS = 0.02
# 路由权重是直接叠在 RRF 融合分上的修正，不依赖 rerank 的 order-overlap 补丁
_TABLE_ROUTE_BONUS = 0.018
_CLAUSE_ROUTE_BONUS = 0.012
_TABLE_HEADER_DAMPING = 0.35
# 只在问题明确问「现在/当前/现行」时偏向最新生效版本；多跳题同时问主合同
# 与补充协议时不给整份补充协议统一加偏置，否则会挤掉主合同期望条款
_TEMPORAL_MARKERS = ("现在", "目前", "当前", "现行", "最新", "生效后", "如今")
# 合同/制度口语与书面术语的同义扩展；只在原词出现时追加，不替换原问题
_QUERY_EXPANSIONS = {
    "在线率": "可用性 统计周期 不可用分钟数",
    "日历日": "自然日",
    "物联接入": "设备影子 固件版本管理",
    "常规事项": "审批人 办理时限",
}
# 高频疑问/文档泛词不参与稀疏匹配；保留「计算/口径/可用性」等业务词
_STOP_TERMS = frozenset({
    "如何", "什么", "多少", "哪些", "是否", "分别", "怎么", "怎样", "请问",
    "合同", "条款", "制度", "表格", "规定", "约定", "相关", "关于",
})
_TABLE_INTENT_RE = re.compile(
    r"(?:附?表\s*[0-9一二三四五六七八九十]+|表格|表头|档位|阶梯|审批权限表|"
    r"时限与考核标准表|考核标准表|附件清单|合同附件清单|服务清单)"
)
_CLAUSE_INTENT_TERMS = (
    "计算", "公式", "口径", "如何得出", "怎么算", "如何算", "怎么计算",
    "折算", "按什么公式", "算法",
)
# 多跳子查询只看 7.2/5.1 这类跨制度同文条款时，用原问题命中的制度领域词
# 给每个子查询补领域上下文，避免把“临时授权”误认成指标口径制度。
_DOMAIN_CONTEXT_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("数据导出", "数据脱敏", "脱敏", "数据分级", "个人信息", "数据安全", "导出审批"), "数据安全 数据导出"),
    (("账号权限", "账号开通", "权限回收", "特权账号", "最小授权"), "账号权限"),
    (("生产变更", "发布窗口", "灰度发布", "回滚预案", "变更发布"), "变更发布 生产变更"),
    (("故障应急", "故障处置", "故障分级", "应急响应", "故障发现", "监控告警"), "故障应急"),
    (("客户工单", "工单处理", "客户投诉", "投诉升级", "工单超时", "回访"), "客户服务 工单"),
    (("计费结算", "费用减免", "费用结算", "对账", "开票", "错账", "超额减免"), "计费结算"),
    (("指标口径", "指标定义", "口径评审", "报表发布", "指标字典", "口径不一致"), "指标口径"),
    (("供应商", "外包", "准入评估", "外包人员"), "供应商外包"),
)


def _domain_context(query: str) -> str:
    """从原问题提取制度领域词，作为多跳子查询的上下文（不重复整句）。"""
    additions: list[str] = []
    for keywords, context in _DOMAIN_CONTEXT_RULES:
        if any(keyword in query for keyword in keywords):
            additions.append(context)
    return " ".join(additions[:2])
LEGACY_SCOPE_KEYS = (
    "chunk_id", "doc_id", "doc_type", "version", "title", "text", "locator",
    "tenant", "confidentiality", "clearance_rank", "effective_from", "effective_to",
    "contract_no", "policy_id", "policy_no", "source_unit", "section_path",
    "clause_no", "article_title", "table_caption", "page", "char_start", "char_end",
    "keywords", "chunking",
)
_RERANK_MODES = {"off", "lexical", "cross_encoder", "llm"}


def _tokenize(text: str) -> list[str]:
    """中文二元组 + 英文/数字词，去掉少量疑问/泛文档词。"""
    tokens: list[str] = []
    for match in _QUERY_TOKEN_RE.finditer((text or "").lower()):
        piece = match.group(0)
        if re.fullmatch(r"[一-鿿]+", piece):
            if len(piece) == 1:
                candidates = [piece]
            else:
                candidates = [piece[index:index + 2] for index in range(len(piece) - 1)]
            tokens.extend(token for token in candidates if token not in _STOP_TERMS)
        else:
            tokens.append(piece)
    return tokens


def _query_terms(text: str) -> set[str]:
    return set(_tokenize(text))


def _expand_query(query: str) -> str:
    additions = [
        expansion
        for phrase, expansion in _QUERY_EXPANSIONS.items()
        if phrase in query and expansion not in query
    ]
    return " ".join([query, *additions]) if additions else query


def _term_overlap(query_terms: set[str], text: str) -> float:
    if not query_terms:
        return 0.0
    return len(query_terms & set(_tokenize(text))) / len(query_terms)


def _bm25_token_scores(
    query_tokens: list[str],
    docs_tokens: list[list[str]],
    *,
    k1: float = 1.5,
    b: float = 0.75,
) -> list[float]:
    if not docs_tokens:
        return []
    if not query_tokens:
        return [0.0] * len(docs_tokens)
    avgdl = sum(len(tokens) for tokens in docs_tokens) / len(docs_tokens) or 1.0
    df: Counter[str] = Counter()
    for tokens in docs_tokens:
        df.update(set(tokens))
    n = len(docs_tokens)
    scores: list[float] = []
    for tokens in docs_tokens:
        tf = Counter(tokens)
        score = 0.0
        for query_token in query_tokens:
            if query_token not in tf:
                continue
            idf = math.log(1 + (n - df[query_token] + 0.5) / (df[query_token] + 0.5))
            score += idf * (
                tf[query_token] * (k1 + 1)
            ) / (
                tf[query_token] + k1 * (1 - b + b * len(tokens) / avgdl)
            )
        scores.append(score)
    return scores


def _keyword_chunk_scores(
    query_tokens: set[str],
    keywords: list[list[str]],
) -> list[float]:
    scores: list[float] = []
    for words in keywords:
        score = 0.0
        for word in words:
            word_tokens = set(_tokenize(str(word)))
            if not word_tokens:
                continue
            # 只接受完整关键词命中；部分命中会让同章节共享的标题词
            # （例如所有 5.x 的「服务费用与结算」）一起获得固定加分造成错排
            if word_tokens <= query_tokens:
                score += 1.0
        scores.append(score)
    return scores


def _governing_flags(candidates: list[dict[str, Any]]) -> list[bool]:
    """多版本候选同时可见时，标记同一 doc_id 下 effective_from 最新的块。"""
    latest: dict[str, str] = {}
    for item in candidates:
        doc_id = str(item.get("doc_id") or "")
        effective_from = str(item.get("effective_from") or "")
        if effective_from > latest.get(doc_id, ""):
            latest[doc_id] = effective_from
    flags: list[bool] = []
    for item in candidates:
        doc_id = str(item.get("doc_id") or "")
        flags.append(str(item.get("effective_from") or "") == latest.get(doc_id, ""))
    return flags


def _public_hit(candidate: dict[str, Any]) -> dict[str, Any]:
    return {key: candidate[key] for key in LEGACY_SCOPE_KEYS if key in candidate}


def _is_table_candidate(candidate: dict[str, Any]) -> bool:
    return str(candidate.get("source_unit") or "").startswith("table:") or bool(
        candidate.get("table_caption")
    )


def detect_query_intent(query: str) -> str:
    """表格/条款意图路由：table / clause / mixed / none。"""
    table = bool(_TABLE_INTENT_RE.search(query or ""))
    clause = any(term in (query or "") for term in _CLAUSE_INTENT_TERMS)
    if table and clause:
        return "mixed"
    if table:
        return "table"
    if clause:
        return "clause"
    return "none"


def _resolve_rerank_mode(rerank_mode: str | None, rerank: bool) -> str:
    mode = (rerank_mode or ("lexical" if rerank else "off")).strip().lower()
    if mode not in _RERANK_MODES:
        raise ValueError(f"不支持的 rerank_mode：{rerank_mode}")
    return mode


def _base_metadata(*, vector_weight: float, use_vector: bool) -> dict[str, Any]:
    return {
        "bm25": True,
        "keyword": True,
        "vector": False,
        "vector_weight": float(vector_weight) if use_vector and vector_weight > 0 else 0.0,
        "vector_reason": "",
        "rerank": False,
        "rerank_weight": _LEXICAL_RERANK_WEIGHT,
        "governing_version_bonus": _GOVERNING_VERSION_BONUS,
        "candidate_count": 0,
        "channel_count": 2,
        "query_rewritten": False,
        "temporal_version_boost": False,
        "table_routing": False,
        "table_intent": "none",
        "subqueries": [],
        "coverage_units": [],
        "decomposition": "none",
        "rerank_latency_ms": 0,
        "elapsed_ms": 0,
    }


def _channel_rank_maps(
    rankings_by_channel: dict[str, list[int]],
) -> list[dict[str, int | None]]:
    # 由调用方按 candidate position 填；这里只返回便捷映射（rank 1 起）
    maps: dict[int, dict[str, int | None]] = {}
    for channel, ordered in rankings_by_channel.items():
        for rank, position in enumerate(ordered, start=1):
            maps.setdefault(position, {})[channel] = rank
    if not maps:
        return []
    max_position = max(maps)
    return [maps.get(index, {}) for index in range(max_position + 1)]


def _search_single(
    index: ChunkIndex,
    query: str,
    scope: ScopeFilter,
    candidates: list[dict[str, Any]],
    *,
    top_k: int = 10,
    vector_weight: float = _DEFAULT_VECTOR_WEIGHT,
    use_vector: bool = True,
    rerank_mode: str = "lexical",
    table_routing: bool = False,
    embed_fn: EmbedFn | None = None,
    vector_k: int | None = None,
    intent_query: str | None = None,
    rerank_top_n: int | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """对一批固定候选做一次检索（可被多跳的某个子查询调用）。"""
    metadata = _base_metadata(vector_weight=vector_weight, use_vector=use_vector)
    metadata["rerank_mode"] = rerank_mode
    metadata["rerank_status"] = "off" if rerank_mode == "off" else "requested"
    if not query.strip():
        return [], metadata
    expanded_query = _expand_query(query)
    metadata["query_rewritten"] = expanded_query != query
    metadata["candidate_count"] = len(candidates)
    if not candidates:
        return [], metadata

    position_by_id = {item["chunk_id"]: position for position, item in enumerate(candidates)}
    body_texts = [str(item.get("text") or "") for item in candidates]
    title_texts = [str(item.get("title") or "") for item in candidates]
    keywords = [list(item.get("keywords") or []) for item in candidates]
    query_tokens = _tokenize(expanded_query)
    query_token_set = set(query_tokens)
    docs_tokens = [
        _tokenize(f"{title} {body}")
        for title, body in zip(title_texts, body_texts, strict=True)
    ]
    bm25 = _bm25_token_scores(query_tokens, docs_tokens)
    keyword = _keyword_chunk_scores(query_token_set, keywords)

    def ranking(scores: list[float]) -> list[int]:
        return sorted(
            (position for position, score in enumerate(scores) if score > 0),
            key=lambda position: (scores[position], -position),
            reverse=True,
        )

    rankings = [ranking(bm25), ranking(keyword)]
    weights = [1.0, 1.0]
    ranking_by_channel: dict[str, list[int]] = {
        "bm25": rankings[0],
        "keyword": rankings[1],
    }
    vector_by_id: dict[str, float] = {}
    if use_vector and vector_weight > 0:
        limit = vector_k or max(50, top_k * 5)
        try:
            vector_hits = index.search_vector(
                expanded_query, scope, top_k=limit, embed_fn=embed_fn
            )
        except VectorIndexUnavailable as exc:
            metadata["vector_reason"] = str(exc)[:240]
        else:
            vector_ranking = [
                position_by_id[hit["chunk_id"]]
                for hit in vector_hits
                if hit["chunk_id"] in position_by_id
            ]
            vector_by_id = {
                hit["chunk_id"]: float(hit.get("vector_score", 0.0)) for hit in vector_hits
            }
            ranking_by_channel["vector"] = vector_ranking
            if vector_ranking:
                rankings.append(vector_ranking)
                weights.append(float(vector_weight))
                metadata["vector"] = True
                metadata["vector_top_k"] = limit
            else:
                metadata["vector_reason"] = "向量通道没有返回命中"
    elif use_vector and vector_weight <= 0:
        metadata["vector_reason"] = "向量权重为 0"
    else:
        metadata["vector_reason"] = "向量通道已关闭"

    fused = _rrf(rankings, weights)
    governing = _governing_flags(candidates)
    temporal_query = any(marker in query for marker in _TEMPORAL_MARKERS)
    metadata["temporal_version_boost"] = temporal_query
    if temporal_query and _GOVERNING_VERSION_BONUS:
        for position, is_governing in enumerate(governing):
            if is_governing and position in fused:
                fused[position] += _GOVERNING_VERSION_BONUS

    # ---- 表格/条款意图路由：先作用在融合分上，不靠 rerank 的重叠分掩盖 ----
    intent = detect_query_intent(intent_query if intent_query is not None else query)
    metadata["table_intent"] = intent
    metadata["table_routing"] = bool(table_routing)
    table_positions = {
        position for position, candidate in enumerate(candidates)
        if _is_table_candidate(candidate)
    }
    if table_routing and intent in {"table", "clause", "mixed"}:
        if intent == "table":
            for position in table_positions:
                if position in fused:
                    fused[position] += _TABLE_ROUTE_BONUS
        elif intent == "clause":
            for position in fused:
                fused[position] += (
                    -_CLAUSE_ROUTE_BONUS if position in table_positions else _CLAUSE_ROUTE_BONUS
                )
        # mixed（同句既问表又问公式）不强行偏向一类，交给分解后的子查询分别路由
        metadata["table_route_bonus"] = {
            "table": _TABLE_ROUTE_BONUS,
            "clause": _CLAUSE_ROUTE_BONUS,
            "mixed": 0.0,
        }[intent]

    bm25_max = max(bm25) or 1.0
    ordered = sorted(
        fused,
        key=lambda position: (round(fused[position], 9), bm25[position] / bm25_max),
        reverse=True,
    )

    lexical_components: dict[int, float] = {}
    lexical_scored: dict[int, float] = {}

    def compute_lexical() -> None:
        can_damp = bool(table_routing and intent == "clause")
        for position in fused:
            body_overlap = _term_overlap(query_token_set, body_texts[position])
            title_overlap = _term_overlap(query_token_set, title_texts[position])
            component = _LEXICAL_RERANK_WEIGHT * (
                body_overlap + _TITLE_RERANK_WEIGHT * title_overlap
            )
            if can_damp and position in table_positions:
                component *= _TABLE_HEADER_DAMPING
            lexical_components[position] = round(component, 6)
            lexical_scored[position] = fused[position] + component

    final_scores: dict[int, float] = dict(fused)
    order_after_rerank = list(ordered)
    rerank_status = "off" if rerank_mode == "off" else "applied"
    if rerank_mode == "lexical":
        lexical_started = time.perf_counter()
        compute_lexical()
        metadata["rerank_latency_ms"] = int((time.perf_counter() - lexical_started) * 1000)
        pool = ordered[: max(top_k * 2, 20)]
        candidate_order = sorted(
            pool, key=lambda position: (round(lexical_scored[position], 9),
                                        bm25[position] / bm25_max), reverse=True
        )
        order_after_rerank = candidate_order + ordered[len(pool):]
        final_scores = dict(lexical_scored)
        metadata["rerank"] = True
        metadata["rerank_effective_mode"] = "lexical"
        metadata["rerank_status"] = "applied"
        metadata["table_header_suppressed"] = bool(
            table_routing and intent == "clause"
        )
    elif rerank_mode in {"cross_encoder", "llm"}:
        pool_size = rerank_top_n or max(top_k * 2, 20)
        pool = ordered[:pool_size]
        semantic_started = time.perf_counter()
        semantic_scores: dict[int, float] | None = None
        failure_reason = ""
        token_usage = 0
        model_name: str | None = None
        if rerank_mode == "cross_encoder":
            try:
                docs = [f"{title_texts[position]} {body_texts[position]}" for position in pool]
                scores = cross_encoder_scores(query, docs)
            except RerankUnavailable as exc:
                failure_reason = str(exc)[:240]
            else:
                semantic_scores = {
                    position: float(score) for position, score in zip(pool, scores, strict=True)
                }
                from app.rag.rerank_models import cross_encoder_model_name

                model_name = cross_encoder_model_name()
        else:
            pool_candidates = [
                {
                    "chunk_id": candidates[position]["chunk_id"],
                    "title": title_texts[position],
                    "text": body_texts[position],
                }
                for position in pool
            ]
            scores_by_id, llm_meta = llm_rerank(
                query, pool_candidates, max_candidates=pool_size
            )
            token_usage = int(llm_meta.get("tokens", 0) or 0)
            model_name = llm_meta.get("model")
            if scores_by_id is not None:
                by_id = {candidates[position]["chunk_id"]: position for position in pool}
                semantic_scores = {
                    by_id[chunk_id]: score for chunk_id, score in scores_by_id.items()
                    if chunk_id in by_id
                }
            else:
                failure_reason = str(llm_meta.get("reason") or llm_meta.get("status") or "unavailable")
                metadata["rerank_status"] = llm_meta.get("status") or "skipped"
        metadata["rerank_latency_ms"] = int((time.perf_counter() - semantic_started) * 1000)
        if token_usage:
            metadata["rerank_tokens"] = token_usage
        if model_name:
            metadata["rerank_model"] = model_name

        if semantic_scores is None:
            # 语义模型不可用：显式降级到旧词面补丁，并把原因写入 metadata
            compute_lexical()
            candidate_order = sorted(
                pool, key=lambda position: (round(lexical_scored[position], 9),
                                             bm25[position] / bm25_max), reverse=True
            )
            order_after_rerank = candidate_order + ordered[len(pool):]
            final_scores = dict(lexical_scored)
            metadata["rerank"] = True
            metadata["rerank_effective_mode"] = "lexical"
            metadata["rerank_status"] = "fallback_lexical"
            metadata["rerank_reason"] = failure_reason or "semantic_reranker_unavailable"
            metadata["rerank_fallback"] = True
        else:
            # 语义分数定点排序；未进重排池的尾部保持原顺序
            semantic_scores = {pos: round(score, 6) for pos, score in semantic_scores.items()}
            candidate_order = sorted(
                pool,
                key=lambda position: (semantic_scores[position], fused[position]),
                reverse=True,
            )
            order_after_rerank = candidate_order + ordered[len(pool):]
            final_scores = dict(fused)
            final_scores.update(semantic_scores)
            metadata["rerank"] = True
            metadata["rerank_effective_mode"] = rerank_mode
            metadata["rerank_status"] = "applied"
            metadata["rerank_top_n"] = len(pool)
    else:
        metadata["rerank_effective_mode"] = "off"
        metadata["rerank_latency_ms"] = 0
    metadata["rerank_mode"] = rerank_mode
    metadata["rerank_status"] = metadata.get("rerank_status", rerank_status)
    metadata["rerank_candidate_count"] = min(
        len(ordered), (rerank_top_n or max(top_k * 2, 20))
    ) if rerank_mode in {"lexical", "cross_encoder", "llm"} else 0

    # 每个通道内名次（调试用）：只覆盖进入最终 ordering 的候选
    maps = _channel_rank_maps({
        channel: [position for position in mapping]
        for channel, mapping in ranking_by_channel.items()
    })

    hits: list[dict[str, Any]] = []
    for position in order_after_rerank[:top_k]:
        candidate = candidates[position]
        item = _public_hit(candidate)
        item["score"] = round(float(final_scores.get(position, 0.0)), 6)
        item["rrf_score"] = round(float(fused[position]), 6)
        item["bm25_score"] = round(bm25[position], 6)
        item["keyword_score"] = round(keyword[position], 6)
        item["vector_score"] = round(vector_by_id.get(candidate["chunk_id"], 0.0), 6)
        item["rerank_score"] = round(float(final_scores.get(position, 0.0)), 6)
        if position in lexical_components:
            item["lexical_overlap"] = lexical_components[position]
        if position < len(maps):
            item["channel_ranks"] = maps[position]
        item["source_unit"] = candidate.get("source_unit") or ""
        item["table"] = position in table_positions
        hits.append(item)

    metadata["channel_count"] = len(rankings)
    metadata["hit_count"] = len(hits)
    metadata["table_intent"] = intent
    metadata["rerank_effective_mode"] = metadata.get("rerank_effective_mode", "off")
    return hits, metadata


def _merge_subquery_hits(
    per_query: list[tuple[str, str, list[dict[str, Any]], dict[str, Any]]],
    *,
    top_k: int,
) -> tuple[list[dict[str, Any]], dict[str, Any], list[dict[str, Any]]]:
    """覆盖约束合并：每个子查询 best-1 必留，其余按 coverage RRF 融合。"""
    coverage: dict[str, float] = {}
    entries: dict[str, dict[str, Any]] = {}
    evidence: dict[str, list[dict[str, Any]]] = {}
    guaranteed: list[str] = []
    for sub_index, (subquery, _search_query, hits, _meta) in enumerate(per_query):
        for rank, hit in enumerate(hits, start=1):
            chunk_id = str(hit.get("chunk_id") or "")
            if not chunk_id:
                continue
            coverage[chunk_id] = coverage.get(chunk_id, 0.0) + 1.0 / (60 + rank)
            if chunk_id not in entries:
                entries[chunk_id] = dict(hit)
            evidence.setdefault(chunk_id, []).append(
                {
                    "subquery_index": sub_index,
                    "subquery": subquery,
                    "rank": rank,
                    "score": hit.get("score"),
                }
            )
        if hits:
            best = str(hits[0].get("chunk_id") or "")
            if best and best not in guaranteed:
                guaranteed.append(best)

    ordered_ids = sorted(
        entries,
        key=lambda chunk_id: (
            -coverage.get(chunk_id, 0.0),
            -float(entries[chunk_id].get("score") or 0.0),
        ),
    )
    # 共识候选：同时进入两个子查询前 4 且覆盖分靠前（如“服务未达标时减免
    # 金额如何计算？补充协议怎么调整上限？”里的 6.2 同时被两个子查询命中）。
    # 把这类候选排到各子查询 best-1 之前，避免只命中一个子查询的错位 top1
    # 压过共识答案；但门槛限定 top4，不能把偶然同时命中的通用条款当共识。
    consensus = [
        chunk_id for chunk_id in ordered_ids
        if len(evidence.get(chunk_id, [])) >= 2
        and max(item["rank"] for item in evidence[chunk_id]) <= 4
    ]
    consensus = consensus[: max(0, top_k - len(guaranteed))]
    front: list[str] = []
    for chunk_id in [*consensus, *guaranteed]:
        if chunk_id not in front:
            front.append(chunk_id)
    final_ids = [*front, *[cid for cid in ordered_ids if cid not in front]][:top_k]

    merged_hits: list[dict[str, Any]] = []
    for chunk_id in final_ids:
        item = dict(entries[chunk_id])
        item["score"] = round(coverage.get(chunk_id, 0.0), 6)
        item["coverage_rrf"] = round(coverage.get(chunk_id, 0.0), 6)
        item["matched_subquery_count"] = len(evidence.get(chunk_id, []))
        item["subquery_evidence"] = evidence.get(chunk_id, [])
        merged_hits.append(item)

    meta = per_query[0][3] if per_query else {}
    meta = dict(meta)
    meta["subqueries"] = [item[0] for item in per_query]
    meta["subquery_search_queries"] = [item[1] for item in per_query]
    meta["coverage_units"] = [
        {
            "subquery": subquery,
            "best_chunk_id": (hits[0].get("chunk_id") if hits else None),
            "best_doc_id": (hits[0].get("doc_id") if hits else None),
            "best_version": (hits[0].get("version") if hits else None),
            "best_source_unit": (hits[0].get("source_unit") if hits else None),
            "best_score": (hits[0].get("score") if hits else None),
        }
        for subquery, _sq, hits, _m in per_query
    ]
    meta["decomposition"] = "multi"
    meta["subquery_count"] = len(per_query)
    meta["rerank"] = any(item[3].get("rerank") for item in per_query)
    meta["rerank_latency_ms"] = sum(int(item[3].get("rerank_latency_ms", 0) or 0) for item in per_query)
    meta["rerank_tokens"] = sum(int(item[3].get("rerank_tokens", 0) or 0) for item in per_query)
    statuses = [item[3].get("rerank_status") for item in per_query]
    if all(status == "applied" for status in statuses):
        meta["rerank_status"] = "applied"
    elif "fallback_lexical" in statuses or "skipped" in statuses:
        meta["rerank_status"] = "fallback_lexical"
    meta["rerank_mode"] = per_query[0][3].get("rerank_mode", "lexical") if per_query else "lexical"
    meta["rerank_effective_mode"] = per_query[0][3].get("rerank_effective_mode", "lexical") if per_query else "lexical"
    meta["hit_count"] = len(merged_hits)
    meta["table_intent"] = "mixed" if len({
        item[3].get("table_intent") for item in per_query
    }) > 1 else meta.get("table_intent", "none")
    meta["subquery_metadata"] = [
        {
            "subquery": subquery,
            "table_intent": m.get("table_intent"),
            "candidate_count": m.get("candidate_count"),
            "vector": m.get("vector"),
            "rerank_status": m.get("rerank_status"),
            "rerank_mode": m.get("rerank_mode"),
            "hit_count": m.get("hit_count"),
        }
        for subquery, _sq, _hits, m in per_query
    ]
    return merged_hits, meta, []


def search_chunks(
    index: ChunkIndex,
    query: str,
    scope: ScopeFilter,
    *,
    top_k: int = 10,
    vector_weight: float = _DEFAULT_VECTOR_WEIGHT,
    use_vector: bool = True,
    rerank: bool = True,
    embed_fn: EmbedFn | None = None,
    vector_k: int | None = None,
    rerank_mode: str | None = None,
    decompose: bool = False,
    table_routing: bool = False,
    llm_decompose: bool = False,
    rerank_top_n: int | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """执行一次块级混合检索，返回命中与通道元数据。

    ``rerank_mode`` 未传时兼容旧调用：``rerank=True`` → lexical，
    ``rerank=False`` → off。``decompose``/``table_routing`` 默认关闭，旧评测
    （structured_w0.3 / structured_w0.3_rerank）口径保持不变；新配置显式开启。
    """
    resolved_mode = _resolve_rerank_mode(rerank_mode, rerank)
    metadata = _base_metadata(vector_weight=vector_weight, use_vector=use_vector)
    metadata["rerank_mode"] = resolved_mode
    metadata["decomposition"] = "none"
    overall_started = time.perf_counter()
    if not query.strip():
        return [], metadata

    candidates = index.list_chunks(scope)
    metadata["candidate_count"] = len(candidates)
    if not candidates:
        metadata["subqueries"] = [query]
        metadata["coverage_units"] = []
        return [], metadata

    subqueries: list[str] = []
    decomposition = "none"
    if decompose or llm_decompose:
        subqueries, decomposition = decompose_query(
            query, use_llm=bool(llm_decompose)
        )
    if len(subqueries) < 2:
        subqueries = []
        decomposition = "none"

    if not subqueries:
        hits, inner = _search_single(
            index, query, scope, candidates,
            top_k=top_k, vector_weight=vector_weight, use_vector=use_vector,
            rerank_mode=resolved_mode, table_routing=table_routing,
            embed_fn=embed_fn, vector_k=vector_k,
            intent_query=query, rerank_top_n=rerank_top_n,
        )
        inner["subqueries"] = [query]
        inner["subquery_search_queries"] = [query]
        inner["coverage_units"] = [
            {
                "subquery": query,
                "best_chunk_id": hits[0].get("chunk_id") if hits else None,
                "best_doc_id": hits[0].get("doc_id") if hits else None,
                "best_version": hits[0].get("version") if hits else None,
                "best_source_unit": hits[0].get("source_unit") if hits else None,
                "best_score": hits[0].get("score") if hits else None,
            }
        ] if hits else []
        inner["decomposition"] = "none"
        inner["subquery_count"] = 1
        inner["elapsed_ms"] = round((time.perf_counter() - overall_started) * 1000, 1)
        return hits, inner

    per_query: list[tuple[str, str, list[dict[str, Any]], dict[str, Any]]] = []
    # 每个子查询只补原问句命中的制度领域词（不是整句），避免「只看 7.2 不知道是哪套制度」
    domain_context = _domain_context(query)
    for subquery in subqueries:
        search_query = f"{subquery} {domain_context}".strip()
        hits, inner = _search_single(
            index, search_query, scope, candidates,
            top_k=top_k, vector_weight=vector_weight, use_vector=use_vector,
            rerank_mode=resolved_mode, table_routing=table_routing,
            embed_fn=embed_fn, vector_k=vector_k,
            intent_query=subquery, rerank_top_n=rerank_top_n,
        )
        per_query.append((subquery, search_query, hits, inner))
    merged_hits, merged_meta, _ = _merge_subquery_hits(per_query, top_k=top_k)
    merged_meta["subqueries"] = list(subqueries)
    merged_meta["decomposition"] = decomposition if decomposition != "none" else "rule"
    merged_meta["decompose"] = True
    merged_meta["table_routing"] = bool(table_routing)
    merged_meta["query"] = query
    merged_meta["elapsed_ms"] = round((time.perf_counter() - overall_started) * 1000, 1)
    return merged_hits, merged_meta


def search_policy_chunks(
    query: str,
    *,
    tenant: str = "default",
    business_date: str,
    clearance: str = "内部",
    top_k: int = 5,
    index: ChunkIndex | None = None,
    vector_weight: float = _DEFAULT_VECTOR_WEIGHT,
    rerank: bool = True,
    rerank_mode: str | None = None,
    embed_fn: EmbedFn | None = None,
    decompose: bool = False,
    table_routing: bool = False,
    llm_decompose: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """制度文档检索便捷入口：只查结构化分块、按作用域过滤后的制度块。"""
    from app.rag.chunking import clearance_rank

    scope = ScopeFilter(
        tenant=tenant,
        business_date=business_date,
        clearance_rank=clearance_rank(clearance),
        doc_types=("policy",),
        chunking="structured",
    )
    return search_chunks(
        index or ChunkIndex(),
        query,
        scope,
        top_k=top_k,
        vector_weight=vector_weight,
        rerank=rerank,
        rerank_mode=rerank_mode,
        embed_fn=embed_fn,
        decompose=decompose,
        table_routing=table_routing,
        llm_decompose=llm_decompose,
    )
