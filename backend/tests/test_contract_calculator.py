"""Deterministic compensation estimates with explicit ticket and SLA boundaries."""

from __future__ import annotations

import sqlite3
from decimal import Decimal

import pytest

from app.contracts.calculator import (
    _availability_target,
    _caps,
    _parse_interval,
    _penalty_rate,
    calculate_contract_compensation,
)
from app.contracts.field_mapping import OVERRIDES, resolve_mapping
from app.contracts.retrieval import ContractPrincipal
from app.contracts.store import ContractStore


@pytest.fixture
def calculator_context(tmp_path):
    store = ContractStore(tmp_path / "contracts.sqlite")
    document = store.upsert_document(
        "CT-00001",
        customer_name="合成客户",
        customer_id="1",
        tenant="default",
        confidentiality="内部",
    )
    store.add_version(
        document["document_id"],
        version="V1.0",
        doc_type="MAIN",
        effective_from="2025-01-01",
        effective_to="2025-12-31",
        page_count=4,
        source_path="contract.pdf",
        source_name="contract.pdf",
        sha256="test-calculator-contract",
        clauses=[
            {
                "clause_no": "4.2",
                "article_no": 4,
                "article_title": "服务级别与考核",
                "text": "可用性 =（统计周期总分钟数 - 不可用分钟数）÷ 统计周期总分钟数 × 100%。",
                "page": 2,
            },
            {
                "clause_no": "6.2",
                "article_no": 6,
                "article_title": "赔付与减免",
                "text": "减免金额 = 当月服务费 × 对应减免比例；单次事故减免不超过当月服务费的 20%，年度累计不超过 30%。",
                "page": 3,
            },
        ],
        tables=[
            {
                "caption": "表 1 服务级别指标（SLA）",
                "page": 2,
                "rows": [["指标项", "目标值"], ["月度可用性", "99.50%"]],
                "article_no": 4,
                "article_title": "服务级别与考核",
                "clause_no": "4.2",
            },
            {
                "caption": "表 2 服务费减免阶梯",
                "page": 3,
                "rows": [
                    ["月度可用性区间", "减免比例", "说明"],
                    ["A ≥ 99.50%", "0%", "达标"],
                    ["99.00% ≤ A < 99.50%", "5%", "按当月服务费计算"],
                    ["98.50% ≤ A < 99.00%", "10%", "按当月服务费计算"],
                    ["A < 98.50%", "20%", "按当月服务费计算"],
                ],
                "article_no": 6,
                "article_title": "赔付与减免",
                "clause_no": "6.1",
            },
        ],
    )

    snapshot_path = tmp_path / "snapshot.db"
    connection = sqlite3.connect(snapshot_path)
    connection.executescript(
        """
        CREATE TABLE service_contract (
            id INTEGER PRIMARY KEY, contract_no TEXT, order_id INTEGER,
            enterprise_id INTEGER, start_date TEXT, end_date TEXT,
            amount REAL, status TEXT
        );
        CREATE TABLE service_ticket (
            id INTEGER PRIMARY KEY, ticket_no TEXT, enterprise_id INTEGER,
            contract_id INTEGER, assignee_id INTEGER, category TEXT, priority TEXT,
            title TEXT, description TEXT, status TEXT, sla_deadline TEXT,
            resolved_at TEXT, created_at TEXT
        );
        """
    )
    connection.execute(
        "INSERT INTO service_contract VALUES (1, 'CT-00001', 1, 1, "
        "'2025-01-01', '2025-12-31', 120000, 'ACTIVE')"
    )
    connection.executemany(
        "INSERT INTO service_ticket VALUES (?, ?, 1, 1, 1, 'SLA', 'P1', ?, '', ?, "
        "'2025-04-10T12:00:00', ?, ?)",
        [
            (1, "T-1", "已解决工单", "RESOLVED", "2025-04-10T13:00:00", "2025-04-10T10:00:00"),
            (2, "T-2", "未解决工单", "OPEN", None, "2025-04-11T10:00:00"),
        ],
    )
    connection.commit()
    connection.close()

    yield store, snapshot_path
    store.close()


def principal() -> ContractPrincipal:
    return ContractPrincipal(
        tenant="default",
        enterprise_ids=frozenset({1}),
        clearance="内部",
    )


