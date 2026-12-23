"""ACL, version selection, hybrid ranking, and citations for contract retrieval."""

from __future__ import annotations

import sqlite3

import pytest

from app.contracts.retrieval import ContractPrincipal, search_contract_clauses
from app.contracts.store import ContractStore


@pytest.fixture
def store(tmp_path):
    value = ContractStore(tmp_path / "contracts.sqlite")
    yield value
    value.close()


def snapshot(path, owners: dict[str, int]) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "CREATE TABLE service_contract (contract_no TEXT, enterprise_id INTEGER)"
        )
        connection.executemany(
            "INSERT INTO service_contract VALUES (?, ?)", owners.items()
        )
        connection.commit()
    finally:
        connection.close()


def add_contract(
    store: ContractStore,
    contract_no: str,
    *,
    tenant: str = "tenant-a",
    customer_id: int | None = None,
    confidentiality: str = "内部",
    versions: tuple[dict, ...] | None = None,
) -> list[str]:
    document = store.upsert_document(
        contract_no,
        customer_name="合成客户",
        customer_id=str(customer_id) if customer_id is not None else None,
        tenant=tenant,
        confidentiality=confidentiality,
    )
    version_ids = []
    for version in versions or (
        {
            "version": "V1.0",
            "effective_from": "2025-01-01",
            "effective_to": "2027-12-31",
            "text": "月度可用性目标为 99.50%，服务级别按本条执行。",
        },
    ):
        added = store.add_version(
            document["document_id"],
            version=version["version"],
            doc_type=version.get("doc_type", "MAIN"),
            effective_from=version["effective_from"],
            effective_to=version["effective_to"],
            page_count=4,
            source_path=f"{contract_no}-{version['version']}.pdf",
            source_name=f"{contract_no}.pdf",
            sha256=f"{contract_no}-{version['version']}",
            clauses=[
                {
                    "clause_no": "4.1",
                    "article_no": 4,
                    "article_title": "服务级别与考核",
                    "text": version["text"],
                    "page": 2,
                }
            ],
            tables=[
                {
                    "caption": "表 1 服务级别指标（SLA）",
                    "page": 3,
                    "rows": [["指标项", "目标值"], ["月度可用性", "99.50%"]],
                    "article_no": 4,
                    "article_title": "服务级别与考核",
                    "clause_no": "4.1",
                }
            ],
        )
        version_ids.append(added["version_id"])
    return version_ids


def principal(*, enterprises=(101,), clearance="内部", tenant="tenant-a"):
    return ContractPrincipal(
        tenant=tenant,
        enterprise_ids=frozenset(enterprises),
        clearance=clearance,
    )


def test_search_returns_exact_clause_and_atomic_table_citations(store, tmp_path):
    add_contract(
        store,
        "CT-00001",
        customer_id=101,
        versions=(
            {
                "version": "V1.0",
                "effective_from": "2024-01-01",
                "effective_to": "2025-12-31",
                "text": "旧版本可用性目标为 99.00%。",
            },
            {
                "version": "V2.0",
                "effective_from": "2026-01-01",
                "effective_to": "2027-12-31",
                "text": "月度可用性目标为 99.50%，服务级别按本条执行。",
            },
        ),
    )

    result = search_contract_clauses(
        "月度可用性 99.50% SLA",
        "2026-03-01",
        principal(),
        contract_no="CT-00001",
        store=store,
        snapshot_path=tmp_path / "unused.db",
        use_vector=False,
    )

    assert result["status"] == "OK"
    clause = next(hit for hit in result["hits"] if hit["source_type"] == "clause")
    assert (clause["contract_no"], clause["version"], clause["clause_no"], clause["page"]) == (
        "CT-00001",
        "V2.0",
        "4.1",
        2,
    )
    table = next(hit for hit in result["hits"] if hit["source_type"] == "table")
    assert "指标项 | 目标值" in table["text"]
    assert table["parent_context"].startswith("月度可用性")
    assert (table["clause_no"], table["page"], table["table_caption"]) == (
        "4.1",
        3,
        "表 1 服务级别指标（SLA）",
    )


def test_acl_filters_tenant_customer_and_confidentiality_before_clause_read(store, tmp_path, monkeypatch):
    allowed = add_contract(store, "CT-00001", tenant="tenant-a")
    add_contract(store, "CT-00002", tenant="tenant-a")
    add_contract(store, "CT-00003", tenant="tenant-a", confidentiality="机密")
    add_contract(store, "CT-00004", tenant="tenant-b")
    snapshot(tmp_path / "snapshot.db", {
        "CT-00001": 101,
        "CT-00002": 202,
        "CT-00003": 101,
        "CT-00004": 101,
    })
    read_versions = []
    original = store.list_clauses

    def track(version_id):
        read_versions.append(version_id)
        return original(version_id)

    monkeypatch.setattr(store, "list_clauses", track)
    result = search_contract_clauses(
        "月度可用性 99.50%",
        "2026-03-01",
        principal(),
        store=store,
        snapshot_path=tmp_path / "snapshot.db",
        use_vector=False,
    )

    assert result["status"] == "OK"
    assert {hit["contract_no"] for hit in result["hits"]} == {"CT-00001"}
    assert read_versions == allowed


