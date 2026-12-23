"""结构化分块测试：条款/表格/版本定位、超长切分与制度语料规模。"""

from __future__ import annotations

from corpus.policy.specs import build_policy_docs

from app.rag.chunking import (
    chunk_contract,
    chunk_policy,
    fixed_window_contract,
    flatten_contract,
    flatten_policy,
    split_text_with_spans,
)


def contract_record(text: str | None = None, *, effective_to: str = "2026-12-31") -> dict:
    return {
        "contract_no": "CT-90001",
        "version": "V1.0",
        "doc_type": "MAIN",
        "effective_from": "2025-01-01",
        "effective_to": effective_to,
        "customer_name": "测试客户",
        "confidentiality": "内部",
        "articles": [{"no": 4, "title": "服务级别与考核", "page": 2}],
        "clauses": [
            {
                "id": "4.1",
                "clause_no": "4.1",
                "article_no": 4,
                "article_title": "服务级别与考核",
                "page": 2,
                "text": "服务级别指标按表 1 执行，统计周期为自然月。",
            },
            {
                "id": "4.2",
                "clause_no": "4.2",
                "article_no": 4,
                "article_title": "服务级别与考核",
                "page": 2,
                "text": text or "可用性 =（统计周期总分钟数 - 不可用分钟数）÷ 统计周期总分钟数 × 100%。",
            },
        ],
        "tables": [
            {
                "caption": "表 1 服务级别指标（SLA）",
                "page": 3,
                "rows": [["指标项", "目标值"], ["月度可用性", "99.50%"], ["P1 响应时限", "15 分钟"]],
            }
        ],
    }


def test_contract_chunks_keep_clause_and_table_locators():
    record = contract_record()
    chunks = chunk_contract(record)
    by_id = {chunk.chunk_id: chunk for chunk in chunks}

    clause = by_id["CT-90001:V1.0:clause:4.2"]
    assert clause.doc_type == "contract"
    assert clause.source_unit == "4.2"
    assert clause.clause_no == "4.2"
    assert clause.page == 2
    assert clause.locator["version"] == "V1.0"
    assert clause.locator["article_title"] == "服务级别与考核"
    assert clause.locator["source_unit"] == "4.2"
    assert "服务级别与考核" in clause.embed_text

    table = by_id["CT-90001:V1.0:table:0"]
    assert table.source_unit == "table:表 1 服务级别指标（SLA）"
    assert table.table_caption == "表 1 服务级别指标（SLA）"
    assert table.clause_no == "4.1"
    assert table.page == 3
    assert "月度可用性 | 99.50%" in table.text
    assert "统计周期为自然月" in table.embed_text

    flat = flatten_contract(record)
    for chunk in chunks:
        unit = flat.units[chunk.source_unit]
        assert unit[0] <= chunk.char_start < chunk.char_end <= unit[1]


def test_long_clause_splits_by_sentence_and_keeps_clause_locator():
    text = (
        "第一句说明减免申请时限为十个工作日。第二句说明减免金额按当月服务费乘以比例计算。"
        "第三句说明单次事故减免上限不超过百分之二十。第四句说明年度累计上限不超过百分之三十。"
        "第五句说明本条减免是唯一救济方式。"
    )
    chunks = chunk_contract(contract_record(text), max_chars=45)
    parts = [chunk for chunk in chunks if chunk.source_unit == "4.2"]
    assert len(parts) >= 2
    assert [chunk.chunk_id for chunk in parts] == [
        f"CT-90001:V1.0:clause:4.2:part{index}" for index in range(1, len(parts) + 1)
    ]
    assert all(chunk.clause_no == "4.2" for chunk in parts)
    assert all(chunk.locator["part_total"] == len(parts) for chunk in parts)
    assert parts[0].char_start < parts[-1].char_end
    flat = flatten_contract(contract_record(text))
    unit = flat.units["4.2"]
    assert all(unit[0] <= chunk.char_start < chunk.char_end <= unit[1] for chunk in parts)
    assert "第五句" in parts[-1].text


def test_content_hash_tracks_locator_not_only_text():
    record = contract_record()
    moved = contract_record()
    moved["clauses"][0]["page"] = 9
    base_chunk = next(c for c in chunk_contract(record) if c.source_unit == "4.1")
    moved_chunk = next(c for c in chunk_contract(moved) if c.source_unit == "4.1")
    assert base_chunk.text == moved_chunk.text
    assert base_chunk.locator["page"] != moved_chunk.locator["page"]
    assert base_chunk.content_hash != moved_chunk.content_hash


def test_split_text_with_spans_covers_tail_without_infinite_loop():
    text = "。".join(f"第{i}句内容足够长用于测试切分边界" for i in range(1, 8)) + "。"
    parts = split_text_with_spans(text, max_chars=30, overlap_sentences=1)
    assert len(parts) >= 2
    assert parts[0][1] == 0
    assert parts[-1][2] == len(text)
    starts = [part[1] for part in parts]
    assert starts == sorted(starts)
    assert len(set(starts)) == len(starts)


def test_policy_chunks_cover_sections_tables_and_version_params():
    docs = build_policy_docs()
    assert len(docs) == 64
    assert {doc.tenant for doc in docs} == {
        "default", "tenant-south", "tenant-finance", "tenant-gov"
    }
    v1, v2 = docs[0], docs[1]
    assert (v1.version, v2.version) == ("V1.0", "V2.0")
    chunks_v1 = chunk_policy(v1)
    chunks_v2 = chunk_policy(v2)
    assert len(chunks_v1) == 34  # 32 节 + 2 张表
    assert len(chunks_v2) == 34
    by_section = {chunk.source_unit: chunk for chunk in chunks_v1}
    assert "5.1" in by_section
    assert "table:表 1 数据安全审批权限表" in by_section
    assert by_section["5.1"].locator["section_title"] == "关键阈值"
    assert by_section["5.1"].locator["chapter_no"] == 5
    assert "5000 条" in by_section["5.1"].text
    v2_section = {chunk.source_unit: chunk for chunk in chunks_v2}["5.1"]
    assert "2000 条" in v2_section.text
    assert v2_section.effective_from == "2026-01-01"
    assert by_section["table:表 1 数据安全审批权限表"].effective_to == "2025-12-31"

    flat = flatten_policy(v1)
    for chunk in chunks_v1:
        unit = flat.units[chunk.source_unit]
        assert unit[0] <= chunk.char_start < chunk.char_end <= unit[1]

    total = sum(len(chunk_policy(doc)) for doc in docs)
    assert 2000 <= total <= 5000


def test_fixed_window_baseline_has_no_structured_locator():
    record = contract_record()
    chunks = fixed_window_contract(record, size=120, overlap=20)
    assert len(chunks) >= 2
    assert all(chunk.chunking == "fixed_window" for chunk in chunks)
    assert all(chunk.source_unit == "" for chunk in chunks)
    assert all(chunk.clause_no is None for chunk in chunks)
    assert chunks[0].char_start == 0
    assert chunks[-1].char_end <= len(flatten_contract(record).text)
