"""块级索引测试：sqlite-vec 增量同步、作用域下推、numpy 回退与混合检索。"""

from __future__ import annotations

from dataclasses import replace

import pytest
from corpus.policy.specs import PolicyChapter, PolicyDoc, PolicySection

from app.rag.chunk_index import ChunkIndex, ChunkIndexUnavailable, ScopeFilter
from app.rag.chunk_retriever import search_chunks
from app.rag.chunking import Chunk, _chunk_hash, chunk_policy
from app.rag.sqlite_vec_support import sqlite_vec_available

requires_sqlite_vec = pytest.mark.skipif(
    not sqlite_vec_available(), reason="sqlite-vec 扩展不可用"
)


def fake_embed(texts):
    vectors = []
    for text in texts:
        if "阈值" in text or "不超过" in text:
            vectors.append([1.0, 0.0, 0.0])
        elif "留存" in text:
            vectors.append([0.0, 1.0, 0.0])
        elif "回滚" in text or "故障" in text:
            vectors.append([0.0, 0.0, 1.0])
        else:
            vectors.append([0.3, 0.3, 0.3])
    return vectors


def doc(policy_id: str, version: str, tenant: str, confidentiality: str,
        effective_from: str, effective_to: str, limit: str) -> PolicyDoc:
    sections = (
        PolicySection("5.1", "关键阈值", (f"常规数据导出单次阈值不超过 {limit}，由数据安全官审批。",)),
        PolicySection("5.2", "双人复核", ("重大回滚须在 30 分钟内完成。",)),
        PolicySection("5.4", "记录留存", ("导出审批单与操作日志至少留存 365 个自然日。",)),
    )
    chapter = PolicyChapter(no=5, title="执行与操作", sections=sections)
    return PolicyDoc(
        policy_id=policy_id, policy_no=f"ZD-{policy_id}", title="《数据安全管理办法》",
        version=version, effective_from=effective_from, effective_to=effective_to,
        tenant=tenant, confidentiality=confidentiality, org_code="HD", org_name="华东",
        dept="数据治理部", chapters=(chapter,),
    )


def sample_chunks() -> list[Chunk]:
    chunks = []
    chunks.extend(chunk_policy(doc("POL-A", "V1.0", "a", "内部", "2025-01-01", "2025-12-31", "5000 条")))
    chunks.extend(chunk_policy(doc("POL-A", "V2.0", "a", "内部", "2026-01-01", "2028-12-31", "2000 条")))
    chunks.extend(chunk_policy(doc("POL-B", "V2.0", "b", "内部", "2026-01-01", "2028-12-31", "3000 条")))
    chunks.extend(chunk_policy(doc("POL-C", "V2.0", "a", "机密", "2026-01-01", "2028-12-31", "1000 条")))
    return chunks


def scope(**overrides) -> ScopeFilter:
    defaults = {
        "tenant": "a", "business_date": "2026-06-01", "clearance_rank": 1,
        "doc_types": ("policy",), "chunking": "structured",
    }
    defaults.update(overrides)
    return ScopeFilter(**defaults)


@requires_sqlite_vec
def test_sqlite_sync_is_incremental_and_prunes(tmp_path):
    chunks = sample_chunks()
    index = ChunkIndex(tmp_path / "chunks.sqlite")
    assert index.backend == "sqlite_vec"
    first = index.sync(chunks, embed_fn=fake_embed)
    assert first["added"] == len(chunks) and first["embedded"] == len(chunks)

    second = index.sync(chunks, embed_fn=fake_embed)
    assert second["embedded"] == 0 and second["unchanged"] == len(chunks)
    assert second["added"] == second["updated"] == second["removed"] == 0

    updated_chunk = replace(
        chunks[3], text="常规数据导出单次阈值不超过 800 条。", embed_text="阈值 800 条",
        content_hash="changed-hash",
    )
    added_chunk = replace(
        chunks[4], chunk_id="POL-NEW:V2.0:section:9.9", doc_id="POL-NEW",
        text="故障回滚预案。", embed_text="故障回滚预案", content_hash="new-hash",
    )
    remaining = [*chunks[:3], updated_chunk, *chunks[4:-1], added_chunk]
    third = index.sync(remaining, embed_fn=fake_embed)
    assert third["updated"] == 1
    assert third["added"] == 1
    assert third["removed"] == 1
    assert third["embedded"] == 2
    ids = {item["chunk_id"] for item in index.list_chunks(scope())}
    assert "POL-A:V2.0:section:5.1" in ids
    assert chunks[-1].chunk_id not in ids
    hits = index.search_vector("阈值 800", scope(), top_k=1, embed_fn=fake_embed)
    assert hits[0]["text"].startswith("常规数据导出单次阈值不超过 800 条")


@requires_sqlite_vec
def test_scope_filter_is_pushed_down_in_vector_and_candidate_queries(tmp_path):
    index = ChunkIndex(tmp_path / "chunks.sqlite")
    index.sync(sample_chunks(), embed_fn=fake_embed)

    # 租户隔离
    tenant_b = index.search_vector("阈值", scope(tenant="b"), top_k=10, embed_fn=fake_embed)
    assert tenant_b and all(hit["tenant"] == "b" for hit in tenant_b)
    # 密级上限：内部用户看不到机密块
    internal = index.search_vector("阈值", scope(), top_k=10, embed_fn=fake_embed)
    assert internal and all(hit["doc_id"] != "POL-C" for hit in internal)
    secret = index.search_vector(
        "阈值", scope(clearance_rank=2), top_k=10, embed_fn=fake_embed
    )
    assert any(hit["doc_id"] == "POL-C" for hit in secret)
    # 生效日期选择版本：旧日期只能看到 V1
    old = index.search_vector(
        "阈值", scope(business_date="2025-06-01"), top_k=10, embed_fn=fake_embed
    )
    assert old and all(hit["version"] == "V1.0" for hit in old)
    assert all(item["version"] == "V1.0" for item in index.list_chunks(scope(business_date="2025-06-01")))