def test_compensation_uses_contract_formula_and_returns_ticket_references(calculator_context):
    store, snapshot_path = calculator_context

    result = calculate_contract_compensation(
        "CT-00001",
        "2025-04-15",
        432,
        principal(),
        store=store,
        snapshot_path=snapshot_path,
    )

    assert result["status"] == "NEEDS_CLARIFICATION"
    assert result["inputs"]["actual_availability_percent"] == "99.00"
    assert result["inputs"]["discount_rate_percent"] == "5.00"
    assert result["inputs"]["monthly_service_fee"] == "10000.00"
    assert result["calculations"]["preliminary_single_incident_credit"] == "500.00"
    assert result["calculations"]["annual_cap_applied"] is False
    assert {item["clause_no"] for item in result["citations"] if item.get("clause_no")} >= {
        "4.2",
        "6.2",
    }
    assert {item["ticket_no"] for item in result["ticket_refs"]} == {"T-1", "T-2"}
    assert result["ticket_summary"]["unresolved_count"] == 1
    assert "不能用 SLA 超时替代不可用分钟数" in result["message"] or result["sla_is_not_downtime"]


def test_missing_downtime_requests_input_instead_of_inferencing_from_tickets(calculator_context):
    store, snapshot_path = calculator_context

    result = calculate_contract_compensation(
        "CT-00001",
        "2025-04-15",
        None,
        principal(),
        store=store,
        snapshot_path=snapshot_path,
    )

    assert result["status"] == "NEEDS_INPUT"
    assert "不可用分钟数" in result["questions"][0]
    assert result["ticket_refs"]


def test_downtime_cannot_exceed_calendar_month(calculator_context):
    store, snapshot_path = calculator_context

    result = calculate_contract_compensation(
        "CT-00001",
        "2025-04-15",
        43_201,
        principal(),
        store=store,
        snapshot_path=snapshot_path,
    )

    assert result["status"] == "INVALID_INPUT"
    assert "0 到 43200" in result["message"]


# ---------------------------------------------------------------------------
# 异构合同：表头写法、区间写法、条款编号都不同，识别必须走映射而不是模板
# ---------------------------------------------------------------------------


