"""经验回流领域模型、冻结常量与内容哈希。

内容哈希口径（与治理库/状态无关，供重建幂等判断与人工修订检测）：

* 参与哈希的是“生成内容”：``card_id`` / ``mechanism_id`` / ``title`` /
  ``applicable_scenario`` / ``diagnosis_hints`` / ``recommended_actions`` /
  ``precautions`` / ``action_stats`` / ``metric_ids`` / ``data_insufficient`` /
  ``sources`` / ``data_version`` / ``as_of``。
* 不参与哈希的是元数据与生命周期字段：``id`` / ``version`` / ``status`` /
  ``revision`` / ``created_by`` / ``created_at`` / ``updated_at`` /
  ``published_by`` / ``published_at`` / 计数字段（由 ``sources`` 派生）。
* 序列化用 canonical JSON（UTF-8、键排序、紧凑分隔符、禁止 NaN/Inf），
  同一输入重跑得到同一 sha256；人工 PATCH 可编辑字段后哈希随之变化，
  以便下一次 rebuild 识别“最新版本内容已不同于最新统计”。
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# 路径与冻结口径
# ---------------------------------------------------------------------------

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "experience" / "experience.sqlite"
DEFAULT_PACK_DIR = PROJECT_ROOT / "data" / "baseline_v2"
DEFAULT_EVAL_DIR = PROJECT_ROOT / "eval"

DATASET_VERSION = "sentinelops_data_v2"
DEFAULT_AS_OF = "2026-09-30"
SOURCE_SPLIT = "experience_source"

CARD_STATUSES: tuple[str, ...] = ("draft", "active", "disabled", "archived")
STATUS_SET = frozenset(CARD_STATUSES)

#: 单因首选动作的最小 approved 样本数（冻结契约）。
MIN_APPROVED = 5

#: PATCH 唯一允许修改的字段；其余字段一律不可改（400）。
EDITABLE_FIELDS: tuple[str, ...] = (
    "applicable_scenario",
    "diagnosis_hints",
    "recommended_actions",
    "precautions",
)
EDITABLE_FIELD_SET = frozenset(EDITABLE_FIELDS)

#: 单次 search_active_cards 最多返回的经验卡数（P3 工具顶层上限 3）。
SEARCH_TOP_K_MAX = 3


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------


class ExperienceError(Exception):
    """经验回流领域异常；API 层负责转换为 ``ApiError``。

    属性：``reason``（机器可读原因码）、``message``（面向人的说明）、
    ``status_code``（HTTP 语义）与可选 ``details``。
    """

    def __init__(
        self,
        reason: str,
        message: str,
        status_code: int = 400,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.status_code = status_code
        self.details = details

    def to_dict(self) -> dict[str, Any]:
        return {
            "reason": self.reason,
            "message": self.message,
            "status_code": self.status_code,
            "details": self.details,
        }


# ---------------------------------------------------------------------------
# 领域模型（用于生成后自检与文档化；运行期卡片以 dict 在层间传递）
# ---------------------------------------------------------------------------


class RecommendedAction(BaseModel):
    """推荐动作：``action_name`` 始终取自动作目录，不信任调用方传入的名称。"""

    action_code: str
    action_name: str = ""
    is_primary: bool = False
    reason: str = ""


class ExperienceCard(BaseModel):
    """一张机制级经验卡的一个版本（完整管理端视图）。"""

    id: str
    card_id: str
    mechanism_id: str
    version: int = Field(ge=1)
    status: Literal["draft", "active", "disabled", "archived"]
    title: str
    applicable_scenario: str
    diagnosis_hints: list[str] = Field(default_factory=list)
    recommended_actions: list[RecommendedAction] = Field(default_factory=list)
    precautions: list[str] = Field(default_factory=list)
    action_stats: dict[str, Any] = Field(default_factory=dict)
    metric_ids: list[str] = Field(default_factory=list)
    sources: dict[str, Any] = Field(default_factory=dict)
    content_hash: str
    revision: int = Field(ge=1)
    data_insufficient: bool = False
    created_by: str
    created_at: str
    updated_at: str
    published_by: str | None = None
    published_at: str | None = None
    data_version: str
    as_of: str
    source_case_count: int = 0
    outcome_count: int = 0


# ---------------------------------------------------------------------------
# 内容哈希与时间
# ---------------------------------------------------------------------------

#: 参与内容哈希的字段（顺序固定；canonical JSON 另按键排序）。
CONTENT_HASH_FIELDS: tuple[str, ...] = (
    "card_id",
    "mechanism_id",
    "title",
    "applicable_scenario",
    "diagnosis_hints",
    "recommended_actions",
    "precautions",
    "action_stats",
    "metric_ids",
    "data_insufficient",
    "sources",
    "data_version",
    "as_of",
)


def canonical_json(value: Any) -> str:
    """稳定的 canonical JSON：UTF-8 原文、键排序、紧凑分隔符、无 NaN。"""

    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def content_hash_payload(card: dict[str, Any]) -> dict[str, Any]:
    """抽取参与内容哈希的生成内容字段。"""

    return {field: card.get(field) for field in CONTENT_HASH_FIELDS}


def compute_content_hash(card: dict[str, Any]) -> str:
    """对卡片生成内容计算 canonical JSON sha256。"""

    return sha256_hex(canonical_json(content_hash_payload(card)))


def utc_now() -> str:
    """UTC 秒级 ISO 时间戳（``...Z``）；只用于元数据/事件，不进入内容哈希。"""

    return (
        datetime.now(UTC)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def version_id(mechanism_id: str, version: int) -> str:
    """版本记录 ID：``{mechanism_id}:v{version}``。"""

    return f"{mechanism_id}:v{int(version)}"


__all__ = [
    "CARD_STATUSES",
    "CONTENT_HASH_FIELDS",
    "DATASET_VERSION",
    "DEFAULT_AS_OF",
    "DEFAULT_DB_PATH",
    "DEFAULT_EVAL_DIR",
    "DEFAULT_PACK_DIR",
    "EDITABLE_FIELDS",
    "EDITABLE_FIELD_SET",
    "MIN_APPROVED",
    "PROJECT_ROOT",
    "SEARCH_TOP_K_MAX",
    "SOURCE_SPLIT",
    "STATUS_SET",
    "ExperienceCard",
    "ExperienceError",
    "RecommendedAction",
    "canonical_json",
    "compute_content_hash",
    "content_hash_payload",
    "sha256_hex",
    "utc_now",
    "version_id",
]