def test_numpy_fallback_matches_sqlite_scores(tmp_path):
    chunks = sample_chunks()
    numpy_index = ChunkIndex(tmp_path / "chunks.npz")
    assert numpy_index.backend == "numpy"
    first = numpy_index.sync(chunks, embed_fn=fake_embed)
    assert first["added"] == len(chunks)
    second = numpy_index.sync(chunks, embed_fn=fake_embed)
    assert second["embedded"] == 0 and second["unchanged"] == len(chunks)

    numpy_hits = numpy_index.search_vector(
        "留存", scope(), top_k=3, embed_fn=fake_embed
    )
    assert numpy_hits[0]["source_unit"] == "5.4"
    assert all(hit["tenant"] == "a" and hit["doc_id"] != "POL-C" for hit in numpy_hits)

    if sqlite_vec_available():
        sqlite_index = ChunkIndex(tmp_path / "chunks.sqlite")
        sqlite_index.sync(chunks, embed_fn=fake_embed)
        sqlite_hits = sqlite_index.search_vector(
            "留存", scope(), top_k=3, embed_fn=fake_embed
        )
        assert [hit["chunk_id"] for hit in numpy_hits] == [
            hit["chunk_id"] for hit in sqlite_hits
        ]
        assert [hit["vector_score"] for hit in numpy_hits] == pytest.approx(
            [hit["vector_score"] for hit in sqlite_hits]
        )

        # 强制 numpy 回退：路径虽为 .sqlite，后端仍落到同名 .npz
        fallback = ChunkIndex(tmp_path / "fallback.sqlite", backend="numpy")
        assert fallback.backend == "numpy"
        assert fallback.path.suffix == ".npz"


@requires_sqlite_vec
def test_hybrid_search_respects_vector_weight_and_lexical_rerank(tmp_path):
    index = ChunkIndex(tmp_path / "chunks.sqlite")
    index.sync(sample_chunks(), embed_fn=fake_embed)
    current = scope()

    sparse_hits, sparse_meta = search_chunks(
        index, "留存多少天", current, top_k=3, vector_weight=0.0, embed_fn=fake_embed
    )
    assert sparse_meta["vector"] is False
    assert sparse_meta["channel_count"] == 2
    assert sparse_hits[0]["source_unit"] == "5.4"

    hybrid_hits, hybrid_meta = search_chunks(
        index, "留存多少天", current, top_k=3, vector_weight=0.3, embed_fn=fake_embed
    )
    assert hybrid_meta["vector"] is True
    assert hybrid_meta["channel_count"] == 3
    assert hybrid_hits[0]["source_unit"] == "5.4"

    rerank_hits, rerank_meta = search_chunks(
        index, "留存多少天", current, top_k=3, vector_weight=0.3, rerank=True,
        embed_fn=fake_embed,
    )
    assert rerank_meta["rerank"] is True
    assert rerank_hits[0]["source_unit"] == "5.4"


@requires_sqlite_vec
def test_sync_refreshes_locator_after_text_and_locator_change(tmp_path):
    """正文/定位变了都要真正更新索引；不能用旧 locator 的缓存行。"""
    chunks = sample_chunks()
    index = ChunkIndex(tmp_path / "locator_refresh.sqlite")
    index.sync(chunks, embed_fn=fake_embed)
    original = next(
        chunk for chunk in chunks
        if chunk.tenant == "a" and chunk.version == "V2.0" and chunk.source_unit == "5.1"
    )
    new_locator = {**original.locator, "section_no": "5.9", "section_title": "修订后的章节标题"}
    new_text = original.text + "（修订）"
    new_start, new_end = original.char_start + 1, original.char_end + 1
    updated = replace(
        original,
        text=new_text,
        embed_text=new_text,
        locator=new_locator,
        char_start=new_start,
        char_end=new_end,
        content_hash=_chunk_hash(new_text, new_locator, new_start, new_end),
    )
    changed = [updated if chunk.chunk_id == original.chunk_id else chunk for chunk in chunks]
    stats = index.sync(changed, embed_fn=fake_embed)
    assert stats["updated"] == 1 and stats["embedded"] == 1
    row = next(chunk for chunk in chunks if chunk.chunk_id == original.chunk_id)
    assert updated.text != row.text
    rows = {item["chunk_id"]: item for item in index.list_chunks(scope())}
    refreshed = rows[original.chunk_id]
    assert refreshed["text"] == new_text
    assert refreshed["locator"]["section_no"] == "5.9"
    assert refreshed["locator"]["section_title"] == "修订后的章节标题"
    assert refreshed["char_start"] == new_start and refreshed["char_end"] == new_end
    # 向量返回的 meta 同样不能是旧 locator
    hit = index.search_vector("阈值 修订", scope(), top_k=3, embed_fn=fake_embed)[0]
    assert hit["locator"]["section_no"] == "5.9"


def test_missing_index_raises_unavailable(tmp_path):
    index = ChunkIndex(tmp_path / "missing.npz")
    with pytest.raises(ChunkIndexUnavailable):
        index.list_chunks(scope())
    with pytest.raises(ChunkIndexUnavailable):
        index.search_vector("阈值", scope(), embed_fn=fake_embed)