def _write_snapshot(path, contract_no):
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE service_contract (
            id INTEGER PRIMARY KEY, contract_no TEXT, order_id INTEGER,
            enterprise_id INTEGER, start_date TEXT, end_date TEXT,
            amount REAL, status TEXT
        );
        CREATE TABLE service_ticket (
            id INTEGER PRIMARY KEY, ticket_no TEXT, enterprise_id INTEGER,
            contract_id INTEGER, assignee_id INTEGER, category TEXT, priority TEXT,
            title TEXT, description TEXT, status TEXT, sla_deadline TEXT,
            resolved_at TEXT, created_at TEXT
        );
        """
    )
    connection.execute(
        "INSERT INTO service_contract VALUES (1, ?, 1, 1, "
        "'2025-01-01', '2025-12-31', 120000, 'ACTIVE')",
        (contract_no,),
    )
    connection.executemany(
        "INSERT INTO service_ticket VALUES (?, ?, 1, 1, 1, 'SLA', 'P1', ?, '', ?, "
        "'2025-04-10T12:00:00', ?, ?)",
        [
            (1, "T-1", "已解决工单", "RESOLVED", "2025-04-10T13:00:00", "2025-04-10T10:00:00"),
            (2, "T-2", "未解决工单", "OPEN", None, "2025-04-11T10:00:00"),
        ],
    )
    connection.commit()
    connection.close()


def _build_contract(tmp_path, *, contract_no, sha256, clauses, tables):
    store = ContractStore(tmp_path / f"{contract_no}.sqlite")
    document = store.upsert_document(
        contract_no,
        customer_name="异构客户",
        customer_id="1",
        tenant="default",
        confidentiality="内部",
    )
    store.add_version(
        document["document_id"],
        version="V1.0",
        doc_type="MAIN",
        effective_from="2025-01-01",
        effective_to="2025-12-31",
        page_count=6,
        source_path="contract.pdf",
        source_name="contract.pdf",
        sha256=sha256,
        clauses=clauses,
        tables=tables,
    )
    snapshot_path = tmp_path / f"{contract_no}-snapshot.db"
    _write_snapshot(snapshot_path, contract_no)
    return store, snapshot_path


@pytest.fixture
def heterogeneous_context(tmp_path):
    """编号体系、表头与区间写法都不同于合成语料的一份合同。"""
    store, snapshot_path = _build_contract(
        tmp_path,
        contract_no="CT-00002",
        sha256="test-calculator-heterogeneous",
        clauses=[
            {
                "clause_no": "3.1",
                "article_no": 3,
                "article_title": "服务级别",
                "text": "可用性计算公式：可用性 =（统计周期总分钟数 - 不可用分钟数）÷ 统计周期总分钟数 × 100%。",
                "page": 1,
            },
            {
                "clause_no": "5.2",
                "article_no": 5,
                "article_title": "赔付与减免",
                "text": "赔付阶梯：按当月服务费与对应减免比例计算服务费减免。",
                "page": 3,
            },
            {
                "clause_no": "5.3",
                "article_no": 5,
                "article_title": "赔付与减免",
                "text": "单次事故减免上限为当月服务费的 15%，年度累计减免不超过 25%。",
                "page": 4,
            },
        ],
        tables=[
            {
                "caption": "附表 A 服务指标",
                "page": 1,
                "rows": [
                    ["指标", "目标", "周期"],
                    ["在线率", "99.90%", "月度"],
                    ["P1 响应时限", "15 分钟", "单次"],
                ],
                "article_no": 3,
                "article_title": "服务级别",
                "clause_no": "3.1",
            },
            {
                "caption": "附表 B 赔付档位",
                "page": 3,
                "rows": [
                    ["档位", "赔付比例"],
                    ["不低于 99.9%", "0%"],
                    ["99.5%~99.9%", "5%"],
                    ["99.0% ≤ A < 99.5%", "10%"],
                    ["A 低于 99.0%", "20%"],
                    ["备注：区间以实际统计为准", "—"],
                ],
                "article_no": 5,
                "article_title": "赔付与减免",
                "clause_no": "5.2",
            },
        ],
    )
    yield store, snapshot_path
    store.close()


@pytest.fixture
def unrecognizable_context(tmp_path):
    """没有任何 SLA/赔付语义的合同版本：角色识别必须失败，而不是猜。"""
    store, snapshot_path = _build_contract(
        tmp_path,
        contract_no="CT-00003",
        sha256="test-calculator-unrecognizable",
        clauses=[
            {
                "clause_no": "1.1",
                "article_no": 1,
                "article_title": "商务条款",
                "text": "本协议服务费按季度结算；不可用分钟数与减免比例以双方确认的附件为准。",
                "page": 1,
            },
        ],
        tables=[
            {
                "caption": "商务条款一览",
                "page": 1,
                "rows": [["项目", "金额"], ["合同总额", "120000 元"]],
                "article_no": 1,
                "article_title": "商务条款",
                "clause_no": "1.1",
            },
        ],
    )
    yield store, snapshot_path
    store.close()


def _table_citation(caption, rows, clause_no=None):
    return {
        "source_type": "table",
        "table_caption": caption,
        "text": "\n".join(" | ".join(str(cell) for cell in row) for row in rows),
        "clause_no": clause_no,
        "page": 2,
    }


def _clause_citation(clause_no, text, page=3):
    return {
        "source_type": "clause",
        "clause_no": clause_no,
        "text": text,
        "page": page,
    }


def test_heterogeneous_headers_intervals_and_cap_clause_number(heterogeneous_context):
    store, snapshot_path = heterogeneous_context

    result = calculate_contract_compensation(
        "CT-00002",
        "2025-04-15",
        432,
        principal(),
        store=store,
        snapshot_path=snapshot_path,
    )

    assert result["status"] == "NEEDS_CLARIFICATION"
    assert result["inputs"]["availability_target_percent"] == "99.90"
    assert result["inputs"]["actual_availability_percent"] == "99.00"
    assert result["inputs"]["discount_rate_percent"] == "10.00"
    assert result["inputs"]["single_incident_cap_percent"] == "15.00"
    assert result["inputs"]["annual_cap_percent"] == "25.00"
    assert result["calculations"]["preliminary_single_incident_credit"] == "1000.00"
    assert result["calculations"]["amount_range"] == {"minimum": "0.00", "maximum": "1000.00"}
    assert result["calculations"]["annual_cap_applied"] is False
    # 上限条款编号是 5.3，公式条款编号是 3.1：都按关键词定位，不依赖 6.2 / 4.2
    clause_numbers = {item["clause_no"] for item in result["citations"] if item.get("clause_no")}
    assert {"3.1", "5.3"} <= clause_numbers


def test_unparsable_penalty_rows_are_reported_in_notes(heterogeneous_context):
    store, snapshot_path = heterogeneous_context

    result = calculate_contract_compensation(
        "CT-00002",
        "2025-04-15",
        432,
        principal(),
        store=store,
        snapshot_path=snapshot_path,
    )

    assert result["status"] == "NEEDS_CLARIFICATION"
    assert any("区间无法解析" in note for note in result["notes"])


def test_unrecognizable_tables_require_clarification(unrecognizable_context):
    store, snapshot_path = unrecognizable_context

    result = calculate_contract_compensation(
        "CT-00003",
        "2025-04-15",
        432,
        principal(),
        store=store,
        snapshot_path=snapshot_path,
    )

    assert result["status"] == "NEEDS_CLARIFICATION"
    assert "缺少可确定的可用性或赔付上限条款" in result["message"]
    assert result["calculations"] is None
    assert result["notes"]


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("A≥99.5%", (Decimal("99.5"), True, None, False)),
        ("99.5%≤A", (Decimal("99.5"), True, None, False)),
        ("A<99%", (None, False, Decimal(99), False)),
        ("A 低于 99%", (None, False, Decimal(99), False)),
        ("不低于 99.9%", (Decimal("99.9"), True, None, False)),
        ("99.0%~99.5%", (Decimal("99.0"), True, Decimal("99.5"), False)),
        ("99.0%≤A<99.5%", (Decimal("99.0"), True, Decimal("99.5"), False)),
        ("99.9% 以上", (Decimal("99.9"), True, None, False)),
        ("98.5% 至 99.0%", (Decimal("98.5"), True, Decimal("99.0"), False)),
    ],
)
def test_interval_writings_are_parsed(expression, expected):
    intervals = resolve_mapping()["intervals"]

    assert _parse_interval(expression, intervals) == expected


def test_interval_without_percentage_is_not_guessed():
    intervals = resolve_mapping()["intervals"]

    assert _parse_interval("达标", intervals) is None
    assert _parse_interval("", intervals) is None


def test_penalty_rate_reads_range_and_rate_columns():
    citations = [
        _table_citation(
            "服务费减免阶梯",
            [
                ["可用性区间", "赔付比例", "说明"],
                ["A ≥ 99.5%", "0%", "达标"],
                ["99.0% ≤ A < 99.5%", "5%", ""],
                ["A < 99.0%", "10%", ""],
            ],
        )
    ]

    assert _penalty_rate(Decimal("99.60"), citations)[0] == Decimal(0)
    assert _penalty_rate(Decimal("99.20"), citations)[0] == Decimal(5)
    assert _penalty_rate(Decimal("98.90"), citations)[0] == Decimal(10)


def test_caps_are_located_by_keywords_without_clause_number():
    citations = [
        _clause_citation(None, "单次事故减免不超过当月服务费的 8%；年度累计不超过 12%。"),
    ]

    caps = _caps(citations)

    assert caps is not None
    assert caps[0] == Decimal(8)
    assert caps[1] == Decimal(12)


def test_caps_are_not_invented_when_keywords_are_missing():
    citations = [_clause_citation("6.2", "减免金额 = 当月服务费 × 对应减免比例。")]

    assert _caps(citations) is None


def test_role_recognition_failure_returns_nothing_instead_of_guessing():
    citations = [
        _clause_citation("1.1", "本协议自签署之日起生效。"),
        _table_citation("商务条款", [["项目", "金额"], ["合同总额", "120000 元"]]),
    ]

    assert _availability_target(citations) == (None, None)
    assert _penalty_rate(Decimal("99.00"), citations) == (None, None)
    assert _caps(citations) is None


def test_contract_override_extends_default_mapping(monkeypatch):
    citations = [
        _table_citation(
            "赔付档位表",
            [
                ["赔付比例", "达成率", "说明"],
                ["0%", "A ≥ 99.5%", "达标"],
                ["5%", "A < 99.5%", ""],
            ],
        )
    ]

    # 默认词表不认识「达成率」列：区间列解析不出，不能给出比例
    assert _penalty_rate(Decimal("99.00"), citations)[0] is None

    monkeypatch.setitem(OVERRIDES, "CT-00042", {"columns": {"range": ["达成率"]}})

    mapping = resolve_mapping("CT-00042")
    assert "达成率" in mapping["columns"]["range"]
    assert "区间" in mapping["columns"]["range"]
    assert "达成率" not in resolve_mapping("CT-00001")["columns"]["range"]
    assert _penalty_rate(Decimal("99.00"), citations, contract_no="CT-00042")[0] == Decimal(5)

