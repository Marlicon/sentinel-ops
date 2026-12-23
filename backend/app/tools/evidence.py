"""fetch_evidence_doc（L1 §2.2 #6）：证据文档层入口。

只走证据通道，不参与假设排序；按 provenance.ref 精确回查，返回原文段落与 redacted 标记。
"""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel, Field

from app.common import data_paths
from app.common.errors import new_trace_id

ROOT = Path(__file__).resolve().parents[3]
CORPUS_PATH = data_paths.CORPUS_PATH


class FetchEvidenceArgs(BaseModel):
    ref: str = Field(min_length=3, description="service_ticket#TK-… / ticket_satisfaction#… / result#…")


def fetch_evidence_doc(args: FetchEvidenceArgs, *, holdout_family: str | None = None) -> dict:
    """按 ref 回查证据原文；留出族在工具层强制不可见。

    证据通道不参与假设排序，但正文本身仍可能被标注污染，因此留出某根因族时
    该族证据必须与案例卡一样整体不可回查，不能靠 prompt 自觉。
    """
    if not CORPUS_PATH.exists():
        return {"found": False, "reason": "corpus_missing", "ref": args.ref, "traceId": new_trace_id()}
    for line in CORPUS_PATH.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        doc = json.loads(line)
        if doc.get("kind") != "evidence_doc":
            continue
        prov = doc.get("provenance", {})
        if prov.get("ref") != args.ref:
            continue
        guard = doc.get("eval_guard", {})
        if holdout_family and guard.get("root_cause_family") == holdout_family:
            return {
                "found": False,
                "reason": "held_out_by_eval_guard",
                "ref": args.ref,
                "traceId": new_trace_id(),
            }
        return {
            "found": True,
            "ref": args.ref,
            "doc_id": doc["id"],
            "text": doc["body"],
            "scope": doc.get("scope", {}),
            "provenance": prov,
            "redacted": bool(doc.get("eval_guard", {}).get("redacted", False)),
            "channel": "evidence",
            "traceId": new_trace_id(),
        }
    return {"found": False, "reason": "ref_not_found", "ref": args.ref, "traceId": new_trace_id()}
