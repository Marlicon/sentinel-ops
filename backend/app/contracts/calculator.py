"""Deterministic contract compensation estimates grounded in applicable clauses.

表格角色、列语义、区间写法、上限条款与公式条款的识别全部走
``app.contracts.field_mapping`` 里的显式配置（见该文件顶部「为什么是配置」的说明）。
识别不到时一律走既有的澄清/拒绝语义，不猜测、不编造。
"""

from __future__ import annotations

import calendar
import re
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

from app.contracts.data_source import get_contract_activity
from app.contracts.field_mapping import resolve_mapping
from app.contracts.retrieval import ContractPrincipal, search_contract_clauses
from app.contracts.store import ContractStore

_NUMBER = r"(\d+(?:\.\d+)?)"
_PERCENT = rf"{_NUMBER}\s*%"
_MONEY = Decimal("0.01")
_CELL_SEPARATOR = " | "


def _decimal(value: str) -> Decimal | None:
    match = re.search(_NUMBER, value)
    return Decimal(match.group(1)) if match else None


def _note(notes: list[str] | None, message: str) -> None:
    """记录一条识别/解析告警；调用方负责把它放进返回结果的 notes。"""
    if notes is not None and message not in notes:
        notes.append(message)


# ---------------------------------------------------------------------------
# 表格规范化：citation -> (表头行, 数据行)
# ---------------------------------------------------------------------------


def _table_rows(citation: dict[str, Any]) -> list[list[str]]:
    """表格行：优先用结构化 rows，其次把检索拼好的 text 按 " | " 拆回单元格。"""
    rows = citation.get("rows")
    if isinstance(rows, list) and rows and all(isinstance(row, (list, tuple)) for row in rows):
        return [[str(cell) for cell in row] for row in rows]
    result: list[list[str]] = []
    for line in (citation.get("text") or "").splitlines():
        if not line.strip():
            continue
        result.append([cell.strip() for cell in line.split(_CELL_SEPARATOR)])
    return result


def _table_caption(citation: dict[str, Any]) -> str:
    return str(citation.get("table_caption") or citation.get("caption") or "")


def _row_has_percent(row: list[str]) -> bool:
    return any(re.search(_PERCENT, cell) for cell in row)


def _normalize_table(citation: dict[str, Any]) -> tuple[list[str], list[list[str]]] | None:
    """规范成「表头行 + 数据行」。

    - 丢弃空行与单格标题行（表格上方残留的说明行不是表头）；
    - 首行含百分比即视为数据行（无表头的表格），否则首行当表头。
    """
    rows = [row for row in _table_rows(citation) if any(cell.strip() for cell in row)]
    while len(rows) > 1 and sum(1 for cell in rows[0] if cell.strip()) < 2:
        rows = rows[1:]
    if not rows:
        return None
    if _row_has_percent(rows[0]):
        return [], rows
    return rows[0], rows[1:]


def _column_index(
    header: list[str],
    synonyms: list[str],
    *,
    exclude: int | None = None,
) -> int | None:
    for index, cell in enumerate(header):
        if exclude is not None and index == exclude:
            continue
        if any(synonym in cell for synonym in synonyms):
            return index
    return None


def _table_has_role(
    role_config: dict[str, Any],
    header: list[str],
    data: list[list[str]],
    caption: str,
) -> bool:
    """角色识别：看表头/caption/首列与数据行的语义词，不看 caption 序号。"""
    head_text = " ".join([caption, *header])
    first_column = " ".join(row[0] for row in data if row)
    header_any = role_config.get("header_any") or []
    if header_any and not any(
        keyword in head_text or keyword in first_column for keyword in header_any
    ):
        return False
    data_any = role_config.get("data_any") or []
    if data_any:
        body = " ".join(cell for row in data for cell in row).lower()
        if not any(keyword.lower() in body for keyword in data_any):
            return False
    min_percent_rows = int(role_config.get("min_percent_rows") or 0)
    return not (
        min_percent_rows and sum(1 for row in data if _row_has_percent(row)) < min_percent_rows
    )