def test_conflicting_applicable_versions_return_clarification_without_clause_reads(
    store, tmp_path, monkeypatch
):
    version_ids = add_contract(
        store,
        "CT-00001",
        customer_id=101,
        versions=(
            {
                "version": "V1.0",
                "effective_from": "2026-01-01",
                "effective_to": "2027-12-31",
                "text": "旧版本减免比例为 5%。",
            },
            {
                "version": "V2.0",
                "effective_from": "2026-01-01",
                "effective_to": "2027-12-31",
                "text": "新版本减免比例为 8%。",
            },
        ),
    )
    monkeypatch.setattr(
        store,
        "list_clauses",
        lambda version_id: pytest.fail("conflicted versions must not be retrieved"),
    )

    result = search_contract_clauses(
        "减免比例",
        "2026-06-01",
        principal(),
        contract_no="CT-00001",
        store=store,
        snapshot_path=tmp_path / "unused.db",
    )

    assert result["status"] == "VERSION_CONFLICT"
    assert result["refusal"] is True
    assert {item["version"] for item in result["conflicts"][0]["candidates"]} == {"V1.0", "V2.0"}
    assert len(version_ids) == 2


def test_supplement_and_base_are_returned_with_precedence_metadata(store, tmp_path):
    add_contract(
        store,
        "CT-00001",
        customer_id=101,
        versions=(
            {
                "version": "V1.0",
                "doc_type": "MAIN",
                "effective_from": "2025-01-01",
                "effective_to": "2027-12-31",
                "text": "主合同表 1 的月度可用性目标为 99.50%。",
            },
            {
                "version": "V2.0",
                "doc_type": "SUPPLEMENT",
                "effective_from": "2026-01-01",
                "effective_to": "2027-12-31",
                "text": "将主合同表 1 中月度可用性目标值由 99.50% 调整为 99.90%。",
            },
        ),
    )

    result = search_contract_clauses(
        "月度可用性目标值调整为 99.90%",
        "2026-06-01",
        principal(),
        contract_no="CT-00001",
        store=store,
        snapshot_path=tmp_path / "unused.db",
        use_vector=False,
    )

    assert result["status"] == "OK"
    assert result["hits"][0]["version"] == "V2.0"
    assert result["hits"][0]["version_type"] == "SUPPLEMENT"
    assert result["hits"][0]["governing_version"] is True
    assert {(item["version"], item["governing"]) for item in result["metadata"]["applicable_versions"]} == {
        ("V1.0", False),
        ("V2.0", True),
    }


def test_unmapped_customer_and_no_match_fail_closed(store, tmp_path):
    add_contract(store, "CT-00001", customer_id=101)
    add_contract(store, "CT-00002")
    snapshot(tmp_path / "snapshot.db", {})

    denied = search_contract_clauses(
        "月度可用性",
        "2026-03-01",
        principal(),
        contract_no="CT-00002",
        store=store,
        snapshot_path=tmp_path / "snapshot.db",
    )
    no_hit = search_contract_clauses(
        "unrelated query xyz",
        "2026-03-01",
        principal(),
        contract_no="CT-00001",
        store=store,
        snapshot_path=tmp_path / "snapshot.db",
        use_vector=False,
    )

    assert denied["status"] == "ACCESS_DENIED"
    assert denied["hits"] == []
    assert no_hit["status"] == "NO_HITS"
    assert no_hit["refusal"] is True


def test_vector_channel_can_retrieve_semantic_only_match(store, tmp_path):
    add_contract(
        store,
        "CT-00001",
        customer_id=101,
        versions=(
            {
                "version": "V1.0",
                "effective_from": "2025-01-01",
                "effective_to": "2027-12-31",
                "text": "语义目标条款，不含查询词。",
            },
        ),
    )

    def fake_embed(texts: list[str]) -> list[list[float]]:
        return [
            [1.0, 0.0] if text == "semantic query" or "语义目标条款" in text else [0.0, 1.0]
            for text in texts
        ]

    result = search_contract_clauses(
        "semantic query",
        "2026-03-01",
        principal(),
        contract_no="CT-00001",
        store=store,
        snapshot_path=tmp_path / "unused.db",
        embed_fn=fake_embed,
    )

    assert result["status"] == "OK"
    assert result["metadata"]["vector"] is True
    assert result["metadata"]["channel_count"] == 3
    assert result["hits"][0]["text"] == "语义目标条款，不含查询词。"


