"""合成制度文档语料：确定性生成、带章节层级、表格与版本区间。"""

from corpus.policy.model import PolicyChapter, PolicyDoc, PolicySection, PolicyTable
from corpus.policy.specs import ORGS, build_policy_docs

__all__ = [
    "ORGS",
    "PolicyChapter",
    "PolicyDoc",
    "PolicySection",
    "PolicyTable",
    "build_policy_docs",
]
