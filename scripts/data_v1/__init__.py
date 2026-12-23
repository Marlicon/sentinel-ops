"""sentinelops_data_v1.1 数据基线构建包（D1 生成、D3 字典；不参与项目一运行时）。

2026-12-21：合同层按新文本重出（24 主×200 款 + 13 补×27 款），其余业务事实沿用 2026-12-18 口径。
"""

DATASET_VERSION = "sentinelops_data_v1.1"
GENERATOR_VERSION = "1.1.0"
RANDOM_SEED = 20261218
AS_OF_DATE = "2026-09-30"
WINDOW_START = "2025-07-01"
WINDOW_END = "2026-09-30"

REGIONS = ["华东", "华南", "华北", "西南", "华中", "东北"]
INDUSTRIES = ["制造", "金融", "政务", "医疗", "教育", "物流"]

ORDER_STATUSES = ["PENDING_APPROVAL", "APPROVED", "REJECTED", "CANCELLED"]
CONTRACT_STATUSES = ["ACTIVE", "EXPIRED", "TERMINATED"]
TICKET_STATUSES = ["OPEN", "IN_PROGRESS", "RESOLVED", "CLOSED"]
TICKET_PRIORITIES = ["LOW", "NORMAL", "HIGH", "URGENT"]
TICKET_CATEGORIES = ["CLOUD", "IOT", "NETWORK", "ACCOUNT"]
CAMPAIGN_TYPES = ["DISCOUNT", "COUPON", "REFERRAL"]
CAMPAIGN_STATUSES = ["DRAFT", "ACTIVE", "ENDED"]
LEAD_STAGES = ["NEW", "QUALIFIED", "PROPOSAL", "WON", "LOST"]
LEAD_SOURCES = ["WEB_CAMPAIGN", "PARTNER", "EXHIBITION", "REFERRAL", "OUTBOUND"]

# 24 家客户保留旧快照 id/名称/行业/区域（2026-12-18 数据基线 §2.1）；
# 25..38 是新增 14 份主合同覆盖的客户，39..72 填满 6 行业 × 6 区域每格 2 家。
EXISTING_24 = {
    1: ("制造", "华南"), 2: ("金融", "华东"), 3: ("政务", "华北"), 4: ("医疗", "西南"),
    5: ("教育", "华中"), 6: ("物流", "华南"), 7: ("制造", "华东"), 8: ("金融", "华北"),
    9: ("政务", "西南"), 10: ("医疗", "华中"), 11: ("教育", "华南"), 12: ("物流", "华东"),
    13: ("制造", "华北"), 14: ("金融", "西南"), 15: ("政务", "华中"), 16: ("医疗", "华南"),
    17: ("教育", "华东"), 18: ("物流", "华北"), 19: ("制造", "西南"), 20: ("金融", "华中"),
    21: ("政务", "华南"), 22: ("医疗", "华东"), 23: ("教育", "华北"), 24: ("物流", "西南"),
}
NEW_CUSTOMER_25_38 = {
    25: ("制造", "东北"), 26: ("金融", "东北"), 27: ("教育", "东北"), 28: ("物流", "东北"),
    29: ("政务", "华东"), 30: ("医疗", "华东"), 31: ("金融", "华南"), 32: ("教育", "华南"),
    33: ("医疗", "华北"), 34: ("制造", "华北"), 35: ("教育", "西南"), 36: ("物流", "西南"),
    37: ("政务", "华中"), 38: ("物流", "华中"),
}

# 项目二既有 8 个产品编码与名称/类目/月价；v1 全部沿用。
PRODUCTS = [
    (1, "IOT-BASE", "物联网基础套件", "IOT", 3159.43, "设备接入、设备影子与基础监控服务"),
    (2, "IOT-PRO", "物联网高级套件", "IOT", 7101.44, "大规模设备接入、固件版本管理与高级分析"),
    (3, "CLOUD-ECS", "云主机套餐", "CLOUD", 3871.32, "弹性云主机、镜像与基础运维支持"),
    (4, "CLOUD-DB", "云数据库套餐", "CLOUD", 8799.34, "托管数据库、备份恢复与容灾服务"),
    (5, "NET-VPN", "企业专线 VPN", "NETWORK", 5248.39, "企业专线接入与加密远程访问"),
    (6, "NET-SDWAN", "SD-WAN 专线", "NETWORK", 3058.80, "分支互联、智能选路与链路监控"),
    (7, "ACC-IAM", "账号与权限管理", "ACCOUNT", 5996.22, "统一身份、角色权限与操作审计"),
    (8, "ACC-SSO", "单点登录套件", "ACCOUNT", 7111.19, "企业单点登录与联邦身份认证"),
]
