"""诊断结构化完成契约：ATTRIBUTE / ABSTAIN / CLARIFY / FLAG_PREMISE。

- ATTRIBUTE：以本轮成功调用 ``create_ticket_draft`` 的 FrozenPlan 为准；
- ABSTAIN / CLARIFY / FLAG_PREMISE：模型最后一条回答必须是可解析的 JSON 对象，
  带 ``disposition`` 字段；不使用叙述关键词推断。

解析器只识别完整 JSON 对象，且要求 disposition 精确命中四值之一；其余形式的叙述
一律视为未完成契约（由 loop 回喂要求重写），不会把“可能、大概、无法判断”等词
当作结构化弃权。
"""

from __future__ import annotations

import json
import re
from typing import Any

from app.domain.agent import DiagnosisConclusion, DiagnosisDisposition

DIAGNOSIS_DISPOSITIONS = {item.value for item in DiagnosisDisposition}


def _iter_json_objects(text: str):
    decoder = json.JSONDecoder()
    for match in re.finditer(r"\{", text or ""):
        try:
            obj, _end = decoder.raw_decode(text[match.start():])
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(obj, dict):
            yield obj


def parse_diagnosis_conclusion(text: str) -> DiagnosisConclusion | None:
    """从最终回答中提取结构化终态；无法提取或不合法返回 None。

    仅接受非 ATTRIBUTE 的 JSON 终态（ATTRIBUTE 必须由 FrozenPlan 证明）；若模型输出
    ATTRIBUTE 但未调用 create_ticket_draft，本函数返回 None，由 loop 回喂纠正。
    """
    found: dict[str, Any] | None = None
    for obj in _iter_json_objects(text):
        if "disposition" in obj:
            found = obj
    if found is None:
        return None
    raw = str(found.get("disposition") or "").strip().upper()
    if raw not in DIAGNOSIS_DISPOSITIONS or raw == DiagnosisDisposition.ATTRIBUTE.value:
        return None
    reason = str(found.get("reason") or "").strip()
    question = str(found.get("question") or found.get("clarify_question") or "").strip()
    if raw == DiagnosisDisposition.CLARIFY.value:
        question = question or reason
        reason = reason or question
        if not question:
            return None
    else:
        reason = reason or question
        if not reason:
            return None
    refs_raw = found.get("evidence_refs") or []
    refs = [str(x).strip() for x in refs_raw if isinstance(x, str) and x.strip()] if isinstance(refs_raw, list) else []
    return DiagnosisConclusion(
        disposition=DiagnosisDisposition(raw),
        mechanism_id=str(found.get("mechanism_id") or "").strip() or None,
        reason=reason[:2000],
        question=question[:1000],
        evidence_refs=refs[:20],
    )


def diagnosis_from_plan(plan: Any) -> DiagnosisConclusion:
    """由成功产出的 FrozenPlan 生成 ATTRIBUTE 终态。"""
    data = plan.model_dump() if hasattr(plan, "model_dump") else dict(plan or {})
    refs = [str(x) for x in (data.get("evidence_refs") or []) if isinstance(x, str)]
    return DiagnosisConclusion(
        disposition=DiagnosisDisposition.ATTRIBUTE,
        mechanism_id=str(data.get("root_cause_label") or "").strip() or None,
        evidence_refs=refs,
        reason="",
    )
