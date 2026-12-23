"""合成合同语料的数据模型。

这里是纯数据结构，不做渲染也不做解析：规格（specs）产出 ContractDoc，
渲染器把 ContractDoc 写成 PDF/DOCX，解析器再把文件还原成结构化结果。
两侧都对齐同一个模型，金标才能只依赖规格而不依赖解析实现。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

DocType = Literal["MAIN", "SUPPLEMENT"]
FileFormat = Literal["pdf", "docx"]


@dataclass(frozen=True)
class TableSpec:
    """条款中的表格。caption 独立成段，便于解析时与正文分离。"""

    key: str
    caption: str
    header: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]


@dataclass(frozen=True)
class Clause:
    clause_id: str
    text: str


@dataclass(frozen=True)
class Article:
    no: int
    title: str
    clauses: tuple[Clause, ...]
    table: TableSpec | None = None
    table_after: str | None = None
    page_break_before: bool = False


@dataclass(frozen=True)
class ContractDoc:
    contract_no: str
    version: str
    doc_type: DocType
    file_format: FileFormat
    effective_from: str
    effective_to: str
    customer_id: int
    customer_name: str
    industry: str
    region: str
    amount: float
    confidentiality: str
    articles: tuple[Article, ...]

    @property
    def title(self) -> str:
        return "服务合同" if self.doc_type == "MAIN" else "服务合同补充协议"

    @property
    def doc_type_label(self) -> str:
        return "主合同" if self.doc_type == "MAIN" else "补充协议"

    @property
    def file_name(self) -> str:
        kind = "main" if self.doc_type == "MAIN" else "supplement"
        return f"{self.contract_no}_{self.version}_{kind}.{self.file_format}"

    @property
    def tables(self) -> tuple[TableSpec, ...]:
        return tuple(article.table for article in self.articles if article.table is not None)
