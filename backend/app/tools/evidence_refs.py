"""从工具返回值里收集「本轮真实业务证据 ref」。

证据 ref 只在工具返回体中出现，模型不能凭空写进草案；这里只认已知业务对象前缀，
避免把经验卡、评测标签或任意 URL 误当成证据。
"""

from __future__ import annotations

import re
from typing import Any

EVIDENCE_REF_RE = re.compile(
    r"^(?:service_ticket|ticket_satisfaction|sales_order|service_contract|sales_lead|"
    r"marketing_campaign)#\S+$"
)


def collect_evidence_refs(value: Any) -> set[str]:
    """递归收集业务证据 ref；字符串/字典/列表都可以作为工具返回体。"""
    out: set[str] = set()
    if isinstance(value, str):
        if EVIDENCE_REF_RE.match(value):
            out.add(value)
    elif isinstance(value, dict):
        for item in value.values():
            out |= collect_evidence_refs(item)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            out |= collect_evidence_refs(item)
    return out