def _role_tables(
    citations: list[dict[str, Any]],
    role: str,
    mapping: dict[str, Any],
) -> list[tuple[dict[str, Any], list[str], list[list[str]]]]:
    role_config = mapping["table_roles"][role]
    matched: list[tuple[dict[str, Any], list[str], list[list[str]]]] = []
    for citation in citations:
        if citation.get("source_type") != "table":
            continue
        normalized = _normalize_table(citation)
        if normalized is None:
            continue
        header, data = normalized
        if _table_has_role(role_config, header, data, _table_caption(citation)):
            matched.append((citation, header, data))
    return matched


# ---------------------------------------------------------------------------
# 可用性目标
# ---------------------------------------------------------------------------


def _percent_value(cell: str) -> Decimal | None:
    match = re.search(_PERCENT, cell)
    return Decimal(match.group(1)) if match else None


def _extract_target(
    header: list[str],
    data: list[list[str]],
    mapping: dict[str, Any],
) -> Decimal | None:
    metric_index = _column_index(header, mapping["columns"]["metric"])
    if metric_index is None:
        metric_index = 0
    target_index = _column_index(header, mapping["columns"]["target"], exclude=metric_index)
    keywords = mapping["availability_metric_keywords"]
    for row in data:
        if len(row) <= metric_index:
            continue
        metric_cell = row[metric_index]
        if not any(keyword.lower() in metric_cell.lower() for keyword in keywords):
            continue
        if target_index is not None and target_index < len(row):
            value = _percent_value(row[target_index])
            if value is None:
                value = _decimal(row[target_index])
            if value is not None:
                return value
        for cell in row[metric_index + 1:]:
            value = _percent_value(cell)
            if value is not None:
                return value
    return None


def _availability_target(
    citations: list[dict[str, Any]],
    *,
    contract_no: str | None = None,
    notes: list[str] | None = None,
) -> tuple[Decimal | None, dict | None]:
    mapping = resolve_mapping(contract_no)
    for citation, header, data in _role_tables(citations, "sla_target", mapping):
        target = _extract_target(header, data, mapping)
        if target is None:
            _note(
                notes,
                f"表「{_table_caption(citation)}」识别为 SLA 目标表，但未找到可用性目标行。",
            )
            continue

        changes = sorted(
            (
                item for item in citations
                if item.get("version_type") == "SUPPLEMENT"
                and any(
                    trigger in (item.get("text") or "")
                    for trigger in mapping["supplements"]["target_change_trigger"]
                )
            ),
            key=lambda item: item.get("authority_order", -1),
        )
        if changes:
            match = re.search(mapping["supplements"]["target_change_pattern"], changes[-1]["text"])
            if match:
                target = Decimal(match.group(2))
                return target, changes[-1]
        return target, citation
    _note(notes, "未识别到 SLA/可用性目标表（表头或首列缺少指标类词，或数据行没有可用性行）。")
    return None, None


# ---------------------------------------------------------------------------
# 赔付阶梯
# ---------------------------------------------------------------------------


def _alternation(values: list[str]) -> str:
    """按长度降序拼成非捕获组：长写法优先，且不引入额外捕获组。"""
    return "(?:" + "|".join(re.escape(value) for value in sorted(values, key=len, reverse=True)) + ")"


def _classify_operator(
    operator: str,
    intervals: dict[str, Any],
    *,
    inverted: bool,
) -> tuple[str, bool] | None:
    """把写法归类成 (lower|upper, 是否含端点)。

    ``inverted`` 用于「数字在左、变量在右」的写法（``99.0%≤A`` 实际是 A≥99.0%）。
    中文措辞（不低于/低于/以上/以下）不反转。
    """
    for key, side, inclusive in (
        ("lower_inclusive", "lower", True),
        ("lower_exclusive", "lower", False),
        ("upper_inclusive", "upper", True),
        ("upper_exclusive", "upper", False),
    ):
        if operator in intervals[key]:
            if inverted:
                side = "upper" if side == "lower" else "lower"
            return side, inclusive
    return None


