"""sentinelops_data_v1 合同扩容：在 10 份锚点主合同之外新增 14 份主合同。

设计约束（见 docs/项目二_数据基线v1_规格与验收_20261218.md §3.2）：
- 锚点 10 份主合同 + 13 份补充协议保持原样（本模块不改 ``specs.SEEDS``）；
- 新增 14 份只生成 MAIN（补充协议暂保持 13 份），文档覆盖 24 家客户；
- 24 家文档客户 = 6 行业 × 6 区域各 4 家：行业覆盖 制造2/金融2/政务2/医疗2/教育3/物流3
  叠加锚点 制造2/金融2/政务2/医疗2/教育1/物流1 后各 4 家；区域在锚点每区 2 家基础上
  华东/华南/华北/西南/华中各 +2、东北 +4；
- 新增客户 id 25..38，合同号沿用锚点奇数序列 CT-00021..CT-00047；
- 初始商务锚点（客户、起止、金额、SLA 档位）与 ``scripts/data_v1_builder.py`` 一致，
  该脚本的订单/合同主数据必须与这里逐字段对齐。
"""

from __future__ import annotations

from .specs import (
    LENIENT,
    STANDARD,
    STRICT,
    Seed,
    VersionPlan,
    _build_doc,
)

# 14 份新增主合同。金额由数据构建器写入对应 APPROVED 订单的 total_amount 与
# service_contract.amount，起止日期写入对应 service_contract.start_date/end_date。
V1_NEW_SEEDS: tuple[Seed, ...] = (
    Seed("CT-00021", 25, "客户企业25", "制造", "东北", "2025-08-06", "2026-08-05", 412865.40, STANDARD,
         (VersionPlan("V1.0", "MAIN", "pdf"),)),
    Seed("CT-00023", 26, "客户企业26", "金融", "东北", "2026-03-10", "2027-03-09", 318760.25, STRICT,
         (VersionPlan("V1.0", "MAIN", "docx"),)),
    Seed("CT-00025", 27, "客户企业27", "教育", "东北", "2025-10-15", "2026-10-14", 286430.80, LENIENT,
         (VersionPlan("V1.0", "MAIN", "pdf"),)),
    Seed("CT-00027", 28, "客户企业28", "物流", "东北", "2026-01-20", "2027-01-19", 524910.60, STANDARD,
         (VersionPlan("V1.0", "MAIN", "docx"),)),
    Seed("CT-00029", 29, "客户企业29", "政务", "华东", "2025-09-01", "2026-08-31", 628340.75, STRICT,
         (VersionPlan("V1.0", "MAIN", "pdf"),)),
    Seed("CT-00031", 30, "客户企业30", "医疗", "华东", "2026-04-01", "2027-03-31", 356980.45, LENIENT,
         (VersionPlan("V1.0", "MAIN", "docx"),)),
    Seed("CT-00033", 31, "客户企业31", "金融", "华南", "2025-08-18", "2026-08-17", 745220.30, STRICT,
         (VersionPlan("V1.0", "MAIN", "pdf"),)),
    Seed("CT-00035", 32, "客户企业32", "教育", "华南", "2026-02-15", "2027-02-14", 298650.90, LENIENT,
         (VersionPlan("V1.0", "MAIN", "docx"),)),
    Seed("CT-00037", 33, "客户企业33", "医疗", "华北", "2025-11-05", "2026-11-04", 469775.20, LENIENT,
         (VersionPlan("V1.0", "MAIN", "pdf"),)),
    Seed("CT-00039", 34, "客户企业34", "制造", "华北", "2025-07-30", "2026-07-29", 587410.55, STANDARD,
         (VersionPlan("V1.0", "MAIN", "docx"),)),
    Seed("CT-00041", 35, "客户企业35", "教育", "西南", "2025-12-01", "2026-11-30", 334890.15, LENIENT,
         (VersionPlan("V1.0", "MAIN", "pdf"),)),
    Seed("CT-00043", 36, "客户企业36", "物流", "西南", "2026-05-06", "2027-05-05", 682150.70, STANDARD,
         (VersionPlan("V1.0", "MAIN", "docx"),)),
    Seed("CT-00045", 37, "客户企业37", "政务", "华中", "2025-09-22", "2026-09-21", 503270.40, STRICT,
         (VersionPlan("V1.0", "MAIN", "pdf"),)),
    Seed("CT-00047", 38, "客户企业38", "物流", "华中", "2026-06-08", "2027-06-07", 291840.35, STANDARD,
         (VersionPlan("V1.0", "MAIN", "docx"),)),
)


def build_new_documents():
    """返回 14 份新增主合同的规格对象（未渲染）。"""
    return tuple(_build_doc(seed, seed.versions[0]) for seed in V1_NEW_SEEDS)
