"""异常事件与 ground truth 契约。

字段对齐 L2 §4 `anomaly_case` 与 L0 §4.4 的 5 类根因族 / 5 条变体轴。
运行态事件不携带 ground_truth；标注只在离线评测数据集中提供。
`ground_truth` 与 `root_cause_label` 原文也不进检索索引。
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum

from pydantic import BaseModel, Field, field_validator


class RootCauseFamily(str, Enum):
    """5 类根因族，leave-one-root-cause-out 的划分键。"""

    FIRMWARE_ONBOARDING = "FIRMWARE_ONBOARDING"
    CAMPAIGN_EXPIRY = "CAMPAIGN_EXPIRY"
    SLA_BREACH = "SLA_BREACH"
    SATISFACTION_DROP = "SATISFACTION_DROP"
    CONTRACT_RISK = "CONTRACT_RISK"


class VariantAxis(str, Enum):
    """5 条难度变体轴。"""

    DIMENSION_MASK = "dimension_mask"
    COMPANION_NOISE = "companion_noise"
    PRECEDENT_AVAILABILITY = "precedent_availability"
    PROPAGATION_DEPTH = "propagation_depth"
    WINDOW_OVERLAP = "window_overlap"


class DifficultyTier(str, Enum):
    EASY = "easy"
    MEDIUM = "medium"
    HARD = "hard"


class GroundTruth(BaseModel):
    """单条异常的标注答案。评测时只用于判定，不进任何检索索引。"""

    case_id: str
    root_cause_family: RootCauseFamily
    root_cause_label: str = Field(description="枚举化根因标签，由卡片层标签生成假设")
    root_cause_text: str = Field(description="一句话根因说明")
    expected_drill_path: list[str] = Field(description="预期跳转维度路径，如 ticket→product→campaign")
    expected_owner: str = Field(description="预期派单责任人角色")
    expected_sop: str = Field(description="预期 SOP 编号")
    expected_evidence_refs: list[str] = Field(description="预期证据引用列表")
    cross_subtree_jump: dict[str, str] = Field(
        default_factory=dict,
        description="跨子树跳转说明：from / to / trigger / evidence",
    )
    variant_axis: VariantAxis
    variant_value: str = Field(description="该变体轴上的具体取值")
    difficulty_tier: DifficultyTier


class AnomalyEvent(BaseModel):
    """巡检检出的异常事件；ground_truth 只由离线评测数据携带。"""

    case_id: str
    detected_at: datetime
    window_start: datetime
    window_end: datetime
    metric_id: str = Field(description="指标目录 id，如 ticket_count")
    metric_name: str
    scope: dict[str, str] = Field(description="异常 scope：region / industry / product / campaign 等")
    observed_value: float
    baseline_value: float
    deviation_ratio: float = Field(description="相对基线的偏离比例")
    zscore: float
    symptom_text: str = Field(description="面向用户的异常现象描述")
    ground_truth: GroundTruth | None = None
    leakage_group: str | None = Field(default=None, description="评测留出划分键，运行态事件为空")

    @field_validator("scope", mode="before")
    @classmethod
    def _scope_values_to_str(cls, value):
        """v2 的 campaign 等 scope 可能是整数 ID；统一规范成字符串，兼容既有检索/提示拼装。"""
        if isinstance(value, dict):
            return {str(k): "" if v is None else str(v) for k, v in value.items()}
        return value