def _parse_interval(
    text: str,
    intervals: dict[str, Any],
) -> tuple[Decimal | None, bool, Decimal | None, bool] | None:
    """解析区间写法，返回 (下界, 下界含端点, 上界, 上界含端点)；解析不出返回 None。

    支持（至少）：
    ``A≥99.5%`` / ``99.5%≤A`` / ``A<99%`` / ``A 低于 99%`` / ``不低于 99.9%`` /
    ``99.0%~99.5%`` / ``99.0%≤A<99.5%`` / ``99.9% 以上``。
    """
    if not text or not text.strip():
        return None
    compact = text
    for source, target in (
        ("％", "%"),
        ("＜", "<"),
        ("＞", ">"),
        ("≦", "<="),
        ("≧", ">="),
        ("≤", "<="),
        ("≥", ">="),
    ):
        compact = compact.replace(source, target)
    compact = re.sub(r"\s+", "", compact)
    if "%" not in compact:
        return None

    number = rf"{_NUMBER}%?"
    operators = _alternation(
        intervals["lower_inclusive"]
        + intervals["lower_exclusive"]
        + intervals["upper_inclusive"]
        + intervals["upper_exclusive"]
    )
    variable = _alternation(intervals["variable"])
    separators = _alternation(intervals["range_separators"])

    two_sided = re.search(
        rf"{number}({operators}){variable}({operators}){number}%",
        compact,
    )
    if two_sided:
        low = Decimal(two_sided.group(1))
        first = _classify_operator(two_sided.group(2), intervals, inverted=True)
        second = _classify_operator(two_sided.group(3), intervals, inverted=False)
        high = Decimal(two_sided.group(4))
        if first is None or second is None or first[0] != "lower" or second[0] != "upper":
            return None
        return low, first[1], high, second[1]

    ranged = re.search(rf"{number}{separators}{number}%", compact)
    if ranged:
        return (
            Decimal(ranged.group(1)),
            bool(intervals.get("range_lower_inclusive", True)),
            Decimal(ranged.group(2)),
            bool(intervals.get("range_upper_inclusive", False)),
        )

    for pattern, value_group, operator_group, inverted in (
        # 变量在前：A≥99.5% / A<99% / A低于99%
        (rf"{variable}({operators}){number}%", 2, 1, False),
        # 数字在前：99.5%≤A（比较符方向需要反转）
        (rf"{number}({operators}){variable}", 1, 2, True),
        # 中文措辞在前：不低于 99.9% / 低于 99%
        (rf"({operators}){number}%", 2, 1, False),
        # 中文措辞在后：99.9% 以上 / 99% 以下
        (rf"{number}%({operators})", 1, 2, False),
    ):
        match = re.search(pattern, compact)
        if not match:
            continue
        value = Decimal(match.group(value_group))
        operator = match.group(operator_group)
        classified = _classify_operator(operator, intervals, inverted=inverted)
        if classified is None:
            continue
        side, inclusive = classified
        if side == "lower":
            return value, inclusive, None, False
        return None, False, value, inclusive
    return None


def _interval_matches(
    interval: tuple[Decimal | None, bool, Decimal | None, bool],
    availability: Decimal,
) -> bool:
    lower, lower_inclusive, upper, upper_inclusive = interval
    return not (
        (lower is not None and (availability < lower or (availability == lower and not lower_inclusive)))
        or (upper is not None and (availability > upper or (availability == upper and not upper_inclusive)))
    )


