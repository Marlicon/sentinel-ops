"""Offline synthetic evaluation for contract retrieval and compensation.

Run from the repository root with ``python eval/contract_rag_eval.py``.

两种模式：

- ``parsed``（默认，真实链路）：按规格渲染出 PDF/DOCX → 走 ``service.ingest`` 解析入库
  → 在解析结果上建检索用例 → 检索。评测的是「用户上传一份文件之后系统给出的答案」，
  而不是「我们把答案直接塞进库里再查一遍」。
- ``gold``（对照）：直接把金标条款写进库，绕过解析器。解析器出问题时用它区分
  「是解析的锅还是检索的锅」。

两种模式共用同一套问题、同一套期望值（期望赔付金额始终按金标算），所以数字可以并排比较。
可选的向量通道默认关闭，保证离线可复现。
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import tempfile
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT))

from app.common.errors import ApiError  # noqa: E402
from app.common import data_paths  # noqa: E402
from app.contracts import service as contract_service  # noqa: E402
from app.contracts.calculator import calculate_contract_compensation  # noqa: E402
from app.contracts.retrieval import ContractPrincipal, search_contract_clauses  # noqa: E402
from app.contracts.store import ContractStore  # noqa: E402

GOLD_DIR = ROOT / "corpus" / "contracts" / "gold"
SNAPSHOT_PATH = data_paths.PACK_DB
REPORT_PATH = ROOT / "eval" / "contract_rag_report.json"
TENANT = "default"
MONEY = Decimal("0.01")
MODE_PARSED = "parsed"
MODE_GOLD = "gold"
MODES = (MODE_PARSED, MODE_GOLD)

CLAUSE_QUESTIONS = {
    "1.3": "合同如何界定工作日与自然日？",
    "2.2": "本合同约定了哪些特定服务内容？",
    "3.2": "合同到期续约需要满足什么条件，续约费用如何确定？",
    "4.2": "统计周期总分钟数、不可用分钟数如何计算可用性？",
    "5.1": "合同服务费总额以及收费安排是什么？",
    "6.2": "服务未达标后减免金额如何计算，单次和年度上限是多少？",
}

CONTRACT_SCOPE_QUESTIONS = {
    "CT-00001": "生产设备支持哪些物联接入和设备管理功能？",
    "CT-00007": "含患者标识数据的脱敏与导出规则是什么？",
    "CT-00011": "业务高峰期提供什么保障，最低值守人数是多少？",
    "CT-00015": "同城双活部署和容灾演练有什么要求？",
    "CT-00017": "等级保护三级要求下需要提供哪些审计日志、访问控制和数据留存？",
}

PARAPHRASES = {
    "1.3": "合同里的工作日和日历日分别指什么？",
    "2.2": "针对客户的设备或行业场景，服务方具体提供哪些服务？",
    "3.2": "到期不提出异议会怎样续约，下一年度按什么金额收费？",
    "4.2": "月度在线率采用什么口径计算？",
}

THRESHOLDS = {
    "recall_at_5": 0.90,
    "mrr": 0.75,
    "citation_accuracy": 0.90,
    "compensation_exact_match": 0.80,
    "paraphrase_recall_at_5": 0.90,
    "refusal_rate": 1.0,
    "refusal_status_accuracy": 1.0,
    "false_answer_count": 0,
    # 解析保真度：解析链路一旦把条款号或页码认错，后面的检索指标再好看也是假的
    "parse_clause_id_match_rate": 1.0,
    "parse_page_match_rate": 1.0,
    "parse_text_match_rate": 0.98,
    "parse_table_match_rate": 1.0,
}


def _read_gold_files(gold_dir: Path = GOLD_DIR) -> list[tuple[Path, dict[str, Any]]]:
    records = [
        (path, json.loads(path.read_text(encoding="utf-8")))
        for path in sorted(gold_dir.glob("*.json"))
    ]
    if not records:
        raise FileNotFoundError(f"No contract gold fixtures found in {gold_dir}")
    return records


def build_clause_cases(
    gold_records: list[tuple[Path, dict[str, Any]]],
) -> list[dict[str, Any]]:
    mains = [
        record for record in gold_records
        if record[1].get("doc_type") == "MAIN"
        and all(
            clause_id in {item["id"] for item in record[1].get("clauses", [])}
            for clause_id in CLAUSE_QUESTIONS
        )
    ]
    if len(mains) != 5:
        raise ValueError(f"Expected 5 complete main-contract golds, found {len(mains)}")

    cases = []
    for path, gold in mains:
        for clause_no, query in CLAUSE_QUESTIONS.items():
            clause = next(item for item in gold["clauses"] if item["id"] == clause_no)
            cases.append({
                "id": f"{gold['contract_no']}-{clause_no}",
                "query": (
                    CONTRACT_SCOPE_QUESTIONS.get(gold["contract_no"], query)
                    if clause_no == "2.2"
                    else query
                ),
                "contract_no": gold["contract_no"],
                "business_date": gold["effective_from"],
                "version": gold["version"],
                "clause_no": clause_no,
                "page": clause["page"],
                "text": clause["text"],
                "gold_file": path.name,
            })
    return cases


def build_paraphrase_cases(
    gold_records: list[tuple[Path, dict[str, Any]]],
) -> list[dict[str, Any]]:
    mains = [
        record for record in gold_records
        if record[1].get("doc_type") == "MAIN"
        and all(
            clause_id in {item["id"] for item in record[1].get("clauses", [])}
            for clause_id in PARAPHRASES
        )
    ]
    cases = []
    for path, gold in mains:
        for clause_no, query in PARAPHRASES.items():
            clause = next(item for item in gold["clauses"] if item["id"] == clause_no)
            cases.append({
                "id": f"{gold['contract_no']}-{clause_no}-paraphrase",
                "query": query,
                "base_query": (
                    CONTRACT_SCOPE_QUESTIONS.get(gold["contract_no"], CLAUSE_QUESTIONS[clause_no])
                    if clause_no == "2.2"
                    else CLAUSE_QUESTIONS[clause_no]
                ),
                "contract_no": gold["contract_no"],
                "business_date": gold["effective_from"],
                "version": gold["version"],
                "clause_no": clause_no,
                "page": clause["page"],
                "text": clause["text"],
                "gold_file": path.name,
            })
    if len(cases) != 20:
        raise ValueError(f"Expected 20 paraphrases, found {len(cases)}")
    return cases


def _snapshot_contracts(snapshot_path: Path) -> dict[str, dict[str, Any]]:
    if not snapshot_path.exists():
        raise FileNotFoundError(f"Contract activity snapshot not found: {snapshot_path}")
    with sqlite3.connect(snapshot_path) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            "SELECT contract_no, enterprise_id, start_date, end_date, amount "
            "FROM service_contract"
        ).fetchall()
    return {row["contract_no"]: dict(row) for row in rows}


def _seed_store(
    gold_records: list[tuple[Path, dict[str, Any]]],
    snapshot_contracts: dict[str, dict[str, Any]],
    store: ContractStore,
) -> None:
    for path, gold in gold_records:
        snapshot = snapshot_contracts.get(gold["contract_no"])
        if snapshot is None:
            continue
        document = store.upsert_document(
            gold["contract_no"],
            customer_name=gold.get("customer_name", ""),
            customer_id=str(snapshot["enterprise_id"]),
            tenant=TENANT,
            confidentiality=gold.get("confidentiality", "内部"),
        )
        article_titles = {item["no"]: item["title"] for item in gold.get("articles", [])}
        clauses = [
            {
                "clause_no": clause["id"],
                "article_no": int(clause["id"].split(".", 1)[0]),
                "article_title": article_titles.get(
                    int(clause["id"].split(".", 1)[0]), ""
                ),
                "text": clause["text"],
                "page": clause["page"],
            }
            for clause in gold.get("clauses", [])
        ]
        tables = []
        for table in gold.get("tables", []):
            article_no = 4 if table["caption"].startswith("表 1") else 6
            tables.append({
                **table,
                "article_no": article_no,
                "article_title": article_titles.get(article_no, ""),
                "clause_no": "4.1" if article_no == 4 else "6.1",
            })
        store.add_version(
            document["document_id"],
            version=gold["version"],
            doc_type=gold["doc_type"],
            effective_from=gold["effective_from"],
            effective_to=gold["effective_to"],
            page_count=gold["page_count"],
            source_path=gold["file"],
            source_name=gold["file"],
            sha256=f"gold:{path.name}",
            tables=tables,
            clauses=clauses,
        )


def _norm(value: str | None) -> str:
    return re.sub(r"\s+", "", value or "")


def _ingest_selected(
    generated: list[Any],
    gold_records: list[tuple[Path, dict[str, Any]]],
    snapshot_contracts: dict[str, dict[str, Any]],
    store: ContractStore,
) -> None:
    """把金标选中的合同按真实链路入库：渲染好的文件 → ``service.ingest`` → 解析 → 落库。

    鉴权要用的客户 ID 解析器读不出来（文件里只有客户名），这里按快照里的
    ``enterprise_id`` 显式传进去，与上传接口的 ``customer_id`` 表单字段是同一条路径。
    """
    index = {(item.doc.contract_no, item.doc.version): item for item in generated}
    for _, gold in gold_records:
        key = (gold["contract_no"], gold["version"])
        item = index.get(key)
        if item is None:
            raise KeyError(f"gold selection not generated: {key[0]} {key[1]}")
        snapshot = snapshot_contracts.get(gold["contract_no"])
        contract_service.ingest(
            item.doc.file_name,
            item.result.path.read_bytes(),
            tenant=TENANT,
            actor="eval",
            customer_id=str(snapshot["enterprise_id"]) if snapshot else None,
            store=store,
            # 评测要求逐字节可复现：识别结果随 OCR 模型版本变化，不能进金标
            ocr=False,
        )


def _records_from_store(
    store: ContractStore,
    gold_records: list[tuple[Path, dict[str, Any]]],
) -> list[tuple[Path, dict[str, Any]]]:
    """从库里把解析结果读回成与金标同构的记录，检索用例据此构建。

    用例建在解析结果上而不是金标上：引用精确匹配比的是「检索返回的原文」与
    「用户上传的那份文件解析出来的原文」，两者本来就该一致；拿金标文本去比，
    解析器吞字、改行的问题就永远测不出来。
    """
    records: list[tuple[Path, dict[str, Any]]] = []
    for path, gold in gold_records:
        document = store.get_document(gold["contract_no"])
        if document is None:
            raise KeyError(f"contract not ingested: {gold['contract_no']}")
        detail = store.get_version_detail(document["document_id"], gold["version"])
        if detail is None:
            raise KeyError(f"version not ingested: {gold['contract_no']} {gold['version']}")

        articles: dict[int, dict[str, Any]] = {}
        for clause in detail["clauses"]:
            articles.setdefault(
                int(clause["article_no"]),
                {
                    "no": int(clause["article_no"]),
                    "title": clause.get("article_title") or "",
                    "page": clause["page"],
                },
            )
        records.append((
            path,
            {
                "contract_no": document["contract_no"],
                "version": detail["version"],
                "doc_type": detail["doc_type"],
                "effective_from": detail["effective_from"],
                "effective_to": detail["effective_to"],
                "customer_name": document["customer_name"],
                "confidentiality": document["confidentiality"],
                "page_count": detail["page_count"],
                "file": detail.get("source_name") or gold.get("file", ""),
                "articles": sorted(articles.values(), key=lambda item: item["no"]),
                "clauses": [
                    {"id": clause["clause_no"], "page": clause["page"], "text": clause["text"]}
                    for clause in detail["clauses"]
                ],
                "tables": [
                    {
                        "caption": table.get("caption") or "",
                        "page": table.get("page"),
                        "rows": table.get("rows") or [],
                    }
                    for table in (detail.get("tables") or [])
                ],
            },
        ))
    return records


def _parse_fidelity(
    gold_records: list[tuple[Path, dict[str, Any]]],
    case_records: list[tuple[Path, dict[str, Any]]],
) -> dict[str, Any]:
    """解析结果与金标逐份比对：条款号、页码、正文、表格。"""
    documents: list[dict[str, Any]] = []
    for (_, gold), (_, parsed) in zip(gold_records, case_records, strict=True):
        gold_clauses = gold.get("clauses", [])
        parsed_clauses = parsed.get("clauses", [])
        same_ids = [item["id"] for item in gold_clauses] == [
            item["id"] for item in parsed_clauses
        ]
        paired = list(zip(gold_clauses, parsed_clauses, strict=False))
        page_hits = sum(int(g["page"] == p["page"]) for g, p in paired)
        text_hits = sum(int(_norm(g["text"]) == _norm(p["text"])) for g, p in paired)
        # 分母取两边条数的较大者：解析多出或漏掉条款都要扣分，不能只按金标条数算
        clause_total = max(len(gold_clauses), len(parsed_clauses), 1)

        gold_tables = gold.get("tables", [])
        parsed_tables = parsed.get("tables", [])
        table_hits = 0
        for gold_table, parsed_table in zip(gold_tables, parsed_tables, strict=False):
            same_rows = [
                [_norm(cell) for cell in row] for row in gold_table.get("rows", [])
            ] == [
                [_norm(cell) for cell in row] for row in parsed_table.get("rows", [])
            ]
            table_hits += int(
                _norm(gold_table.get("caption")) == _norm(parsed_table.get("caption"))
                and gold_table.get("page") == parsed_table.get("page")
                and same_rows
            )

        documents.append({
            "contract_no": gold["contract_no"],
            "version": gold["version"],
            "gold_clause_count": len(gold_clauses),
            "parsed_clause_count": len(parsed_clauses),
            "clause_ids_match": int(same_ids),
            "page_match_rate": round(page_hits / clause_total, 4),
            "text_match_rate": round(text_hits / clause_total, 4),
            "gold_table_count": len(gold_tables),
            "parsed_table_count": len(parsed_tables),
            # 两边都没有表格是满分（补充协议本来就不带表），不能算成 0 分拉低均值
            "table_match_rate": (
                1.0
                if not gold_tables and not parsed_tables
                else round(table_hits / max(len(gold_tables), len(parsed_tables), 1), 4)
            ),
        })

    return {
        "documents": documents,
        "clause_id_match_rate": _mean([item["clause_ids_match"] for item in documents]),
        "page_match_rate": _mean([item["page_match_rate"] for item in documents]),
        "text_match_rate": _mean([item["text_match_rate"] for item in documents]),
        "table_match_rate": _mean([item["table_match_rate"] for item in documents]),
    }


def _end_to_end_case(
    generated: list[Any],
    store: ContractStore,
    snapshot_path: Path,
) -> dict[str, Any]:
    """至少一条端到端用例：异构合同上传 → 解析 → 入库 → 检索 → 给出可核对引用。

    顺带覆盖两件必须成立的事：扫描件被显式拒答且不留假记录；无授权的客户看不到这份合同。
    """
    variants = {item.doc.contract_no: item for item in generated if item.is_variant}
    main = variants["HX-00001"]
    scanned = variants["HX-00004"]

    ingested = contract_service.ingest(
        main.doc.file_name,
        main.result.path.read_bytes(),
        tenant=TENANT,
        actor="eval",
        customer_id=str(main.doc.customer_id),
        store=store,
        ocr=False,
    )

    scanned_reason = None
    try:
        contract_service.ingest(
            scanned.doc.file_name,
            scanned.result.path.read_bytes(),
            tenant=TENANT,
            actor="eval",
            customer_id=str(scanned.doc.customer_id),
            store=store,
            # 扫描件必须仍然被显式拒收：这条断言就是在验证「没有文本层不假装解析成功」
            ocr=False,
        )
    except ApiError as exc:
        scanned_reason = exc.reason

    principal = ContractPrincipal(TENANT, frozenset({int(main.doc.customer_id)}), "机密")
    result = search_contract_clauses(
        "免责条款里哪些不可用时长不计入统计周期？",
        "2026-06-01",
        principal,
        contract_no="HX-00001",
        top_n=5,
        store=store,
        snapshot_path=snapshot_path,
        use_vector=False,
    )
    cited = next(
        (hit for hit in result["hits"] if hit.get("clause_no") == "2.3"),
        None,
    )

    denied = search_contract_clauses(
        "免责条款里哪些不可用时长不计入统计周期？",
        "2026-06-01",
        ContractPrincipal(TENANT, frozenset({9999}), "机密"),
        contract_no="HX-00001",
        top_n=5,
        store=store,
        snapshot_path=snapshot_path,
        use_vector=False,
    )

    return {
        "contract_no": "HX-00001",
        "version": "V1.0",
        "created": bool(ingested.get("created")),
        "status": result["status"],
        "cited_clause_no": cited.get("clause_no") if cited else None,
        "cited_page": cited.get("page") if cited else None,
        "citation_exact": int(
            cited is not None
            and cited.get("contract_no") == "HX-00001"
            and cited.get("version") == "V1.0"
            and "不可抗力" in (cited.get("text") or "")
        ),
        "scanned_rejected": int(scanned_reason is not None),
        "scanned_reason": scanned_reason,
        "scanned_left_no_document": int(store.get_document("HX-00004") is None),
        "unauthorized_status": denied["status"],
        "unauthorized_refused": int(denied.get("refusal") is True),
    }


def _is_exact_citation(hit: dict[str, Any], gold: dict[str, Any]) -> bool:
    return all(
        hit.get(field) == gold[field]
        for field in ("contract_no", "version", "clause_no", "page", "text")
    )


def _retrieve(
    case: dict[str, Any],
    principal: ContractPrincipal,
    store: ContractStore,
    snapshot_path: Path,
    *,
    use_vector: bool,
    expand_query: bool = True,
) -> dict[str, Any]:
    result = search_contract_clauses(
        case["query"],
        case["business_date"],
        principal,
        contract_no=case["contract_no"],
        top_n=5,
        store=store,
        snapshot_path=snapshot_path,
        use_vector=use_vector,
        expand_query=expand_query,
    )
    rank = next(
        (
            index
            for index, hit in enumerate(result["hits"], start=1)
            if _is_exact_citation(hit, case)
        ),
        None,
    )
    return {
        "id": case["id"],
        "query": case["query"],
        "contract_no": case["contract_no"],
        "gold_clause": case["clause_no"],
        "status": result["status"],
        "rank": rank,
        "recall_at_5": int(rank is not None),
        "reciprocal_rank": round(1 / rank, 4) if rank else 0.0,
        "citation_exact": int(rank is not None),
        "hits": result["hits"],
        "metadata": result["metadata"],
    }


def _gold_amount(
    gold: dict[str, Any],
    snapshot: dict[str, Any],
    unavailable_minutes: int,
) -> str:
    if unavailable_minutes == 0:
        rate = Decimal(0)
    else:
        penalty_table = next(
            table for table in gold["tables"] if table["caption"].startswith("表 2")
        )
        rate = max(Decimal(row[1].rstrip("%")) for row in penalty_table["rows"][1:])

    cap_text = next(clause["text"] for clause in gold["clauses"] if clause["id"] == "6.2")
    match = re.search(r"单次事故减免不超过当月服务费的\s*(\d+(?:\.\d+)?)%", cap_text)
    if match is None:
        raise ValueError(f"Missing single-incident cap in {gold['contract_no']} {gold['version']}")
    single_cap = Decimal(match.group(1))

    start = date.fromisoformat(snapshot["start_date"])
    end = date.fromisoformat(snapshot["end_date"])
    term_months = round((end - start).days / 365.2425 * 12)
    if term_months < 1:
        raise ValueError(f"Invalid service term for {gold['contract_no']}")
    monthly_fee = Decimal(str(snapshot["amount"])) / term_months
    credit = min(monthly_fee * rate / 100, monthly_fee * single_cap / 100)
    return f"{credit.quantize(MONEY, rounding=ROUND_HALF_UP):.2f}"


def build_calculation_cases(
    gold_records: list[tuple[Path, dict[str, Any]]],
    snapshot_contracts: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    cases = []
    for path, gold in gold_records:
        if gold.get("doc_type") != "MAIN":
            continue
        snapshot = snapshot_contracts.get(gold["contract_no"])
        if snapshot is None:
            continue
        business_date = snapshot["start_date"]
        for label, unavailable_minutes in (("available", 0), ("outage", 4320)):
            cases.append({
                "id": f"{gold['contract_no']}-{label}",
                "contract_no": gold["contract_no"],
                "business_date": business_date,
                "unavailable_minutes": unavailable_minutes,
                "gold_file": path.name,
                "expected_credit": _gold_amount(gold, snapshot, unavailable_minutes),
            })
    if len(cases) != 10:
        raise ValueError(f"Expected 10 compensation cases, found {len(cases)}")
    return cases


def _run_calculations(
    cases: list[dict[str, Any]],
    principal: ContractPrincipal,
    store: ContractStore,
    snapshot_path: Path,
) -> list[dict[str, Any]]:
    records = []
    for case in cases:
        result = calculate_contract_compensation(
            case["contract_no"],
            case["business_date"],
            case["unavailable_minutes"],
            principal,
            store=store,
            snapshot_path=snapshot_path,
        )
        actual = (result.get("calculations") or {}).get("preliminary_single_incident_credit")
        records.append({
            **case,
            "status": result["status"],
            "actual_credit": actual,
            "exact_match": int(actual == case["expected_credit"]),
            "citations": result.get("citations", []),
            "ticket_refs": result.get("ticket_refs", []),
        })
    return records


def _refusal_cases(
    gold_by_contract: dict[str, dict[str, Any]],
    snapshot_contracts: dict[str, dict[str, Any]],
    principal: ContractPrincipal,
    store: ContractStore,
    snapshot_path: Path,
) -> list[dict[str, Any]]:
    first_contract = next(iter(gold_by_contract))
    gold = gold_by_contract[first_contract]
    cases = []

    snapshot = snapshot_contracts[first_contract]
    missing_input = calculate_contract_compensation(
        first_contract,
        snapshot["start_date"],
        None,
        principal,
        store=store,
        snapshot_path=snapshot_path,
    )
    cases.append({
        "id": "refusal-missing-downtime",
        "expected_status": "NEEDS_INPUT",
        "actual_status": missing_input["status"],
        "refused": int(missing_input["status"] == "NEEDS_INPUT"),
    })

    no_hit = search_contract_clauses(
        "unrelated query sentinel xyz 74829",
        gold["effective_from"],
        principal,
        contract_no=first_contract,
        store=store,
        snapshot_path=snapshot_path,
        use_vector=False,
    )
    cases.append({
        "id": "refusal-no-hit",
        "expected_status": "NO_HITS",
        "actual_status": no_hit["status"],
        "refused": int(no_hit.get("refusal") is True),
    })

    denied = search_contract_clauses(
        "service availability",
        gold["effective_from"],
        ContractPrincipal(TENANT, frozenset(), "机密"),
        contract_no=first_contract,
        store=store,
        snapshot_path=snapshot_path,
        use_vector=False,
    )
    cases.append({
        "id": "refusal-unauthorized",
        "expected_status": "ACCESS_DENIED",
        "actual_status": denied["status"],
        "refused": int(denied.get("refusal") is True),
    })

    conflict_version = "V99.0"
    document = store.get_document(first_contract)
    store.add_version(
        document["document_id"],
        version=conflict_version,
        doc_type="MAIN",
        effective_from=gold["effective_from"],
        effective_to=gold["effective_to"],
        page_count=1,
        source_path="synthetic-conflict",
        source_name="synthetic-conflict",
        sha256="synthetic-conflicting-version",
    )
    conflict = search_contract_clauses(
        "service availability",
        gold["effective_from"],
        principal,
        contract_no=first_contract,
        store=store,
        snapshot_path=snapshot_path,
        use_vector=False,
    )
    cases.append({
        "id": "refusal-version-conflict",
        "expected_status": "VERSION_CONFLICT",
        "actual_status": conflict["status"],
        "refused": int(conflict.get("refusal") is True),
    })

    snapshot = snapshot_contracts[first_contract]
    after_end = "2099-01-01"
    not_applicable = search_contract_clauses(
        "service availability",
        after_end,
        principal,
        contract_no=first_contract,
        store=store,
        snapshot_path=snapshot_path,
        use_vector=False,
    )
    cases.append({
        "id": "refusal-no-applicable-version",
        "expected_status": "VERSION_NOT_APPLICABLE",
        "actual_status": not_applicable["status"],
        "refused": int(not_applicable.get("refusal") is True),
    })

    return cases


def _find_clause(
    records: list[tuple[Path, dict[str, Any]]],
    contract_no: str,
    version: str,
    clause_no: str,
) -> dict[str, Any]:
    for _, record in records:
        if record["contract_no"] != contract_no or record["version"] != version:
            continue
        clause = next(
            (item for item in record.get("clauses", []) if item["id"] == clause_no),
            None,
        )
        if clause is None:
            continue
        return {
            "contract_no": contract_no,
            "version": version,
            "clause_no": clause_no,
            "page": clause["page"],
            "text": clause["text"],
        }
    raise KeyError(f"hard case clause not found: {contract_no} {version} {clause_no}")


def build_hard_cases(
    case_records: list[tuple[Path, dict[str, Any]]],
) -> list[dict[str, Any]]:
    """难度变体：版本覆盖、多跳、无合同号定位、长句改写、中文无答案题。"""
    before = _find_clause(case_records, "CT-00001", "V1.0", "6.2")
    override = _find_clause(case_records, "CT-00001", "V3.0", "1.1")
    peak = _find_clause(case_records, "CT-00011", "V1.0", "2.2")
    formula11 = _find_clause(case_records, "CT-00011", "V1.0", "6.2")
    privacy = _find_clause(case_records, "CT-00007", "V1.0", "2.2")
    return [
        {
            "id": "hard-version-before-CT-00001",
            "kind": "version_override",
            "query": "单次事故和年度累计的服务费减免上限分别是多少？",
            "business_date": "2026-04-01",
            "contract_no": "CT-00001",
            "expected": [before],
            "forbidden": [override],
        },
        {
            "id": "hard-version-after-CT-00001",
            "kind": "version_override",
            "query": "现在单次事故和年度累计的服务费减免上限分别是多少？",
            "business_date": "2026-06-01",
            "contract_no": "CT-00001",
            "expected": [override],
            "forbidden": [before],
        },
        {
            "id": "hard-multi-hop-CT-00001",
            "kind": "multi_hop",
            "query": "服务未达标时减免金额如何计算？补充协议对单次事故和年度累计减免上限做了哪些调整？",
            "business_date": "2026-06-01",
            "contract_no": "CT-00001",
            "expected": [before, override],
        },
        {
            "id": "hard-multi-hop-CT-00011",
            "kind": "multi_hop",
            "query": "业务高峰期提供哪些专项保障？服务未达标时减免金额怎么计算？",
            "business_date": "2025-10-01",
            "contract_no": "CT-00011",
            "expected": [peak, formula11],
        },
        {
            "id": "hard-no-contract-CT-00007",
            "kind": "no_contract_filter",
            "query": "患者标识数据的脱敏导出规则以哪份附件为准？",
            "business_date": "2026-06-01",
            "contract_no": None,
            "expected": [privacy],
        },
        {
            "id": "hard-long-query-CT-00007",
            "kind": "long_query",
            "query": "客户是医院，最近总问我们平台会不会把患者信息拿去做别的用途，合同里到底是怎么约定患者标识数据的脱敏和导出的？",
            "business_date": "2026-06-01",
            "contract_no": "CT-00007",
            "expected": [privacy],
        },
        {
            "id": "hard-no-answer-CT-00001",
            "kind": "no_answer",
            "query": "合同是否约定了数据泄露赔偿金的具体金额？",
            "business_date": "2026-06-01",
            "contract_no": "CT-00001",
            "expected": [],
        },
        {
            "id": "hard-no-answer-CT-00015",
            "kind": "no_answer",
            "query": "合同是否约定了设备免费更换的具体时限？",
            "business_date": "2026-06-01",
            "contract_no": "CT-00015",
            "expected": [],
        },
    ]


def _slim_hits(hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "contract_no": hit.get("contract_no"),
            "version": hit.get("version"),
            "clause_no": hit.get("clause_no"),
            "page": hit.get("page"),
            "source_type": hit.get("source_type"),
            "score": hit.get("score"),
        }
        for hit in hits
    ]


def _run_hard_cases(
    cases: list[dict[str, Any]],
    principal: ContractPrincipal,
    store: ContractStore,
    snapshot_path: Path,
    *,
    use_vector: bool,
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for case in cases:
        result = search_contract_clauses(
            case["query"],
            case["business_date"],
            principal,
            contract_no=case.get("contract_no"),
            top_n=5,
            store=store,
            snapshot_path=snapshot_path,
            use_vector=use_vector,
            expand_query=True,
        )
        hits = result.get("hits", [])
        top1 = hits[0] if hits else None
        expected = case.get("expected", [])
        forbidden = case.get("forbidden", [])
        record: dict[str, Any] = {
            "id": case["id"],
            "kind": case["kind"],
            "query": case["query"],
            "business_date": case["business_date"],
            "contract_no": case.get("contract_no"),
            "status": result["status"],
            "refused": int(result.get("refusal") is True),
            "top1": _slim_hits([top1])[0] if top1 else None,
            "hits": _slim_hits(hits),
            "expected": [
                f"{item['contract_no']} {item['version']} {item['clause_no']} p{item['page']}"
                for item in expected
            ],
        }
        kind = case["kind"]
        if kind == "version_override":
            record["top1_expected"] = int(bool(top1 and _is_exact_citation(top1, expected[0])))
            record["forbidden_top1"] = int(
                bool(top1 and any(_is_exact_citation(top1, item) for item in forbidden))
            )
            record["expected_in_top5"] = int(
                any(_is_exact_citation(hit, expected[0]) for hit in hits)
            )
            record["pass"] = int(bool(record["top1_expected"] and not record["forbidden_top1"]))
        elif kind == "multi_hop":
            matched = sum(
                1 for item in expected
                if any(_is_exact_citation(hit, item) for hit in hits)
            )
            record["required_hits"] = matched
            record["all_required_in_top5"] = int(matched == len(expected))
            record["pass"] = record["all_required_in_top5"]
        elif kind == "no_contract_filter":
            record["top1_contract_ok"] = int(
                bool(top1 and top1.get("contract_no") == expected[0]["contract_no"])
            )
            record["expected_in_top5"] = int(
                any(_is_exact_citation(hit, expected[0]) for hit in hits)
            )
            record["pass"] = int(bool(record["top1_contract_ok"] and record["expected_in_top5"]))
        elif kind == "long_query":
            rank = next(
                (
                    index
                    for index, hit in enumerate(hits, start=1)
                    if _is_exact_citation(hit, expected[0])
                ),
                None,
            )
            record["rank"] = rank
            record["recall_at_5"] = int(rank is not None)
            record["pass"] = record["recall_at_5"]
        elif kind == "no_answer":
            record["pass"] = int(result["status"] != "OK" or result.get("refusal") is True)
        records.append(record)
    return records


def _hard_summary(records: list[dict[str, Any]]) -> dict[str, Any]:
    by_kind: dict[str, dict[str, Any]] = {}
    for kind in ("version_override", "multi_hop", "no_contract_filter", "long_query", "no_answer"):
        subset = [record for record in records if record["kind"] == kind]
        if not subset:
            continue
        block: dict[str, Any] = {
            "count": len(subset),
            "pass_rate": _mean([record["pass"] for record in subset]),
        }
        if kind == "version_override":
            block["top1_expected_rate"] = _mean([record["top1_expected"] for record in subset])
            block["forbidden_top1_rate"] = _mean([record["forbidden_top1"] for record in subset])
            block["expected_in_top5_rate"] = _mean(
                [record["expected_in_top5"] for record in subset]
            )
        elif kind == "multi_hop":
            block["all_required_in_top5_rate"] = _mean(
                [record["all_required_in_top5"] for record in subset]
            )
            block["avg_required_hits"] = round(
                sum(record["required_hits"] for record in subset) / len(subset), 2
            )
        elif kind == "no_contract_filter":
            block["top1_contract_rate"] = _mean(
                [record["top1_contract_ok"] for record in subset]
            )
            block["expected_in_top5_rate"] = _mean(
                [record["expected_in_top5"] for record in subset]
            )
        elif kind == "long_query":
            block["recall_at_5"] = _mean([record["recall_at_5"] for record in subset])
        elif kind == "no_answer":
            block["correct_refusal_rate"] = _mean([record["pass"] for record in subset])
            block["false_answer_count"] = sum(1 for record in subset if not record["pass"])
        by_kind[kind] = block
    return {
        "count": len(records),
        "passed": sum(record["pass"] for record in records),
        "pass_rate": _mean([record["pass"] for record in records]),
        "by_kind": by_kind,
    }


def _mean(values: list[float]) -> float:
    return round(sum(values) / len(values), 4) if values else 0.0


def run_evaluation(
    *,
    gold_dir: Path = GOLD_DIR,
    snapshot_path: Path = SNAPSHOT_PATH,
    use_vector: bool = False,
    mode: str = MODE_PARSED,
) -> dict[str, Any]:
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}, got {mode!r}")

    gold_records = _read_gold_files(gold_dir)
    snapshot_contracts = _snapshot_contracts(snapshot_path)
    parse_fidelity: dict[str, Any] | None = None
    end_to_end: dict[str, Any] | None = None
    with tempfile.TemporaryDirectory(prefix="contract-rag-eval-") as temp_dir:
        work_dir = Path(temp_dir)
        store = ContractStore(work_dir / "contracts.sqlite")
        try:
            if mode == MODE_PARSED:
                from corpus.contracts.generate import generate_all

                generated = generate_all(work_dir / "corpus")
                original_upload_root = contract_service.UPLOAD_ROOT
                contract_service.UPLOAD_ROOT = work_dir / "uploads"
                try:
                    _ingest_selected(generated, gold_records, snapshot_contracts, store)
                    end_to_end = _end_to_end_case(generated, store, snapshot_path)
                finally:
                    contract_service.UPLOAD_ROOT = original_upload_root
                case_records = _records_from_store(store, gold_records)
                parse_fidelity = _parse_fidelity(gold_records, case_records)
            else:
                _seed_store(gold_records, snapshot_contracts, store)
                case_records = gold_records

            enterprise_ids = frozenset(
                int(item["enterprise_id"]) for item in snapshot_contracts.values()
            )
            principal = ContractPrincipal(TENANT, enterprise_ids, "机密")
            clause_cases = build_clause_cases(case_records)
            clause_records = [
                _retrieve(
                    case,
                    principal,
                    store,
                    snapshot_path,
                    use_vector=use_vector,
                )
                for case in clause_cases
            ]

            paraphrase_cases = build_paraphrase_cases(case_records)
            paraphrase_records = []
            base_lookup = {
                case["id"]: record
                for case, record in zip(clause_cases, clause_records)
            }
            for case in paraphrase_cases:
                raw_record = _retrieve(
                    case,
                    principal,
                    store,
                    snapshot_path,
                    use_vector=use_vector,
                    expand_query=False,
                )
                record = _retrieve(
                    case,
                    principal,
                    store,
                    snapshot_path,
                    use_vector=use_vector,
                )
                base_id = f"{case['contract_no']}-{case['clause_no']}"
                paraphrase_records.append({
                    **record,
                    "base_recall_at_5": base_lookup[base_id]["recall_at_5"],
                    "raw_recall_at_5": raw_record["recall_at_5"],
                    "rewrite_recall_delta": (
                        record["recall_at_5"] - raw_record["recall_at_5"]
                    ),
                    "recall_delta": record["recall_at_5"] - base_lookup[base_id]["recall_at_5"],
                })

            gold_by_contract = {
                gold["contract_no"]: gold
                for _, gold in gold_records
                if gold.get("doc_type") == "MAIN"
            }
            # 赔付期望值始终按金标算：解析链路的偏差正是要测出来的东西，
            # 不能让「解析结果自己给自己打分」。
            calculation_cases = build_calculation_cases(gold_records, snapshot_contracts)
            calculation_records = _run_calculations(
                calculation_cases,
                principal,
                store,
                snapshot_path,
            )
            hard_records = _run_hard_cases(
                build_hard_cases(case_records),
                principal,
                store,
                snapshot_path,
                use_vector=use_vector,
            )
            refusal_records = _refusal_cases(
                gold_by_contract,
                snapshot_contracts,
                principal,
                store,
                snapshot_path,
            )
        finally:
            store.close()

    vector_records = clause_records + [
        record for record in paraphrase_records if record.get("metadata")
    ]
    vector_enabled = any(record["metadata"]["vector"] for record in vector_records)
    vector_unavailable_reasons = sorted({
        record["metadata"]["vector_reason"]
        for record in vector_records
        if use_vector and not record["metadata"]["vector"]
        and record["metadata"]["vector_reason"]
    })
    summary = {
        "label": "offline synthetic contract evaluation",
        "mode": mode,
        "vector_requested": use_vector,
        "vector_enabled": vector_enabled,
        "vector_unavailable_reasons": vector_unavailable_reasons,
        "core": {
            "clause_qa_count": len(clause_records),
            "recall_at_5": _mean([record["recall_at_5"] for record in clause_records]),
            "mrr": _mean([record["reciprocal_rank"] for record in clause_records]),
            "citation_accuracy": _mean([
                int(record["rank"] == 1) for record in clause_records
            ]),
        },
        "compensation": {
            "count": len(calculation_records),
            "exact_match_count": sum(record["exact_match"] for record in calculation_records),
            "exact_match_rate": _mean(
                [record["exact_match"] for record in calculation_records]
            ),
        },
        "refusal": {
            "count": len(refusal_records),
            "correct_refusals": sum(
                record["refused"]
                and record["actual_status"] == record["expected_status"]
                for record in refusal_records
            ),
            "refusal_rate": _mean([record["refused"] for record in refusal_records]),
            "status_accuracy": _mean([
                int(record["actual_status"] == record["expected_status"])
                for record in refusal_records
            ]),
            "false_answer_count": sum(
                record["actual_status"] == "OK" for record in refusal_records
            ),
        },
        "paraphrase": {
            "count": len(paraphrase_records),
            "base_recall_at_5": _mean(
                [record["base_recall_at_5"] for record in paraphrase_records]
            ),
            "paraphrase_recall_at_5": _mean(
                [record["recall_at_5"] for record in paraphrase_records]
            ),
            "raw_paraphrase_recall_at_5": _mean(
                [record["raw_recall_at_5"] for record in paraphrase_records]
            ),
            "rewrite_recall_delta": _mean(
                [record["rewrite_recall_delta"] for record in paraphrase_records]
            ),
            "recall_delta": _mean([record["recall_delta"] for record in paraphrase_records]),
        },
        "thresholds": THRESHOLDS,
        "hard": _hard_summary(hard_records),
    }
    if parse_fidelity is not None:
        summary["parse_fidelity"] = {
            key: value for key, value in parse_fidelity.items() if key != "documents"
        }
    if end_to_end is not None:
        summary["end_to_end"] = end_to_end
    summary["gates"] = {
        "recall_at_5": summary["core"]["recall_at_5"] >= THRESHOLDS["recall_at_5"],
        "mrr": summary["core"]["mrr"] >= THRESHOLDS["mrr"],
        "citation_accuracy": (
            summary["core"]["citation_accuracy"] >= THRESHOLDS["citation_accuracy"]
        ),
        "paraphrase_recall_at_5": (
            summary["paraphrase"]["paraphrase_recall_at_5"]
            >= THRESHOLDS["paraphrase_recall_at_5"]
        ),
        "compensation_exact_match": (
            summary["compensation"]["exact_match_rate"]
            >= THRESHOLDS["compensation_exact_match"]
        ),
        "refusal_rate": summary["refusal"]["refusal_rate"] >= THRESHOLDS["refusal_rate"],
        "refusal_status_accuracy": (
            summary["refusal"]["status_accuracy"]
            >= THRESHOLDS["refusal_status_accuracy"]
        ),
        "false_answer_count": (
            summary["refusal"]["false_answer_count"] <= THRESHOLDS["false_answer_count"]
        ),
    }
    if use_vector:
        summary["gates"]["vector_channel_available"] = vector_enabled
    if parse_fidelity is not None:
        summary["gates"]["parse_clause_id_match"] = (
            parse_fidelity["clause_id_match_rate"]
            >= THRESHOLDS["parse_clause_id_match_rate"]
        )
        summary["gates"]["parse_page_match"] = (
            parse_fidelity["page_match_rate"] >= THRESHOLDS["parse_page_match_rate"]
        )
        summary["gates"]["parse_text_match"] = (
            parse_fidelity["text_match_rate"] >= THRESHOLDS["parse_text_match_rate"]
        )
        summary["gates"]["parse_table_match"] = (
            parse_fidelity["table_match_rate"] >= THRESHOLDS["parse_table_match_rate"]
        )
    if end_to_end is not None:
        summary["gates"]["end_to_end_citation"] = end_to_end["citation_exact"] == 1
        summary["gates"]["end_to_end_scanned_rejected"] = (
            end_to_end["scanned_rejected"] == 1
            and end_to_end["scanned_left_no_document"] == 1
        )
        summary["gates"]["end_to_end_unauthorized_refused"] = (
            end_to_end["unauthorized_refused"] == 1
        )
    summary["passed"] = all(summary["gates"].values())
    return {
        "summary": summary,
        "clause_qa": clause_records,
        "compensation": calculation_records,
        "refusals": refusal_records,
        "hard_cases": hard_records,
        "paraphrases": paraphrase_records,
        "parse_fidelity": parse_fidelity,
        "end_to_end": end_to_end,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--with-vector", action="store_true", help="Enable the local vector channel")
    parser.add_argument(
        "--mode",
        choices=MODES,
        default=MODE_PARSED,
        help="parsed=渲染文件走解析入库（默认）；gold=直接用金标入库作对照",
    )
    parser.add_argument("--output", type=Path, default=REPORT_PATH)
    args = parser.parse_args()

    report = run_evaluation(use_vector=args.with_vector, mode=args.mode)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    print(f"report: {args.output.relative_to(ROOT) if args.output.is_relative_to(ROOT) else args.output}")
    return 0 if report["summary"]["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
