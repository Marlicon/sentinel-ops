"""业务语料统一信封 CorpusDoc 契约。

对齐 L2 §2「统一信封」与 §3「六类 payload」。字段级规则归 L2，
本文件只提供构建期与检索期的类型约束。
"""

from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class CorpusKind(str, Enum):
    METRIC_DEF = "metric_def"
    DIMENSION_NODE = "dimension_node"
    ANOMALY_CASE = "anomaly_case"
    SOP = "sop"
    OWNER_POLICY = "owner_policy"
    EVIDENCE_DOC = "evidence_doc"


class CorpusScope(BaseModel):
    domain: str | list[str] = "*"
    region: list[str] | str = "*"
    industry: list[str] | str = "*"
    product_id: list[str] | str = "*"
    ticket_category: list[str] | str = "*"
    metric_names: list[str] | str = "*"
    valid_from: str = "2025-01-01"
    valid_to: str | None = None
    metric_version: int | None = None


class CorpusProvenance(BaseModel):
    source: str = Field(description="project1_metric/project1_ticket/project1_schema/annotation/experience/derived")
    ref: str = Field(description="指向真实来源")
    ref_type: str = Field(description="sql_seed/table_row/schema_column/human_annotation/experience_record")
    extracted_at: str
    annotated_by: str | None = None
    reviewed_by: str | None = None
    confidence: str = "high"


class EvalGuard(BaseModel):
    leakage_group: str = "*"
    root_cause_family: str = "*"
    variant_axis: str = "base"
    difficulty_tier: int = 1
    origin: str = "project1"
    split: str = "train"
    is_generic: bool = True
    exclude_case_ids: list[str] = Field(default_factory=list)


class CorpusDoc(BaseModel):
    id: str = Field(description="{KIND}:{key}@{version}")
    kind: CorpusKind
    title: str
    body: str
    keywords: list[str] = Field(default_factory=list)
    scope: CorpusScope
    provenance: CorpusProvenance
    eval_guard: EvalGuard
    payload: dict[str, Any] = Field(default_factory=dict)