def _penalty_rate(
    availability: Decimal,
    citations: list[dict[str, Any]],
    *,
    contract_no: str | None = None,
    notes: list[str] | None = None,
) -> tuple[Decimal | None, dict | None]:
    mapping = resolve_mapping(contract_no)
    intervals = mapping["intervals"]
    first_table: dict | None = None
    for citation, header, data in _role_tables(citations, "penalty_tier", mapping):
        if first_table is None:
            first_table = citation
        caption = _table_caption(citation)
        range_index = _column_index(header, mapping["columns"]["range"])
        if range_index is None:
            range_index = 0
        rate_index = _column_index(header, mapping["columns"]["rate"], exclude=range_index)
        if rate_index is None:
            # 表头识别不出比例列时按固定列序回退：区间列之外的第一列
            rate_index = 1 if range_index == 0 else 0
        # 先把整张表解析完再匹配：解析不了的行必须记进 notes，不能因为提前命中而静默丢弃
        parsed_rows: list[tuple[tuple[Decimal | None, bool, Decimal | None, bool], Decimal]] = []
        for row in data:
            if len(row) <= range_index:
                _note(notes, f"赔付阶梯表「{caption}」有一行缺少区间列，已跳过：{row}")
                continue
            interval = _parse_interval(row[range_index], intervals)
            if interval is None:
                _note(
                    notes,
                    f"赔付阶梯表「{caption}」有一行区间无法解析，已跳过：{row[range_index]!r}",
                )
                continue
            if rate_index is None or len(row) <= rate_index:
                _note(notes, f"赔付阶梯表「{caption}」有一行缺少赔付比例列，已跳过：{row}")
                continue
            rate = _decimal(row[rate_index])
            if rate is None:
                _note(
                    notes,
                    f"赔付阶梯表「{caption}」有一行赔付比例无法解析，已跳过：{row[rate_index]!r}",
                )
                continue
            parsed_rows.append((interval, rate))
        for interval, rate in parsed_rows:
            if _interval_matches(interval, availability):
                return rate, citation
    if first_table is None:
        _note(notes, "未识别到赔付阶梯表（缺少赔付类表头，或含百分比区间的行不足两行）。")
    else:
        _note(notes, f"赔付阶梯表「{_table_caption(first_table)}」没有命中实际可用性的档位。")
    return None, first_table


# ---------------------------------------------------------------------------
# 上限条款
# ---------------------------------------------------------------------------


def _cap_value(
    text: str,
    scope_keywords: list[str],
    caps_config: dict[str, Any],
) -> Decimal | None:
    window = int(caps_config.get("window") or 48)
    for scope in scope_keywords:
        for match in re.finditer(re.escape(scope), text):
            segment = text[match.start(): match.start() + window]
            segment = re.split(r"[。；;\n]", segment)[0]
            # 逗号前若已经有百分比，就停在逗号：避免把下一句的上限读进来
            head = re.split(r"[,，]", segment, maxsplit=1)[0]
            if re.search(_PERCENT, head):
                segment = head
            if not any(keyword in segment for keyword in caps_config["cap_keywords"]):
                continue
            number = re.search(_PERCENT, segment)
            if number:
                return Decimal(number.group(1))
    return None


def _caps(
    citations: list[dict[str, Any]],
    *,
    contract_no: str | None = None,
    notes: list[str] | None = None,
) -> tuple[Decimal, Decimal, dict] | None:
    mapping = resolve_mapping(contract_no)
    caps_config = mapping["caps"]
    single_cap: Decimal | None = None
    annual_cap: Decimal | None = None
    base: dict | None = None
    annual_citation: dict | None = None

    for citation in citations:
        if citation.get("source_type") != "clause":
            continue
        text = citation.get("text") or ""
        if single_cap is None:
            value = _cap_value(text, caps_config["single_scope"], caps_config)
            if value is not None:
                single_cap, base = value, citation
        if annual_cap is None:
            value = _cap_value(text, caps_config["annual_scope"], caps_config)
            if value is not None:
                annual_cap, annual_citation = value, citation
        if single_cap is not None and annual_cap is not None:
            break

    if single_cap is None or annual_cap is None or base is None:
        _note(
            notes,
            "未定位到同时含范围词（单次/年度累计）、上限词与百分比的上限条款。",
        )
        return None
    if annual_citation is not base:
        _note(
            notes,
            f"单次上限与年度上限来自不同条款（{base.get('clause_no')} / "
            f"{(annual_citation or {}).get('clause_no')}）。",
        )

    changes = sorted(
        (
            item for item in citations
            if item.get("version_type") == "SUPPLEMENT"
            and any(
                trigger in (item.get("text") or "")
                for trigger in mapping["supplements"]["cap_change_trigger"]
            )
        ),
        key=lambda item: item.get("authority_order", -1),
    )
    if changes:
        amended = re.search(mapping["supplements"]["annual_cap_pattern"], changes[-1]["text"])
        if amended:
            annual_cap = Decimal(amended.group(2))
        amended_single = re.search(
            mapping["supplements"]["single_cap_pattern"], changes[-1]["text"]
        )
        if amended_single:
            single_cap = Decimal(amended_single.group(2))
        base = changes[-1]
    return single_cap, annual_cap, base