def test_synonym_expansion_reranks_date_and_availability_clauses(store, tmp_path):
    document = store.upsert_document(
        "CT-00001",
        customer_name="合成客户",
        customer_id="101",
        tenant="tenant-a",
        confidentiality="内部",
    )
    store.add_version(
        document["document_id"],
        version="V1.0",
        doc_type="MAIN",
        effective_from="2025-01-01",
        effective_to="2027-12-31",
        page_count=3,
        source_path="CT-00001.pdf",
        source_name="CT-00001.pdf",
        sha256="synthetic-query-rewrite",
        clauses=[
            {
                "clause_no": "1.1",
                "article_no": 1,
                "article_title": "定义与解释",
                "text": "本合同中服务指乙方依据约定提供的技术支持。",
                "page": 1,
            },
            {
                "clause_no": "1.3",
                "article_no": 1,
                "article_title": "定义与解释",
                "text": "工作日指法定工作日；自然日指日历日。",
                "page": 1,
            },
            {
                "clause_no": "4.1",
                "article_no": 4,
                "article_title": "服务级别与考核",
                "text": "服务级别指标按表 1 执行，统计周期为自然月。",
                "page": 2,
            },
            {
                "clause_no": "4.2",
                "article_no": 4,
                "article_title": "服务级别与考核",
                "text": "可用性 =（统计周期总分钟数 - 不可用分钟数）÷ 统计周期总分钟数 × 100%。",
                "page": 2,
            },
            {
                "clause_no": "5.1",
                "article_no": 5,
                "article_title": "服务费用与结算",
                "text": "本合同服务费总额按年度均摊，甲方依约支付。",
                "page": 3,
            },
        ],
    )

    date_result = search_contract_clauses(
        "合同里的工作日和日历日分别指什么？",
        "2026-03-01",
        principal(),
        contract_no="CT-00001",
        store=store,
        snapshot_path=tmp_path / "unused.db",
        use_vector=False,
    )
    availability_result = search_contract_clauses(
        "月度在线率采用什么口径计算？",
        "2026-03-01",
        principal(),
        contract_no="CT-00001",
        store=store,
        snapshot_path=tmp_path / "unused.db",
        use_vector=False,
    )

    assert date_result["metadata"]["query_rewritten"] is True
    assert availability_result["metadata"]["query_rewritten"] is True
    assert any(hit["clause_no"] == "1.3" for hit in date_result["hits"])
    assert any(hit["clause_no"] == "4.2" for hit in availability_result["hits"])


def test_relevance_outranks_governing_boilerplate(store, tmp_path):
    """主合同的指标表与赔付条款不能被补充协议通则压出 top_n。"""
    document = store.upsert_document(
        "CT-00011",
        customer_name="合成客户",
        customer_id="101",
        tenant="tenant-a",
        confidentiality="内部",
    )
    store.add_version(
        document["document_id"],
        version="V1.0",
        doc_type="MAIN",
        effective_from="2025-08-05",
        effective_to="2026-08-05",
        page_count=5,
        source_path="CT-00011-V1.0.pdf",
        source_name="CT-00011.pdf",
        sha256="sha-main",
        clauses=[
            {
                "clause_no": "4.1",
                "article_no": 4,
                "article_title": "服务级别与考核",
                "text": "服务级别指标按表 1 执行，统计周期为自然月。",
                "page": 3,
            },
            {
                "clause_no": "6.1",
                "article_no": 6,
                "article_title": "赔付与减免",
                "text": "当月可用性未达到表 1 目标值的，甲方有权按表 2 申请服务费减免。",
                "page": 4,
            },
        ],
        tables=[
            {
                "caption": "表 1 服务级别指标（SLA）",
                "page": 3,
                "rows": [["指标项", "目标值"], ["月度可用性", "99.50%"]],
                "article_no": 4,
                "article_title": "服务级别与考核",
                "clause_no": "4.1",
            }
        ],
    )
    store.add_version(
        document["document_id"],
        version="V2.0",
        doc_type="SUPPLEMENT",
        effective_from="2026-06-01",
        effective_to="2026-08-05",
        page_count=2,
        source_path="CT-00011-V2.0.pdf",
        source_name="CT-00011-V2.0.pdf",
        sha256="sha-supplement",
        clauses=[
            {
                "clause_no": "1.1",
                "article_no": 1,
                "article_title": "变更内容",
                "text": "将主合同第 6.2 条单次事故减免上限由 20% 调整为 25%。",
                "page": 2,
            },
            {
                "clause_no": "4.2",
                "article_no": 4,
                "article_title": "其他",
                "text": "本补充协议一式两份，双方各执一份，自双方签署之日起生效。",
                "page": 2,
            },
        ],
    )

    result = search_contract_clauses(
        "解释所选合同的月度可用性和赔付条款",
        "2026-07-01",
        principal(),
        contract_no="CT-00011",
        store=store,
        snapshot_path=tmp_path / "unused.db",
        use_vector=False,
    )

    assert result["status"] == "OK"
    # 相关度优先：目标指标表应进 top1，而不是补充协议的通则条款
    assert result["hits"][0]["version"] == "V1.0"
    assert result["hits"][0]["source_type"] == "table"
    assert result["hits"][0]["governing_version"] is False
    top2 = {(hit["version"], hit["source_type"]) for hit in result["hits"][:2]}
    assert ("V1.0", "table") in top2
