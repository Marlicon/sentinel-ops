"""制度文档数据模型：章 → 节 → 段/表，版本带生效区间与作用域。"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class PolicyTable:
    caption: str
    header: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]


@dataclass(frozen=True)
class PolicySection:
    no: str
    title: str
    paragraphs: tuple[str, ...]
    table: PolicyTable | None = None


@dataclass(frozen=True)
class PolicyChapter:
    no: int
    title: str
    sections: tuple[PolicySection, ...]


@dataclass(frozen=True)
class PolicyDoc:
    policy_id: str
    policy_no: str
    title: str
    version: str
    effective_from: str
    effective_to: str
    tenant: str
    confidentiality: str
    org_code: str
    org_name: str
    dept: str
    chapters: tuple[PolicyChapter, ...]