# ---------------------------------------------------------------------------
# 可用性公式引用
# ---------------------------------------------------------------------------


def _availability_formula(
    citations: list[dict[str, Any]],
    *,
    contract_no: str | None = None,
    notes: list[str] | None = None,
) -> dict | None:
    """按关键词定位公式条款；引用里保留条款号与页码。"""
    mapping = resolve_mapping(contract_no)
    formula = mapping["formula"]
    for citation in citations:
        if citation.get("source_type") != "clause":
            continue
        text = citation.get("text") or ""
        if any(keyword in text for keyword in formula["subject_any"]) and any(
            keyword in text for keyword in formula["detail_any"]
        ):
            return citation
    _note(notes, "未定位到可用性计算公式条款（缺少可用性/统计周期等关键词）。")
    return None


def calculate_contract_compensation(
    contract_no: str,
    business_date: str,
    unavailable_minutes: int | None,
    principal: ContractPrincipal,
    *,
    store: ContractStore | None = None,
    snapshot_path: str | Path | None = None,
) -> dict[str, Any]:
    """Estimate a single-month service credit; ambiguous annual-cap basis requires clarification."""
    try:
        day = date.fromisoformat(business_date)
    except ValueError as exc:
        raise ValueError("business_date must be an ISO date (YYYY-MM-DD)") from exc

    if not contract_no.strip():
        return {
            "status": "NEEDS_INPUT",
            "message": "请先选择合同。",
            "questions": ["本次测算适用哪份合同？"],
            "citations": [],
            "ticket_refs": [],
        }

    retrieval = search_contract_clauses(
        "月度可用性目标值 不可用分钟 服务费 减免比例 单次事故 年度累计",
        day.isoformat(),
        principal,
        contract_no=contract_no,
        top_n=100,
        store=store,
        snapshot_path=snapshot_path,
        use_vector=False,
    )
    if retrieval["status"] != "OK":
        return {
            **retrieval,
            "calculations": None,
            "ticket_refs": [],
        }

    citations = retrieval["citations"]
    notes: list[str] = []
    target, target_citation = _availability_target(
        citations,
        contract_no=contract_no,
        notes=notes,
    )
    caps = _caps(citations, contract_no=contract_no, notes=notes)
    availability_formula = _availability_formula(
        citations,
        contract_no=contract_no,
        notes=notes,
    )
    if target is None or caps is None:
        return {
            "status": "NEEDS_CLARIFICATION",
            "message": "适用合同版本中缺少可确定的可用性或赔付上限条款，不能计算金额。",
            "questions": ["请确认适用的 SLA 指标表与赔付上限条款。"],
            "citations": citations,
            "ticket_refs": [],
            "calculations": None,
            "notes": notes,
        }

    first = day.replace(day=1)
    last_day = calendar.monthrange(day.year, day.month)[1]
    last = day.replace(day=last_day)
    activity = get_contract_activity(
        contract_no,
        start_date=first,
        end_date=last,
        snapshot_path=snapshot_path,
    )
    contract = activity["contract"]
    start_date = date.fromisoformat(contract["start_date"])
    end_date = date.fromisoformat(contract["end_date"])
    if not start_date <= day <= end_date:
        return {
            "status": "CONTRACT_NOT_ACTIVE",
            "message": "业务日期不在快照合同服务期限内，不能按该合同测算。",
            "citations": citations,
            "ticket_refs": [],
            "calculations": None,
        }

    ticket_refs = [
        {
            "ticket_no": ticket["ticket_no"],
            "created_at": ticket["created_at"],
            "status": ticket["status"],
            "sla_state": ticket["sla_state"],
            "sla_breached": ticket["sla_breached"],
        }
        for ticket in activity["tickets"]
    ]
    if unavailable_minutes is None:
        return {
            "status": "NEEDS_INPUT",
            "message": "快照包含工单 SLA 状态，但不含系统不可用时长；不能用 SLA 超时替代不可用分钟数。",
            "questions": ["请提供本月经确认的系统不可用分钟数（不含计划内维护）。"],
            "citations": [item for item in citations if item is target_citation],
            "ticket_refs": ticket_refs,
            "data_source": activity["data_source"],
            "ticket_summary": activity["summary"],
        }

    total_minutes = last_day * 24 * 60
    if unavailable_minutes < 0 or unavailable_minutes > total_minutes:
        return {
            "status": "INVALID_INPUT",
            "message": f"不可用分钟数必须在 0 到 {total_minutes} 之间。",
            "citations": [],
            "ticket_refs": ticket_refs,
        }

    availability = (
        Decimal(total_minutes - unavailable_minutes) * Decimal(100) / Decimal(total_minutes)
    ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    rate, rate_citation = _penalty_rate(
        availability,
        citations,
        contract_no=contract_no,
        notes=notes,
    )
    if rate is None or rate_citation is None:
        return {
            "status": "NEEDS_CLARIFICATION",
            "message": "赔付阶梯表格式无法确定性解析，未生成金额。",
            "questions": ["请核对适用版本的服务费减免阶梯表。"],
            "citations": citations,
            "ticket_refs": ticket_refs,
            "calculations": None,
            "notes": notes,
        }

    duration_months = round((end_date - start_date).days / 365.2425 * 12)
    if duration_months < 1:
        return {
            "status": "NEEDS_CLARIFICATION",
            "message": "合同服务期限不足以确定月度服务费基数。",
            "questions": ["请确认合同对应的月度服务费。"],
            "citations": citations,
            "ticket_refs": ticket_refs,
            "calculations": None,
        }
    monthly_fee = Decimal(str(contract["amount"])) / Decimal(duration_months)
    single_cap, annual_cap, cap_citation = caps
    gross_credit = monthly_fee * rate / Decimal(100)
    single_cap_amount = monthly_fee * single_cap / Decimal(100)
    preliminary = min(gross_credit, single_cap_amount).quantize(_MONEY, rounding=ROUND_HALF_UP)
    questions = [
        "合同写明年度累计比例，但未说明其计算基数；请确认基数及本年度已使用减免额后才能给出最终金额。"
    ]
    return {
        "status": "NEEDS_CLARIFICATION",
        "message": "已按可确定条款计算单次减免上限内的初步金额；年度上限口径不完整，结果不是最终应付金额。",
        "questions": questions,
        "inputs": {
            "contract_no": contract_no,
            "business_date": day.isoformat(),
            "period_start": first.isoformat(),
            "period_end": last.isoformat(),
            "unavailable_minutes": unavailable_minutes,
            "total_period_minutes": total_minutes,
            "snapshot_contract_amount": f"{Decimal(str(contract['amount'])):.2f}",
            "service_term_months": duration_months,
            "monthly_service_fee": f"{monthly_fee.quantize(_MONEY, rounding=ROUND_HALF_UP):.2f}",
            "availability_target_percent": f"{target:.2f}",
            "actual_availability_percent": f"{availability:.2f}",
            "discount_rate_percent": f"{rate:.2f}",
            "single_incident_cap_percent": f"{single_cap:.2f}",
            "annual_cap_percent": f"{annual_cap:.2f}",
        },
        "calculations": {
            "availability_formula": "(period_minutes - unavailable_minutes) / period_minutes * 100",
            "discount_formula": "min(monthly_service_fee * discount_rate, monthly_service_fee * single_incident_cap)",
            "preliminary_single_incident_credit": f"{preliminary:.2f}",
            "amount_range": {"minimum": "0.00", "maximum": f"{preliminary:.2f}"},
            "annual_cap_applied": False,
            "annual_cap_note": "合同未说明年度累计比例的基数，且快照没有年度已用减免台账。",
        },
        "citations": [
            item
            for item in (availability_formula, target_citation, rate_citation, cap_citation)
            if item is not None
        ],
        "ticket_refs": ticket_refs,
        "ticket_summary": activity["summary"],
        "data_source": activity["data_source"],
        "sla_is_not_downtime": True,
        "notes": notes,
    }
