"""ACL-first hybrid retrieval over versioned contract clauses and tables."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from app.config import settings
from app.contracts.data_source import get_contract_enterprise_ids
from app.contracts.service import get_store, resolve_applicable
from app.contracts.store import ContractStore
from app.rag.chunk_index import ChunkIndex, ScopeFilter
from app.rag.retriever import _bm25_scores, _keyword_scores, _rrf
from app.rag.vector_index import VectorIndexUnavailable, vector_scores_for_documents
from app.security.auth import current_enterprise_tenant

_CLEARANCE = {"公开": 0, "内部": 1, "机密": 2, "绝密": 3}
_VECTOR_MIN_SCORE = 0.35
_TERM_RERANK_WEIGHT = 0.04
_QUERY_EXPANSIONS = {
    "日历日": "自然日 法定工作日",
    "在线率": "可用性 统计周期总分钟数 不可用分钟数",
    # 业务口语（「解释合同的可用性和赔付」）补合同术语，命中 SLA 指标表与赔付阶梯表
    "月度可用性": "目标值 统计周期 自然月 减免比例 表1 表2",
    "赔付": "减免 阶梯 表2 比例 当月服务费",
}
_QUERY_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]+|[a-z0-9]+", re.IGNORECASE)


def rewrite_contract_query(query: str) -> str:
    """Append contract vocabulary for common user-facing synonyms."""
    additions = [
        expansion
        for phrase, expansion in _QUERY_EXPANSIONS.items()
        if phrase in query and expansion not in query
    ]
    return " ".join([query, *additions])


def _query_terms(text: str) -> set[str]:
    terms: set[str] = set()
    for token in _QUERY_TOKEN_RE.findall(text.lower()):
        if re.fullmatch(r"[\u4e00-\u9fff]+", token):
            if len(token) == 1:
                terms.add(token)
            else:
                terms.update(token[index:index + 2] for index in range(len(token) - 1))
        else:
            terms.add(token)
    return terms


def _term_overlap(query_terms: set[str], document_text: str) -> float:
    if not query_terms:
        return 0.0
    return len(query_terms & _query_terms(document_text)) / len(query_terms)


@dataclass(frozen=True)
class ContractPrincipal:
    """Trusted backend authorization context; never construct from request fields."""

    tenant: str
    enterprise_ids: frozenset[int]
    clearance: str


def configured_demo_principal() -> ContractPrincipal | None:
    """Build the trusted retrieval principal.

    已登录的企业用户限定在自己的企业租户与「内部」密级内；平台角色/lite 模式才使用
    环境变量里的演示主体。两者都只由服务端会话或配置构造，不从请求参数取。
    """
    tenant = current_enterprise_tenant()
    if tenant:
        try:
            enterprise_id = int(tenant)
        except ValueError:
            return None
        return ContractPrincipal(
            tenant=tenant,
            enterprise_ids=frozenset({enterprise_id}),
            clearance="内部",
        )
    raw_ids = settings.contract_demo_enterprise_ids.strip()
    if not raw_ids:
        return None
    try:
        enterprise_ids = frozenset(int(value.strip()) for value in raw_ids.split(",") if value.strip())
    except ValueError as exc:
        raise ValueError("SENTINEL_CONTRACT_DEMO_ENTERPRISE_IDS must be comma-separated integers") from exc
    if not enterprise_ids:
        return None
    if settings.contract_demo_clearance not in _CLEARANCE:
        raise ValueError("SENTINEL_CONTRACT_DEMO_CLEARANCE is not a supported confidentiality level")
    if not settings.contract_demo_tenant.strip():
        raise ValueError("SENTINEL_CONTRACT_DEMO_TENANT must not be empty")
    return ContractPrincipal(
        tenant=settings.contract_demo_tenant,
        enterprise_ids=enterprise_ids,
        clearance=settings.contract_demo_clearance,
    )


def _result(status: str, message: str, **extra: Any) -> dict[str, Any]:
    return {
        "status": status,
        "message": message,
        "hits": [],
        "citations": [],
        "metadata": {},
        **extra,
    }


def _authorized_documents(
    documents: list[dict[str, Any]],
    principal: ContractPrincipal,
    *,
    snapshot_path: str | Path | None,
) -> list[dict[str, Any]]:
    clearance = _CLEARANCE.get(principal.clearance)
    if clearance is None or not principal.tenant.strip() or not principal.enterprise_ids:
        return []

    missing_owner = [
        document["contract_no"]
        for document in documents
        if document.get("customer_id") is None
    ]
    snapshot_owners = get_contract_enterprise_ids(
        missing_owner,
        snapshot_path=snapshot_path,
    )
    authorized = []
    for document in documents:
        if document.get("tenant") != principal.tenant:
            continue
        required_clearance = _CLEARANCE.get(document.get("confidentiality", ""))
        if required_clearance is None or required_clearance > clearance:
            continue
        owner = document.get("customer_id")
        if owner is None:
            owner = snapshot_owners.get(document["contract_no"])
        if not isinstance(owner, (int, str)):
            continue
        try:
            enterprise_id = int(owner)
        except (TypeError, ValueError):
            continue
        if enterprise_id in principal.enterprise_ids:
            authorized.append(document)
    return authorized


def _vector_scores_with_persistent_index(
    query: str,
    candidates: list[dict[str, Any]],
    principal: ContractPrincipal,
    business_date: str,
    metadata: dict[str, Any],
    *,
    embed_fn=None,
) -> list[float]:
    """优先用块级 sqlite-vec 索引取候选条款向量分；索引缺失或不完整时现场编码回退。"""
    if embed_fn is None:
        index = ChunkIndex()
        if index.exists():
            clearance = _CLEARANCE.get(principal.clearance)
            if clearance is not None:
                scope = ScopeFilter(
                    tenant=principal.tenant,
                    business_date=business_date,
                    clearance_rank=clearance,
                    doc_types=("contract",),
                    chunking="structured",
                )
                try:
                    scores = index.scores_for_chunk_ids(
                        query, [item["id"] for item in candidates], scope
                    )
                except VectorIndexUnavailable as exc:
                    metadata["vector_fallback_reason"] = str(exc)[:160]
                else:
                    metadata["vector_source"] = "chunk_index"
                    metadata["vector_backend"] = index.backend
                    return [float(scores[item["id"]]) for item in candidates]
    metadata["vector_source"] = "dynamic_fallback"
    return vector_scores_for_documents(query, candidates, embed_fn=embed_fn)


def _clause_documents(
    store: ContractStore,
    document: dict[str, Any],
    version: dict[str, Any],
    *,
    authority_order: int,
    governing: bool,
) -> list[dict[str, Any]]:
    clauses = store.list_clauses(version["version_id"])
    clauses_by_no = {clause["clause_no"]: clause for clause in clauses}
    prefix = f"{document['contract_no']}:{version['version']}"
    results: list[dict[str, Any]] = []

    for clause in clauses:
        article = f"第{clause['article_no']}条 {clause['article_title']}".strip()
        results.append(
            {
                "id": f"{prefix}:clause:{clause['clause_no']}",
                "title": f"{document['contract_no']} {version['version']} {article} {clause['clause_no']}",
                "body": clause["text"],
                "keywords": [document["contract_no"], clause["clause_no"], clause["article_title"]],
                "citation": {
                    "contract_no": document["contract_no"],
                    "customer_name": document["customer_name"],
                    "version": version["version"],
                    "effective_from": version["effective_from"],
                    "effective_to": version["effective_to"],
                    "version_type": version["doc_type"],
                    "authority_order": authority_order,
                    "governing_version": governing,
                    "article_no": clause["article_no"],
                    "article_title": clause["article_title"],
                    "clause_no": clause["clause_no"],
                    "page": clause["page"],
                    "text": clause["text"],
                    "parent_context": article,
                    "source_type": "clause",
                },
            }
        )

    for index, table in enumerate(version.get("tables") or []):
        rows = table.get("rows") or []
        table_text = "\n".join(" | ".join(str(cell) for cell in row) for row in rows)
        if not table_text:
            continue
        parent_no = table.get("clause_no")
        parent = clauses_by_no.get(parent_no)
        parent_context = parent["text"] if parent else ""
        caption = table.get("caption") or f"表格 {index + 1}"
        body = "\n".join(part for part in (parent_context, caption, table_text) if part)
        results.append(
            {
                "id": f"{prefix}:table:{index}",
                "title": f"{document['contract_no']} {version['version']} {caption}",
                "body": body,
                "keywords": [document["contract_no"], caption, parent_no or ""],
                "citation": {
                    "contract_no": document["contract_no"],
                    "customer_name": document["customer_name"],
                    "version": version["version"],
                    "effective_from": version["effective_from"],
                    "effective_to": version["effective_to"],
                    "version_type": version["doc_type"],
                    "authority_order": authority_order,
                    "governing_version": governing,
                    "article_no": table.get("article_no"),
                    "article_title": table.get("article_title", ""),
                    "clause_no": parent_no,
                    "page": table.get("page", 0),
                    "text": table_text,
                    "parent_context": parent_context,
                    "table_caption": caption,
                    "source_type": "table",
                },
            }
        )
    return results


def search_contract_clauses(
    query: str,
    business_date: str,
    principal: ContractPrincipal,
    *,
    contract_no: str | None = None,
    top_n: int = 5,
    store: ContractStore | None = None,
    snapshot_path: str | Path | None = None,
    embed_fn=None,
    use_vector: bool = True,
    expand_query: bool = True,
) -> dict[str, Any]:
    """Search only authorized, date-applicable contract content and return source citations."""
    if not query.strip():
        raise ValueError("query must not be empty")
    if top_n < 1:
        raise ValueError("top_n must be positive")
    started = time.perf_counter()
    try:
        day = date.fromisoformat(business_date).isoformat()
    except ValueError as exc:
        raise ValueError("business_date must be an ISO date (YYYY-MM-DD)") from exc

    retrieval_query = rewrite_contract_query(query) if expand_query else query
    store = store or get_store()
    documents = store.list_documents(
        q=contract_no or "",
        tenant=principal.tenant,
        limit=10_000,
    )
    if contract_no:
        documents = [doc for doc in documents if doc["contract_no"] == contract_no]
        if not documents:
            return _result(
                "ACCESS_DENIED",
                "无权访问该合同，或合同不存在。",
                refusal=True,
            )

    authorized = _authorized_documents(
        documents,
        principal,
        snapshot_path=snapshot_path,
    )
    if contract_no and not authorized:
        return _result("ACCESS_DENIED", "无权访问该合同，或合同不存在。", refusal=True)
    if not authorized:
        return _result("NO_ACCESSIBLE_CONTRACTS", "当前权限范围内没有可检索的合同。", refusal=True)

    applicable: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    conflicts: list[dict[str, Any]] = []
    missing_versions: list[str] = []
    for document in authorized:
        resolution = resolve_applicable(document["contract_no"], day, store=store)
        if resolution["status"] == "AMBIGUOUS":
            conflicts.append(
                {
                    "contract_no": document["contract_no"],
                    "business_date": day,
                    "candidates": [
                        {
                            "version": item["version"],
                            "effective_from": item["effective_from"],
                            "effective_to": item["effective_to"],
                        }
                        for item in resolution["candidates"]
                    ],
                }
            )
        elif resolution["status"] == "MISSING":
            missing_versions.append(document["contract_no"])
        else:
            applicable.append((document, resolution["applicable"]))

    if contract_no and conflicts:
        return _result(
            "VERSION_CONFLICT",
            "业务日期存在多个同日生效版本，请先确认适用版本。",
            conflicts=conflicts,
            refusal=True,
        )
    if contract_no and not applicable:
        return _result(
            "VERSION_NOT_APPLICABLE",
            "业务日期不在该合同任何已解析版本的有效期内。",
            refusal=True,
        )

    candidates = [
        candidate
        for document, versions in applicable
        for index, version in enumerate(versions)
        for candidate in _clause_documents(
            store,
            document,
            version,
            authority_order=index,
            governing=index == len(versions) - 1,
        )
    ]
    metadata: dict[str, Any] = {
        "bm25": True,
        "keyword": True,
        "vector": False,
        "query_rewritten": retrieval_query != query,
        "term_rerank_weight": _TERM_RERANK_WEIGHT,
        "temporal_version_boost": False,
        "vector_reason": "",
        "candidate_count": len(candidates),
        "applicable_contract_count": len(applicable),
        "applicable_versions": [
            {
                "contract_no": document["contract_no"],
                "version": version["version"],
                "version_type": version["doc_type"],
                "effective_from": version["effective_from"],
                "effective_to": version["effective_to"],
                "governing": index == len(versions) - 1,
            }
            for document, versions in applicable
            for index, version in enumerate(versions)
        ],
        "missing_version_contracts": missing_versions,
        "version_conflicts": conflicts,
    }
    if not candidates:
        status = "VERSION_CONFLICT" if conflicts else "NO_APPLICABLE_VERSION"
        message = (
            "可访问合同存在版本冲突，需先确认适用版本。"
            if conflicts
            else "当前权限范围内没有适用于该业务日期的已解析合同版本。"
        )
        metadata["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
        return _result(status, message, metadata=metadata, conflicts=conflicts, refusal=True)

    texts = [f"{item['title']} {item['body']}" for item in candidates]
    keywords = [item["keywords"] for item in candidates]
    bm25 = _bm25_scores(retrieval_query, texts)
    keyword = _keyword_scores(retrieval_query, texts, keywords)

    def ranking(scores: list[float], minimum: float = 0.0) -> list[int]:
        return sorted(
            (index for index, score in enumerate(scores) if score > minimum),
            key=lambda index: scores[index],
            reverse=True,
        )

    rankings = [ranking(bm25), ranking(keyword)]
    weights = [1.0, 1.0]
    if use_vector:
        try:
            vector = _vector_scores_with_persistent_index(
                retrieval_query,
                candidates,
                principal,
                day,
                metadata,
                embed_fn=embed_fn,
            )
        except VectorIndexUnavailable as exc:
            metadata["vector_reason"] = str(exc)[:240]
        else:
            vector_ranking = ranking(vector, _VECTOR_MIN_SCORE)
            if vector_ranking:
                rankings.append(vector_ranking)
                weights.append(settings.vector_rrf_weight)
                metadata["vector"] = True
                metadata["vector_weight"] = settings.vector_rrf_weight
            else:
                metadata["vector_reason"] = "no vectors exceeded the relevance threshold"
    else:
        metadata["vector_reason"] = "vector retrieval disabled"

    query_terms = _query_terms(retrieval_query)
    fused = {
        index: score + _TERM_RERANK_WEIGHT * _term_overlap(query_terms, texts[index])
        for index, score in _rrf(rankings, weights).items()
    }
    if not fused:
        return _result(
            "NO_HITS",
            "未检索到适用条款依据，不能据此作答。",
            metadata={**metadata, "channel_count": len(rankings)},
            refusal=True,
        )

    # 相关度优先，补充协议只在同分时靠后生效优先：否则主合同的指标表与赔付条款
    # （分数明显更高）会被补充协议的通则性条款挤出 top_n，答案只剩泛泛条文。
    ordered = sorted(
        fused,
        key=lambda index: (
            fused[index],
            bool(candidates[index]["citation"]["governing_version"]),
        ),
        reverse=True,
    )[:top_n]
    hits = [
        {
            **candidates[index]["citation"],
            "score": round(fused[index], 6),
        }
        for index in ordered
    ]
    return {
        "status": "OK",
        "message": (
            "检索结果仅为合同原文依据；后生效补充协议优先于主合同，"
            "答复应引用合同、版本、条款/表格、页码与原文。"
        ),
        "hits": hits,
        "citations": hits,
        "metadata": {
            **metadata,
            "channel_count": len(rankings),
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
        },
        "refusal": False,
    }
