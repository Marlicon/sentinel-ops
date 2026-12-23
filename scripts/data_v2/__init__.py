"""sentinelops_data_v2：多机制归因与经验回流数据包（独立于 v1.1）。

本包只新增 v2 路径；不改 data/baseline_v1、corpus/source、corpus/generated、data/runtime_v1。
"""

from __future__ import annotations

DATASET_VERSION = "sentinelops_data_v2"
GENERATOR_VERSION = "2.0.0"
RANDOM_SEED = 20261221
AS_OF_DATE = "2026-09-30"
WINDOW_START = "2025-07-01"
WINDOW_END = "2026-09-30"

# 144 = 6 行业 × 6 区域 × 每格 4 家
REGIONS = ["华东", "华南", "华北", "西南", "华中", "东北"]
INDUSTRIES = ["制造", "金融", "政务", "医疗", "教育", "物流"]

# 与 v1.1 相同的 10 个指标 ID（metric_catalog 也在 v2 中复制同口径）
METRIC_IDS = [
    "sales_order_count", "sales_amount_by_product", "ticket_count", "active_contract_amount",
    "ticket_sla_breach_rate", "ticket_satisfaction_avg", "contract_expiring_amount",
    "lead_conversion_rate", "renewal_amount", "ticket_backlog_count",
]

# 240 主 case 的 15 机制固定顺序；case 编号物理打乱后不暴露该顺序。
MECHANISM_IDS = [
    "FW_RELEASE_REGRESSION", "ONBOARDING_WAVE", "CARE_CALLBACK_WAVE",
    "ASSIGNEE_CAPACITY_OVERFLOW", "PRIORITY_MIX_SHIFT", "CATEGORY_PROCESS_BOTTLENECK",
    "RESOLUTION_QUALITY_DECLINE", "EXPECTATION_GAP_AFTER_CHANGE", "BACKLOG_WAIT_PENALTY",
    "CAMPAIGN_END_WITHOUT_RENEWAL", "PROMO_TRAFFIC_SPILLOVER", "LEAD_CHANNEL_DROUGHT",
    "CONTRACT_EXPIRY_WAVE", "NON_RENEWAL_AT_RISK", "CONTRACT_TERMINATION_WAVE",
]

SPLITS = ["experience_source", "dev", "locked_test"]
ROBUST_SPLIT = "test_robustness"
VARIANT_AXES = [
    "dimension_mask", "companion_noise", "precedent_availability", "propagation_depth", "window_overlap",
]
DIFFICULTY_TIERS = ["easy", "medium", "hard"]

# 主 case window 固定 26 天分块：block b 窗口与上一块（基线）长度相等；
# 16 个块自 2025-07-28 起，依次首尾相接；每个 (机制, block) 的 cell 用
# cell = (5*block + 2*mech_idx) % 36 生成 → 同 block 15 机制分属 15 个不同 cell，
# 相邻 block 的 cell 集合不相交（用于基线隔离）。
BLOCK_DAYS = 26
FIRST_BLOCK_START = "2025-07-28"
NUM_BLOCKS = 16
CELL_COUNT = 36
