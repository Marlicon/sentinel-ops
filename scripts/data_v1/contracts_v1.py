"""合同数据进项目一：组装 24 份主合同 + 13 份补充协议的版本/条款/SLA/赔付结构化表。

数据口径（2026-12-21 更新：合同以新文本为准）：
- 全部 37 个版本（24 主合同 + 13 补充协议）统一由 ``corpus.contracts.specs`` /
  ``specs_v1`` 的新文本确定性渲染：24 份主合同各 20 条 200 款 + 8 张表，13 份
  补充协议各 6 条 27 款；
- 不再读取旧 ``data/contracts.sqlite`` 的 23 个旧锚点版本（旧文本 35/8 款）；
- contract_sla_term / contract_penalty_tier 为「每版生效快照」：继承前版，应用补充
  协议显式变更；月度可用性目标变化时，赔付阶梯边界按 目标、目标-0.50、目标-1.00
  同式重算（档位比例/说明仍来自主合同表 2）。
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import sys
import tempfile
from collections import defaultdict
from datetime import date
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from corpus.contracts.render import render_document  # noqa: E402
from corpus.contracts.specs import build_documents  # noqa: E402
from corpus.contracts.specs_v1 import V1_NEW_SEEDS, build_new_documents  # noqa: E402

from .generate_core import all_doc_seed_info  # noqa: E402

STORAGE_PREFIX = "contracts/v1/"
NEW_DOC_CREATED_AT = "2026-12-21 10:00:00"

TERM_NAMES = {
    "monthly_availability": "月度可用性目标",
    "p1_response": "P1 响应时限",
    "p1_recovery": "P1 恢复时限",
    "p2_response": "P2 响应时限",
    "p3_response": "P3 响应时限",
    "penalty_single_incident_cap": "单次事故减免上限",
    "penalty_annual_cap": "年度累计减免上限",
}
TERM_ORDER = list(TERM_NAMES)
TERM_CYCLE = {
    "monthly_availability": "自然月",
    "p1_response": "单次事件", "p1_recovery": "单次事件",
    "p2_response": "单次事件", "p3_response": "单次事件",
    "penalty_single_incident_cap": "单次事故",
    "penalty_annual_cap": "年度累计",
}
TERM_UNIT = {
    "monthly_availability": "%", "p1_response": "分钟", "p1_recovery": "分钟",
    "p2_response": "分钟", "p3_response": "分钟",
    "penalty_single_incident_cap": "%", "penalty_annual_cap": "%",
}
_LABEL_TO_TERM = {
    "月度可用性": "monthly_availability",
    "P1 响应时限": "p1_response",
    "P1 恢复时限": "p1_recovery",
    "P2 响应时限": "p2_response",
    "P3 响应时限": "p3_response",
}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sha_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _dump_json(obj: object) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _duration_minutes(value_text: str) -> Decimal:
    """把 '15 分钟' / '2 小时' 统一换算成分钟数值。"""
    match = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*(分钟|小时)", value_text)
    if not match:
        raise ValueError(f"无法解析时限: {value_text!r}")
    number = Decimal(match.group(1))
    unit = match.group(2)
    return number * 60 if unit == "小时" else number


def _parse_sla_table(table: dict) -> tuple[dict, dict[int, str]]:
    """解析「表 1 服务级别指标（SLA）」返回 term_code -> term dict。"""
    rows = table.get("rows") or []
    if not rows:
        raise ValueError("SLA table has no rows")
    terms: dict[str, dict] = {}
    for row in rows[1:]:
        if not row or len(row) < 2:
            continue
        label = str(row[0]).strip()
        code = _LABEL_TO_TERM.get(label)
        if not code:
            continue
        value_text = str(row[1]).strip()
        cycle = str(row[2]).strip() if len(row) > 2 and row[2] else TERM_CYCLE[code]
        if code == "monthly_availability":
            number = Decimal(value_text.replace("%", "").strip())
            unit = "%"
        else:
            number = _duration_minutes(value_text)
            unit = "分钟"
        terms[code] = {
            "term_code": code,
            "term_name": TERM_NAMES[code],
            "value_text": value_text,
            "value_num": number,
            "unit": unit,
            "cycle": cycle,
        }
    missing = [code for code in ("monthly_availability", "p1_response", "p1_recovery", "p2_response", "p3_response") if code not in terms]
    if missing:
        raise ValueError(f"SLA table missing terms: {missing}")
    return terms, {}


def _parse_sla_cycles(table: dict) -> dict[str, str]:
    cycles: dict[str, str] = {}
    for row in (table.get("rows") or [])[1:]:
        code = _LABEL_TO_TERM.get(str(row[0]).strip())
        if code and len(row) > 2 and row[2]:
            cycles[code] = str(row[2]).strip()
    return cycles


def _parse_penalty_table(table: dict) -> list[dict]:
    """返回 4 档：reduction_pct / note / original_label（按 tier_order 1..4）。"""
    tiers: list[dict] = []
    for row in (table.get("rows") or [])[1:]:
        if len(row) < 2:
            continue
        pct_text = str(row[1]).strip().replace("%", "")
        tiers.append({
            "reduction_pct": Decimal(pct_text),
            "note": str(row[2]).strip() if len(row) > 2 else "",
            "original_label": str(row[0]).strip(),
        })
    if len(tiers) != 4:
        raise ValueError(f"penalty table expected 4 tiers, got {len(tiers)}: {tiers}")
    if tiers[0]["reduction_pct"] != Decimal("0"):
        raise ValueError(f"first penalty tier should be 0%, got {tiers[0]}")
    return tiers


def _read_caps(clauses: list[dict]) -> dict[str, dict]:
    clause = next((c for c in clauses if c["clause_no"] == "6.2"), None)
    if clause is None:
        raise ValueError("clause 6.2 (penalty caps) not found")
    text = clause["text"]
    m1 = re.search(r"单次事故减免不超过当月服务费的\s*([0-9]+(?:\.[0-9]+)?)%", text)
    m2 = re.search(r"年度累计不超过\s*([0-9]+(?:\.[0-9]+)?)%", text)
    if not m1 or not m2:
        raise ValueError(f"cannot parse penalty caps from clause 6.2: {text!r}")
    return {
        "penalty_single_incident_cap": {
            "term_code": "penalty_single_incident_cap", "term_name": TERM_NAMES["penalty_single_incident_cap"],
            "value_text": f"{m1.group(1)}%", "value_num": Decimal(m1.group(1)), "unit": "%",
            "cycle": TERM_CYCLE["penalty_single_incident_cap"],
            "source_clause_no": "6.2", "source_page": clause["page"], "source_version_id": clause["version_id"],
        },
        "penalty_annual_cap": {
            "term_code": "penalty_annual_cap", "term_name": TERM_NAMES["penalty_annual_cap"],
            "value_text": f"{m2.group(1)}%", "value_num": Decimal(m2.group(1)), "unit": "%",
            "cycle": TERM_CYCLE["penalty_annual_cap"],
            "source_clause_no": "6.2", "source_page": clause["page"], "source_version_id": clause["version_id"],
        },
    }


def _tiers_from_target(target: Decimal, base_tiers: list[dict], base_version_id: str,
                       base_table_page: int, target_source_version: str, target_source_page: int,
                       target_source_clause: str) -> list[dict]:
    band1 = target - Decimal("0.50")
    band2 = target - Decimal("1.00")
    specs = [
        (1, target, Decimal("100.00"), 1, 1, f"A ≥ {target:.2f}%"),
        (2, band1, target, 1, 0, f"{band1:.2f}% ≤ A < {target:.2f}%"),
        (3, band2, band1, 1, 0, f"{band2:.2f}% ≤ A < {band1:.2f}%"),
        (4, Decimal("0.00"), band2, 1, 0, f"A < {band2:.2f}%"),
    ]
    out: list[dict] = []
    # 若目标未改，来源页码为置放阶梯表的主合同表 2 页码；改了目标，来源指向改目标的条款。
    source_version_id = base_version_id if target_source_version == base_version_id else target_source_version
    source_page = base_table_page if target_source_version == base_version_id else target_source_page
    for idx, (tier_order, amin, amax, lower, upper, label) in enumerate(specs):
        base = base_tiers[idx]
        out.append({
            "tier_order": tier_order,
            "availability_min": amin,
            "availability_max": amax,
            "lower_inclusive": lower,
            "upper_inclusive": upper,
            "reduction_pct": base["reduction_pct"],
            "note": base["note"],
            "range_label": label,
            "source_page": source_page,
            "source_version_id": source_version_id,
        })
    return out


def _apply_change(terms: dict[str, dict], text: str, version_id: str, clause_no: str, page: int) -> bool:
    """把补充协议显式变更应用到 terms（原地）。返回是否改动。"""
    changed = False
    m = re.search(r"月度可用性目标值由\s*([0-9]+(?:\.[0-9]+)?)%\s*调整为\s*([0-9]+(?:\.[0-9]+)?)%", text)
    if m:
        new = Decimal(m.group(2))
        terms["monthly_availability"].update({
            "value_text": f"{new:.2f}%", "value_num": new, "unit": "%", "cycle": "自然月",
            "source_clause_no": clause_no, "source_page": page, "source_version_id": version_id,
        })
        changed = True
    m = re.search(r"P1\s*响应时限由\s*(.+?)\s*调整为\s*(.+?)，自", text)
    if m:
        new_text = m.group(2).strip()
        terms["p1_response"].update({
            "value_text": new_text, "value_num": _duration_minutes(new_text), "unit": "分钟",
            "cycle": TERM_CYCLE["p1_response"], "source_clause_no": clause_no,
            "source_page": page, "source_version_id": version_id,
        })
        changed = True
    m = re.search(r"单次事故减免上限由\s*([0-9]+(?:\.[0-9]+)?)%\s*调整为\s*([0-9]+(?:\.[0-9]+)?)%", text)
    if m:
        new = Decimal(m.group(2))
        terms["penalty_single_incident_cap"].update({
            "value_text": f"{new}%", "value_num": new, "unit": "%",
            "cycle": TERM_CYCLE["penalty_single_incident_cap"], "source_clause_no": clause_no,
            "source_page": page, "source_version_id": version_id,
        })
        changed = True
    m = re.search(r"年度累计减免上限由\s*([0-9]+(?:\.[0-9]+)?)%\s*调整为\s*([0-9]+(?:\.[0-9]+)?)%", text)
    if m:
        new = Decimal(m.group(2))
        terms["penalty_annual_cap"].update({
            "value_text": f"{new}%", "value_num": new, "unit": "%",
            "cycle": TERM_CYCLE["penalty_annual_cap"], "source_clause_no": clause_no,
            "source_page": page, "source_version_id": version_id,
        })
        changed = True
    return changed


def _sort_versions(versions: list[dict]) -> list[dict]:
    def key(v: dict) -> tuple[str, int]:
        m = re.search(r"(\d+)", v["version"])
        return (v["effective_from"], int(m.group(1)) if m else 0)
    return sorted(versions, key=key)


def build_contract_tables(out_dir: Path) -> tuple[dict[str, list[dict]], dict]:
    """返回 5 张合同表 + 原文文件清单。37 份合同统一按新文本规格渲染到 out_dir。"""
    files_dir = out_dir / "contract_files"
    files_dir.mkdir(parents=True, exist_ok=True)
    seed_info = all_doc_seed_info()
    by_contract_no = {info["contract_no"]: info for info in seed_info.values()}

    docs = sorted(
        [*build_documents(), *build_new_documents()],
        key=lambda item: (item.contract_no, item.version),
    )
    if len(docs) != 37:
        raise AssertionError(f"expected 37 contract versions (24 main + 13 supplement), got {len(docs)}")

    documents: list[dict] = []
    documents_by_no: dict[str, dict] = {}
    versions: list[dict] = []
    clauses: list[dict] = []
    with tempfile.TemporaryDirectory(prefix="contracts-v1-") as tmp:
        tmp_path = Path(tmp)
        for doc in docs:
            info = by_contract_no.get(doc.contract_no)
            if info is None:
                raise AssertionError(f"contract seed info missing: {doc.contract_no}")
            assert info["seed"].customer_id == doc.customer_id, (
                doc.contract_no, info["seed"].customer_id, doc.customer_id
            )
            if doc.doc_type == "MAIN":
                assert doc.effective_from == info["start"].isoformat()
                assert doc.effective_to == info["seed"].end
            result = render_document(doc, tmp_path)
            dest = files_dir / doc.file_name
            shutil.copy2(result.path, dest)
            sha = _sha256(dest)
            version_id = "ver-" + _sha_text(f"{doc.contract_no}|{doc.version}")[:12]
            document_id = "doc-" + _sha_text(doc.contract_no)[:12]
            assert version_id not in {v["version_id"] for v in versions}
            if doc.contract_no not in documents_by_no:
                document = {
                    "document_id": document_id, "contract_no": doc.contract_no,
                    "enterprise_id": doc.customer_id, "customer_name": doc.customer_name,
                    "doc_type": "MAIN", "confidentiality": doc.confidentiality,
                    "tenant": "default", "created_at": NEW_DOC_CREATED_AT,
                    "updated_at": NEW_DOC_CREATED_AT,
                }
                documents.append(document)
                documents_by_no[doc.contract_no] = document
            else:
                assert documents_by_no[doc.contract_no]["document_id"] == document_id
            table_rows = []
            for article in doc.articles:
                if article.table is None:
                    continue
                table = article.table
                table_rows.append({
                    "caption": table.caption,
                    "page": result.table_pages[table.key],
                    "rows": [list(table.header), *[list(r) for r in table.rows]],
                })
            versions.append({
                "version_id": version_id, "document_id": document_id, "contract_no": doc.contract_no,
                "version": doc.version, "doc_type": doc.doc_type, "effective_from": doc.effective_from,
                "effective_to": doc.effective_to, "page_count": result.page_count,
                "source_path": STORAGE_PREFIX + doc.file_name, "source_name": doc.file_name,
                "sha256": sha, "tables_json": _dump_json(table_rows),
            })
            sort_key = 0
            for article in doc.articles:
                for clause in article.clauses:
                    sort_key += 1
                    clauses.append({
                        "clause_id": f"{version_id}:{clause.clause_id}", "version_id": version_id,
                        "clause_no": clause.clause_id, "article_no": article.no,
                        "article_title": article.title, "text": clause.text,
                        "page": result.clause_pages[clause.clause_id], "sort_key": sort_key,
                        "raw_label": "", "confidence": Decimal("1.0"),
                    })

    # 唯一性检查
    assert len({c["clause_id"] for c in clauses}) == len(clauses)
    assert len({(c["version_id"], c["clause_no"]) for c in clauses}) == len(clauses)
    for c in clauses:
        if isinstance(c["confidence"], Decimal):
            c["confidence"] = c["confidence"].quantize(Decimal("0.0001"))

    # ---- 版本生效快照：SLA 参数 + 赔付阶梯 ----
    clauses_by_version: dict[str, list[dict]] = defaultdict(list)
    for c in clauses:
        clauses_by_version[c["version_id"]].append(c)
    for c in clauses_by_version.values():
        c.sort(key=lambda x: (x["sort_key"], x["clause_no"]))
    versions_by_contract: dict[str, list[dict]] = defaultdict(list)
    for v in versions:
        versions_by_contract[v["contract_no"]].append(v)

    sla_terms: list[dict] = []
    penalty_tiers: list[dict] = []
    term_id = 0
    tier_id = 0
    for contract_no in sorted(versions_by_contract):
        contract_versions = _sort_versions(versions_by_contract[contract_no])
        base = next(v for v in contract_versions if v["doc_type"] == "MAIN")
        base_tables = json.loads(base["tables_json"] or "[]")
        sla_table = next(t for t in base_tables if "服务级别指标" in str(t.get("caption", "")) or "SLA" in str(t.get("caption", "")).upper())
        penalty_table = next(t for t in base_tables if "减免阶梯" in str(t.get("caption", "")) or "赔付" in str(t.get("caption", "")))
        base_terms, _ = _parse_sla_table(sla_table)
        base_cycles = _parse_sla_cycles(sla_table)
        base_terms_page = int(sla_table["page"])
        # table 1 的来源条款：解析结果有 clause_no 则用，否则按锚点约定 4.1。
        table_clause_no = str(sla_table.get("clause_no") or "4.1")
        for code, term in base_terms.items():
            term.update({
                "source_clause_no": table_clause_no, "source_page": base_terms_page,
                "source_version_id": base["version_id"], "cycle": base_cycles.get(code, term["cycle"]),
            })
        caps = _read_caps(clauses_by_version[base["version_id"]])
        base_all_terms = {**base_terms, **caps}
        assert set(base_all_terms) == set(TERM_ORDER), set(base_all_terms)
        base_tiers = _parse_penalty_table(penalty_table)
        base_penalty_page = int(penalty_table["page"])
        # 校验原文阶梯的 reduction 与由目标推导的档位边界一致（防止解析错表）
        base_target = base_all_terms["monthly_availability"]["value_num"]
        derived_base = _tiers_from_target(base_target, base_tiers, base["version_id"], base_penalty_page,
                                          base["version_id"], base_terms_page, table_clause_no)
        for i, (row, orig) in enumerate(zip(derived_base, base_tiers)):
            # 原文 label 允许空格差异；数值边界必须一致。
            nums = [Decimal(x) for x in re.findall(r"[0-9]+(?:\.[0-9]+)?", orig["original_label"])]
            expected = [row["availability_min"]] if i == 0 else ([row["availability_min"], row["availability_max"]] if i in (1, 2) else [row["availability_max"]])
            if nums != expected:
                raise AssertionError(f"penalty tier label mismatch {contract_no} tier{i}: {orig['original_label']} vs {expected}")

        current_terms = {code: dict(base_all_terms[code]) for code in TERM_ORDER}
        for v in contract_versions:
            vid = v["version_id"]
            if v["doc_type"] == "SUPPLEMENT":
                for cl in clauses_by_version[vid]:
                    _apply_change(current_terms, cl["text"], vid, cl["clause_no"], cl["page"])
            for code in TERM_ORDER:
                term = current_terms[code]
                term_id += 1
                sla_terms.append({
                    "id": term_id, "contract_no": contract_no, "version_id": vid,
                    "term_code": code, "term_name": TERM_NAMES[code],
                    "value_text": term["value_text"], "value_num": Decimal(term["value_num"]).quantize(Decimal("0.01")),
                    "unit": term["unit"], "cycle": term["cycle"],
                    "source_clause_no": term["source_clause_no"], "source_page": int(term["source_page"]),
                    "source_version_id": term["source_version_id"],
                })
            target_src = current_terms["monthly_availability"]
            tiers = _tiers_from_target(
                target_src["value_num"], base_tiers, base["version_id"], base_penalty_page,
                target_src["source_version_id"], int(target_src["source_page"]), target_src["source_clause_no"],
            )
            for tier in tiers:
                tier_id += 1
                penalty_tiers.append({
                    "id": tier_id, "contract_no": contract_no, "version_id": vid,
                    "tier_order": tier["tier_order"],
                    "availability_min": tier["availability_min"].quantize(Decimal("0.01")),
                    "availability_max": tier["availability_max"].quantize(Decimal("0.01")),
                    "lower_inclusive": tier["lower_inclusive"], "upper_inclusive": tier["upper_inclusive"],
                    "reduction_pct": tier["reduction_pct"].quantize(Decimal("0.01")),
                    "note": tier["note"], "range_label": tier["range_label"],
                    "source_page": tier["source_page"], "source_version_id": tier["source_version_id"],
                })

    documents.sort(key=lambda d: d["contract_no"])
    versions.sort(key=lambda v: (v["contract_no"], v["version_id"]))
    clauses.sort(key=lambda c: (c["version_id"], c["sort_key"]))

    file_manifest = []
    for path in sorted(files_dir.iterdir()):
        if not path.is_file():
            continue
        file_manifest.append({"file": path.name, "bytes": path.stat().st_size, "sha256": _sha256(path)})

    tables = {
        "contract_document": documents,
        "contract_version": versions,
        "contract_clause": clauses,
        "contract_sla_term": sla_terms,
        "contract_penalty_tier": penalty_tiers,
    }
    meta = {
        "contract_files": file_manifest,
        "contract_documents": len(documents),
        "contract_versions": len(versions),
        "main_versions": sum(1 for v in versions if v["doc_type"] == "MAIN"),
        "supplement_versions": sum(1 for v in versions if v["doc_type"] == "SUPPLEMENT"),
        "new_main_documents": len(V1_NEW_SEEDS),
        "clause_count": len(clauses),
        "sla_term_rows": len(sla_terms),
        "penalty_tier_rows": len(penalty_tiers),
    }
    return tables, meta
