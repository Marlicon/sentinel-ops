"""确定性中文 schema linking（S1）。

输入：用户问题 + 已校验的 v2 ``Catalog``。输出：``LinkResult``，含选中表、关系闭包、
相关指标/枚举/pitfalls 及可序列化 trace。

算法（规划 §3.1）：

1. **词表**：从 v2 字典动态构建（表名/``businessName``、列名、枚举值、枚举中文别名、
   指标名/定义关键词、列描述同义词、固定业务同义词）。不建向量库、不调用模型。
2. **打分**：规范化问题后做子串/同义词/枚举命中；表名/businessName 3 分、枚举值 3 分、
   指标名/定义 2 分、列/同义词 2 分、泛词 1 分。按分数降序（同分按目录表顺序）取
   强候选：分数 ≥ max(2, ceil(top*0.5))，最多 4 张。
3. **关系闭包**：在 25 条白名单关系图上补齐强候选之间的最短桥表（最多 1 张桥表，
   总表 ≤5）。桥不够时：弱候选丢弃；强候选（≥ top*0.75）无法连通 → 回退全量目录。
4. **补齐**：闭包后不足 3 张时，从已选表的邻接表按（分数、目录顺序）补到 3 张。
5. **注入**：选中表给全部白名单列/枚举/类型/描述；只带两端均选中的关系；按关键词
   选相关 metric（最多 4 条，按关键词命中强度）；按关键词/选中表选 pitfalls（最多 4
   条，trace 只记 ID，不记原文）；全量 fallback 则 16 表 + 25 关系 + 10 指标 + 12 pitfalls。
6. **兜底**：无命中 / 最高分 < 2 / 桥不够 → ``full_fallback``：全部 16 表 compact +
   25 关系 + 10 指标 + 12 pitfalls（不含任何排除表/列）。
7. **防越权**：词表只来自 catalog 白名单，用户问题无法增删白名单表/列；问题里出现
   非白名单表名/SQL/指令只会被当作不可信文本，不进入候选，也不会被匹配成表。

trace（``LinkResult.as_trace``）键：``linking_mode``、``tables``、``allowed_tables``、
``candidates``（[{table, score, hits}]）、``dropped``（[{table, score, reason}]）、
``relations``（[{fromTable,...,joinSql}]）、``metrics``（metricId 列表）、``pitfalls``
（P01.. 列表）、``reason``、``bridge_tables``、``catalog_digest``、``dataset_version``、
``as_of_date``、``window``。**不包含问题原文、不包含排除表/排除列名称。**
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections import deque
from dataclasses import dataclass
from typing import Any

from app.text2sql.catalog import Catalog, CatalogTable, Metric, Relationship

# 候选控制常量（与规划 §3.1 对齐）
MIN_TOP_SCORE = 2
TOP_RATIO = 0.5
TOP_SCORE_CAP = 8  # 防止同义短语叠加把 top 分数抬得过高、挤掉真正强候选
MAX_STRONG_TABLES = 4
MAX_TABLES = 5
MIN_TABLES = 3
BRIDGE_BUDGET = 1
MAX_METRICS = 4
MAX_PITFALLS = 4
STRONG_DROP_RATIO = 0.75

# ---------------------------------------------------------------------------
# 固定业务同义词 / 列同义词 / 枚举中文别名 / 指标关键词 / pitfalls 规则
# ---------------------------------------------------------------------------
# 表级同义词：短语 -> 表（权重见下）。仅用于把自然语言映射到白名单表，绝不引入表名。
TABLE_SYNONYMS: dict[str, tuple[tuple[str, int], ...]] = {
    "enterprise_customer": (
        ("企业客户", 3),
        ("政企客户", 3),
        ("客户主数据", 3),
        ("客户信息", 3),
        ("企业信息", 3),
        ("客户", 1),
        ("企业", 1),
        ("客户名称", 2),
        ("企业名称", 2),
        ("统一社会信用代码", 2),
        ("信用代码", 2),
        ("行业", 2),
        ("区域", 2),
        ("大区", 2),
        ("企业状态", 2),
        ("建档时间", 2),
    ),
    "product_package": (
        ("产品套餐", 3),
        ("产品目录", 3),
        ("产品", 2),
        ("套餐", 2),
        ("产品编码", 2),
        ("产品代码", 2),
        ("产品名称", 2),
        ("套餐名称", 2),
        ("月单价", 2),
        ("月费", 2),
        ("计费周期", 2),
        ("产品状态", 2),
        ("适用客户类型", 2),
        ("产品说明", 2),
        ("在售", 2),
        ("停售", 2),
    ),
    "marketing_campaign": (
        ("营销活动", 3),
        ("活动", 2),
        ("营销", 2),
        ("活动名称", 2),
        ("活动类型", 2),
        ("投放区域", 2),
        ("活动区域", 2),
        ("折扣系数", 3),
        ("折扣率", 2),
        ("折扣", 2),
        ("活动状态", 2),
        ("活动开始时间", 2),
        ("活动结束时间", 2),
        ("活动创建时间", 2),
        ("投放", 2),
        ("优惠", 2),
    ),
    "user_account": (
        ("用户账号", 3),
        ("用户", 1),
        ("账号", 2),
        ("账户", 2),
        ("用户名", 2),
        ("登录名", 2),
        ("显示名称", 2),
        ("经理姓名", 2),
        ("客服姓名", 2),
        ("账号状态", 2),
        ("用户状态", 2),
        ("客户经理", 2),
        ("负责人", 1),
    ),
    "user_role": (
        ("用户角色", 3),
        ("角色码", 2),
        ("角色编码", 2),
        ("账号角色", 2),
        ("角色", 2),
    ),
    "customer_manager_assignment": (
        ("客户经理分配", 3),
        ("经理分配", 2),
        ("客户经理", 3),
        ("分配关系", 2),
        ("负责关系", 2),
        ("分配时间", 2),
        ("负责的企业", 2),
        ("管理企业", 2),
        ("负责企业", 2),
        ("经理", 1),
    ),
    "sales_lead": (
        ("销售业绩", 2),
        ("销售表现", 2),
        ("业绩", 1),
        ("销售线索", 3),
        ("销售机会", 3),
        ("线索", 2),
        ("线索来源", 2),
        ("线索阶段", 2),
        ("线索数", 2),
        ("联系人姓名", 2),
        ("联系人", 2),
        ("下一次跟进时间", 2),
        ("下次跟进时间", 2),
        ("下次跟进", 2),
        ("下一次跟进", 2),
        ("跟进时间", 2),
        ("跟进", 1),
        ("线索创建时间", 2),
        ("转化率", 2),
        ("已成交", 2),
        ("未成交", 2),
        ("成交", 1),
        ("流失", 2),
        ("新建", 1),
    ),
    "sales_order": (
        ("销售业绩", 2),
        ("销售表现", 2),
        ("业绩", 1),
        ("销售订单", 3),
        ("订单", 2),
        ("订单编号", 2),
        ("订单号", 2),
        ("下单时间", 2),
        ("订单时间", 2),
        ("订单日期", 2),
        ("订单金额", 3),
        ("订单状态", 2),
        ("订单数", 2),
        ("订单笔数", 2),
        ("订单数量", 2),
        ("订购数量", 2),
        ("关联活动", 2),
        ("下单企业", 2),
        ("下单", 2),
        ("订购", 2),
        ("成交金额", 2),
    ),
    "service_contract": (
        ("服务合同", 3),
        ("履约合同", 3),
        ("合同", 2),
        ("合同号", 2),
        ("合同编号", 2),
        ("合同金额", 3),
        ("合同状态", 2),
        ("合同生效日", 2),
        ("合同到期日", 2),
        ("当前有效合同", 3),
        ("有效合同", 2),
        ("合同数量", 2),
        ("合同数", 2),
    ),
    "service_ticket": (
        ("服务工单", 3),
        ("工单", 2),
        ("工单编号", 2),
        ("工单号", 2),
        ("工单状态", 2),
        ("工单类别", 2),
        ("工单分类", 2),
        ("问题类别", 2),
        ("优先级", 2),
        ("SLA超期率", 2),
        ("SLA超期", 2),
        ("SLA", 2),
        ("超期", 2),
        ("超时", 2),
        ("报障", 2),
        ("首次响应", 2),
        ("解决时间", 2),
        ("处理人", 2),
        ("处理客服", 2),
        ("客服", 1),
        ("SLA截止", 2),
        ("截止时间", 2),
        ("工单量", 2),
        ("工单数", 2),
        ("工单数量", 2),
        ("新建工单", 2),
        ("未关闭", 2),
        ("未解决", 2),
        ("已解决", 2),
        ("已关闭", 2),
        ("处理中", 2),
        ("积压", 2),
    ),
    "ticket_satisfaction": (
        ("工单满意度", 3),
        ("满意度", 2),
        ("满意度评分", 2),
        ("满意度均分", 2),
        ("满意度得分", 2),
        ("客户评价", 2),
        ("评价", 2),
        ("评分", 2),
        ("均分", 2),
        ("平均满意度", 2),
        ("评分均值", 2),
        ("评价时间", 2),
        ("评价内容", 2),
        ("评价数", 2),
        ("评价条数", 2),
        ("已评价", 2),
    ),
    "contract_document": (
        ("合同文档", 3),
        ("合同主数据", 3),
        ("主文档", 2),
        ("合同文件", 2),
        ("文档", 2),
        ("文档类型", 2),
        ("密级", 2),
        ("保密级别", 2),
        ("租户", 2),
    ),
    "contract_version": (
        ("合同版本", 3),
        ("补充协议版本", 3),
        ("生效版本", 3),
        ("有效版本", 3),
        ("当前版本", 2),
        ("版本", 2),
        ("版本号", 2),
        ("主版本", 2),
        ("主合同", 2),
        ("补充协议", 2),
        ("版本类型", 2),
        ("生效日", 2),
        ("生效日期", 2),
        ("生效时间", 2),
        ("截止日", 2),
        ("失效日", 2),
        ("终止日", 2),
        ("原文文件名", 2),
        ("页数", 2),
        ("有效期内", 1),
    ),
    "contract_clause": (
        ("合同条款", 3),
        ("条款", 2),
        ("条款号", 2),
        ("条款编号", 2),
        ("条号", 2),
        ("条标题", 2),
        ("条款标题", 2),
        ("条款全文", 2),
        ("条款正文", 2),
        ("条款内容", 2),
        ("条款文本", 2),
        ("页码", 1),
        ("置信度", 2),
        ("条款数", 2),
        ("条款数量", 2),
    ),
    "contract_sla_term": (
        ("年度累计减免上限", 3),
        ("累计减免上限", 3),
        ("年度累计上限", 2),
        ("年度累计", 1),
        ("SLA参数", 3),
        ("SLA条款", 3),
        ("服务级别", 2),
        ("响应时限", 2),
        ("P1响应时限", 3),
        ("P1响应", 2),
        ("P1恢复", 2),
        ("P2响应", 2),
        ("P3响应", 2),
        ("恢复时限", 2),
        ("月度可用性", 2),
        ("可用性目标", 2),
        ("可用性", 2),
        ("年度赔付上限", 2),
        ("单次事故赔付上限", 2),
        ("赔付上限", 2),
        ("参数编码", 2),
        ("参数中文名", 2),
        ("取值文本", 2),
        ("时限", 2),
        ("响应", 2),
        ("恢复", 2),
        ("SLA", 1),
        ("赔付", 1),
    ),
    "contract_penalty_tier": (
        ("赔付阶梯", 3),
        ("减免阶梯", 3),
        ("赔付档位", 3),
        ("减免档位", 3),
        ("服务费减免", 3),
        ("阶梯", 2),
        ("赔付", 2),
        ("减免", 2),
        ("赔偿", 2),
        ("可用性区间", 2),
        ("区间下界", 2),
        ("区间上界", 2),
        ("下界", 1),
        ("上界", 1),
        ("减免比例", 2),
        ("赔付比例", 2),
        ("档位", 2),
        ("档位顺序", 2),
        ("可用性", 2),
    ),
}

# 列级同义词（增强精确列匹配，权重 2；仅补充表级词表未覆盖的说法）
COLUMN_SYNONYMS: dict[tuple[str, str], tuple[str, ...]] = {
    ("enterprise_customer", "enterprise_name"): ("企业名称", "客户名称", "企业名", "客户名"),
    ("enterprise_customer", "credit_code"): ("统一社会信用代码", "信用代码"),
    ("enterprise_customer", "created_at"): ("建档时间", "企业创建时间"),
    ("product_package", "product_code"): ("产品编码", "产品代码"),
    ("product_package", "product_name"): ("产品名称", "套餐名称"),
    ("product_package", "billing_cycle"): ("计费周期",),
    ("product_package", "monthly_price"): ("月单价", "月费"),
    ("product_package", "target_customer_type"): ("适用客户类型",),
    ("marketing_campaign", "campaign_name"): ("活动名称",),
    ("marketing_campaign", "campaign_type"): ("活动类型",),
    ("marketing_campaign", "discount_rate"): ("折扣系数", "折扣率", "折扣力度", "折扣"),
    ("marketing_campaign", "start_at"): ("活动开始时间", "活动开始"),
    ("marketing_campaign", "end_at"): ("活动结束时间", "活动结束"),
    ("marketing_campaign", "created_by"): ("活动创建人",),
    ("user_account", "username"): ("登录名", "用户名"),
    ("user_account", "display_name"): ("显示名称", "经理姓名", "客服姓名"),
    ("user_role", "role_code"): ("角色码", "角色编码"),
    ("customer_manager_assignment", "assigned_at"): ("分配时间",),
    ("sales_lead", "source"): ("线索来源",),
    ("sales_lead", "contact_name"): ("联系人姓名", "联系人"),
    ("sales_lead", "stage"): ("线索阶段",),
    ("sales_lead", "next_follow_up_at"): (
        "下一次跟进时间",
        "下次跟进时间",
        "下次跟进",
        "下一次跟进",
        "跟进时间",
    ),
    ("sales_lead", "created_at"): ("线索创建时间",),
    ("sales_order", "order_no"): ("订单编号", "订单号"),
    ("sales_order", "quantity"): ("订购数量", "订单数量"),
    ("sales_order", "total_amount"): ("订单金额", "成交金额"),
    ("sales_order", "ordered_at"): ("下单时间", "订单时间", "订单日期", "下单日期"),
    ("sales_order", "campaign_id"): ("关联活动", "活动关联"),
    ("sales_order", "manager_id"): ("负责经理", "订单经理"),
    ("service_contract", "contract_no"): ("合同号", "合同编号"),
    ("service_contract", "start_date"): ("合同生效日", "生效日", "开始日期"),
    ("service_contract", "end_date"): ("合同到期日", "到期日", "结束日期"),
    ("service_contract", "amount"): ("合同金额",),
    ("service_contract", "status"): ("合同状态",),
    ("service_ticket", "ticket_no"): ("工单编号", "工单号"),
    ("service_ticket", "assignee_id"): ("处理人", "处理客服", "处理专员"),
    ("service_ticket", "category"): ("问题类别", "工单类别", "工单分类", "分类"),
    ("service_ticket", "priority"): ("优先级",),
    ("service_ticket", "title"): ("工单摘要", "工单标题"),
    ("service_ticket", "description"): ("问题描述", "工单描述"),
    ("service_ticket", "sla_deadline"): ("SLA截止时间", "SLA截止", "截止时间"),
    ("service_ticket", "resolved_at"): ("解决时间", "实际解决时间", "解决日期"),
    ("service_ticket", "created_at"): ("工单创建时间", "创建时间"),
    ("ticket_satisfaction", "score"): ("满意度评分", "满意度得分", "评分", "满意度分"),
    ("ticket_satisfaction", "comment"): ("评价内容", "评论"),
    ("ticket_satisfaction", "created_at"): ("评价时间", "评分时间", "满意度评价时间"),
    ("contract_document", "document_id"): ("文档主键", "文档编号"),
    ("contract_document", "customer_name"): ("客户名称", "客户名"),
    ("contract_document", "doc_type"): ("文档类型",),
    ("contract_document", "confidentiality"): ("密级", "保密级别"),
    ("contract_version", "version_id"): ("版本主键",),
    ("contract_version", "doc_type"): ("版本类型",),
    ("contract_version", "effective_from"): ("生效日", "生效日期", "生效时间", "生效开始"),
    ("contract_version", "effective_to"): ("截止日", "失效日", "终止日", "有效截止日"),
    ("contract_version", "page_count"): ("页数", "原文页数"),
    ("contract_version", "source_name"): ("原文文件名", "文件名"),
    ("contract_clause", "clause_no"): ("条款号", "条款编号"),
    ("contract_clause", "article_no"): ("条号",),
    ("contract_clause", "article_title"): ("条标题", "条款标题"),
    ("contract_clause", "text"): ("条款全文", "条款正文", "条款内容", "条款文本"),
    ("contract_clause", "confidence"): ("置信度",),
    ("contract_sla_term", "term_code"): ("参数编码", "条款参数编码"),
    ("contract_sla_term", "term_name"): ("参数中文名", "参数名"),
    ("contract_sla_term", "value_text"): ("取值文本", "原文取值"),
    ("contract_sla_term", "value_num"): ("可比较数值",),
    ("contract_sla_term", "source_clause_no"): ("来源条款号",),
    ("contract_penalty_tier", "tier_order"): ("档位顺序",),
    ("contract_penalty_tier", "availability_min"): ("可用性区间下界", "下界"),
    ("contract_penalty_tier", "availability_max"): ("可用性区间上界", "上界"),
    ("contract_penalty_tier", "reduction_pct"): ("减免比例", "服务费减免比例", "赔付比例"),
    ("contract_penalty_tier", "range_label"): ("区间表达式", "区间说明"),
    ("contract_penalty_tier", "note"): ("档位说明",),
}

# 枚举值中文别名（值 -> 说法）。仅作用于含该枚举值的白名单表。
ENUM_ALIASES: dict[str, tuple[str, ...]] = {
    "APPROVED": ("已批准", "批准", "审批通过"),
    "PENDING_APPROVAL": ("待审批", "待批准", "待审核"),
    "REJECTED": ("已拒绝", "拒绝"),
    "CANCELLED": ("已取消", "取消"),
    "COMPLETED": (),
    "ACTIVE": ("生效中", "活跃", "进行中"),
    "INACTIVE": ("停用", "未启用"),
    "LOCKED": ("锁定",),
    "DISABLED": ("禁用",),
    "DRAFT": ("草稿", "未投放"),
    "ON_SALE": ("在售",),
    "OFF_SALE": ("停售",),
    "ENDED": ("已结束",),
    "OPEN": ("待处理", "待受理", "开启"),
    "IN_PROGRESS": ("处理中", "跟进中"),
    "RESOLVED": ("已解决",),
    "CLOSED": ("已关闭", "关闭"),
    "LOW": ("低优先级",),
    "NORMAL": ("普通优先级", "中优先级"),
    "HIGH": ("高优先级",),
    "URGENT": ("紧急", "紧急优先级"),
    "NEW": ("新线索", "新阶段"),
    "QUALIFIED": ("已确认", "合格"),
    "PROPOSAL": ("方案报价", "提案"),
    "WON": ("已成交", "赢单"),
    "LOST": ("已流失",),
    "MAIN": ("主合同", "主文档", "主版本"),
    "SUPPLEMENT": ("补充协议", "补充版本"),
    "MONTHLY": ("月付", "按月"),
    "YEARLY": ("年付", "按年"),
    "ENTERPRISE": ("企业客户类型",),
    "DISCOUNT": ("折扣活动",),
    "COUPON": ("优惠券",),
    "REFERRAL": ("转介绍", "推荐"),
    "WEB_CAMPAIGN": ("网络活动", "线上活动", "网络推广"),
    "PARTNER": ("合作伙伴", "渠道"),
    "EXHIBITION": ("展会", "展览"),
    "OUTBOUND": ("外呼", "陌拜"),
    "OPS_ADMIN": ("平台运营", "运营管理员", "平台管理员"),
    "CUSTOMER_MANAGER": ("客户经理角色",),
    "ENTERPRISE_ADMIN": ("企业管理员",),
    "SERVICE_AGENT": ("客服",),
    "TERMINATED": ("已终止", "终止"),
    "EXPIRED": ("已到期", "到期"),
    "CLOUD": ("云服务", "云平台"),
    "IOT": ("物联网",),
    "NETWORK": ("网络问题", "网络类"),
    "ACCOUNT": ("账号问题",),
    "monthly_availability": ("月度可用性", "可用性目标"),
    "p1_response": ("P1响应", "P1响应时限"),
    "p1_recovery": ("P1恢复", "P1恢复时限"),
    "p2_response": ("P2响应", "P2响应时限"),
    "p3_response": ("P3响应", "P3响应时限"),
    "penalty_single_incident_cap": ("单次事故赔付上限", "单次事故上限", "单次赔付上限"),
    "penalty_annual_cap": ("年度赔付上限", "年度赔付上限比例", "年度上限"),
    "内部": ("内部",),
    "机密": ("机密",),
}

# 指标关键词 -> 指标（权重 2）。仅用于选 metric，不参与表打分。
METRIC_KEYWORDS: dict[str, tuple[str, ...]] = {
    "sales_order_count": ("销售订单数", "订单数", "订单量", "订单笔数", "订单数量", "多少笔订单"),
    "sales_amount_by_product": (
        "产品订单金额",
        "订单金额合计",
        "订单金额",
        "销售金额",
        "成交金额",
        "平均订单金额",
    ),
    "ticket_count": ("服务工单数", "工单数", "工单量", "工单数量", "新建工单数"),
    "active_contract_amount": ("有效合同金额", "存量合同金额", "有效合同总额"),
    "ticket_sla_breach_rate": ("SLA超期率", "SLA超时率", "超期率", "超时率", "SLA超期"),
    "ticket_satisfaction_avg": (
        "工单满意度均分",
        "满意度均分",
        "平均满意度",
        "满意度评分均值",
        "满意度得分",
        "平均分",
        "满意度",
    ),
    "contract_expiring_amount": ("到期合同金额", "即将到期合同金额", "到期金额"),
    "lead_conversion_rate": ("线索转化率", "线索成交率", "转化率"),
    "renewal_amount": ("续约金额", "续约"),
    "ticket_backlog_count": ("工单积压量", "积压量", "积压"),
}

# 指标 -> 相关表（用于 fallback 说明与 trace 辅助，不参与表打分）
METRIC_TABLES: dict[str, tuple[str, ...]] = {
    "sales_order_count": ("sales_order",),
    "sales_amount_by_product": ("sales_order", "product_package"),
    "ticket_count": ("service_ticket",),
    "active_contract_amount": ("service_contract",),
    "ticket_sla_breach_rate": ("service_ticket",),
    "ticket_satisfaction_avg": ("ticket_satisfaction", "service_ticket"),
    "contract_expiring_amount": ("service_contract",),
    "lead_conversion_rate": ("sales_lead",),
    "renewal_amount": ("service_contract",),
    "ticket_backlog_count": ("service_ticket",),
}

# pitfalls 规则（ID 为 1-based 的字典 commonPitfalls 顺序，P01..P12）。
# 每项： (keywords, tables_any, pitfall_ids)
PITFALL_RULES: tuple[tuple[tuple[str, ...], tuple[str, ...], tuple[int, ...]], ...] = (
    # 版本/生效/快照（P03, P04）
    (
        ("版本", "生效", "补充协议", "主合同", "现行", "有效版本", "current version", "effective"),
        ("contract_version", "contract_sla_term", "contract_penalty_tier"),
        (3, 4),
    ),
    # 可用性/赔付/阶梯（P11, P12）
    (
        ("可用性", "赔付", "减免", "赔偿", "阶梯", "月度可用性", "年度赔付上限", "服务费减免"),
        ("contract_sla_term", "contract_penalty_tier"),
        (11, 12),
    ),
    # 满意度/评价覆盖（P08）
    (
        ("满意度", "评价", "评分", "均分"),
        ("ticket_satisfaction",),
        (8,),
    ),
    # 折扣/活动关联（P07, P10）
    (
        ("折扣", "优惠", "营销活动", "投放", "活动关联"),
        ("marketing_campaign",),
        (7, 10),
    ),
    # 订单状态四态、无 COMPLETED（P06）
    (
        ("订单状态", "已批准", "批准", "待审批", "已拒绝", "已取消", "pending_approval", "approved", "rejected", "cancelled"),
        ("sales_order",),
        (6,),
    ),
    # 文档/条款覆盖（P05）
    (
        ("文档", "条款", "主合同"),
        ("contract_document", "contract_clause"),
        (5,),
    ),
    # 合同与订单 1:1（P02）
    (
        ("合同", "服务合同"),
        ("service_contract",),
        (2,),
    ),
    # 派生指标表不在白名单（P01；prompt 侧会用脱敏措辞，不含排除表名）
    (
        ("指标", "异常", "归因", "metric", "anomaly", "派生"),
        (),
        (1,),
    ),
    # 时间/日期字面量（P09）
    (
        ("年", "月", "日", "截至", "时间", "日期", "季度", "半年", "年度", "当月", "本月", "今年", "去年", "窗口", "时点"),
        (),
        (9,),
    ),
)

_ASCII_RE = re.compile(r"^[a-z0-9_ .\-]+$")
_ASCII_WORD_RE = re.compile(r"[a-z0-9_]+")
GENERIC_COLUMN_WORDS = frozenset(
    {"id", "name", "status", "description", "text", "note", "page", "created_at", "updated_at", "type", "title"}
)


def normalize_question(question: str) -> str:
    """NFKC + 小写（保留空格，供 ASCII 边界匹配）。"""

    return unicodedata.normalize("NFKC", question or "").lower()


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", text)


def _has_cjk(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


def _normalize_keyword(keyword: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", keyword).lower()).strip()


@dataclass(frozen=True)
class _Term:
    keyword: str
    tables: tuple[str, ...]
    weight: int
    kind: str  # table | column | enum | synonym | metric
    metric_id: str | None = None


@dataclass(frozen=True)
class _Lexicon:
    terms: tuple[_Term, ...]
    # metric_id -> (keywords, weight)
    metric_keywords: tuple[tuple[str, tuple[str, ...], int], ...]


def build_lexicon(catalog: Catalog) -> _Lexicon:
    """从 catalog 动态构建确定性词表（只使用白名单表/列/枚举）。"""

    terms: list[_Term] = []
    seen: set[tuple[str, tuple[str, ...], str]] = set()

    def add(keyword: str, tables: tuple[str, ...] | list[str], weight: int, kind: str) -> None:
        kw = _normalize_keyword(keyword)
        if not kw:
            return
        allowed = tuple(t for t in dict.fromkeys(tables) if catalog.is_table_allowed(t))
        if not allowed:
            return
        key = (kw, allowed, kind)
        if key in seen:
            return
        seen.add(key)
        terms.append(_Term(keyword=kw, tables=allowed, weight=weight, kind=kind))

    for table in catalog.tables:
        add(table.name, (table.name,), 3, "table")
        add(table.name.replace("_", " "), (table.name,), 3, "table")
        if table.business_name:
            add(table.business_name, (table.name,), 3, "table")
        for col in table.columns:
            if col.name not in GENERIC_COLUMN_WORDS:
                add(col.name, (table.name,), 2, "column")
            for phrase in COLUMN_SYNONYMS.get((table.name, col.name), ()):
                add(phrase, (table.name,), 2, "column")
            if col.enum_values:
                for value in col.enum_values:
                    add(value, (table.name,), 3, "enum")
                    for alias in ENUM_ALIASES.get(value, ()):
                        add(alias, (table.name,), 3, "enum")
        for phrase, weight in TABLE_SYNONYMS.get(table.name, ()):
            if phrase == table.business_name or phrase == table.name:
                continue  # businessName/表名已计分，避免同词重复加权
            add(phrase, (table.name,), weight, "synonym")
        # 枚举中文别名也要能覆盖"同一别名跨表"的情况（如"进行中"）
        for col in table.columns:
            if col.enum_values:
                for value in col.enum_values:
                    for alias in ENUM_ALIASES.get(value, ()):
                        add(alias, (table.name,), 3, "enum")

    # 指标关键词（kind=metric；score 时只记 metric hits，不给表加分）
    metric_keywords: list[tuple[str, tuple[str, ...], int]] = []
    for metric in catalog.metrics:
        for kw in METRIC_KEYWORDS.get(metric.metric_id, (metric.metric_name,)):
            nkw = _normalize_keyword(kw)
            if nkw:
                metric_keywords.append((metric.metric_id, (nkw,), 2))
    return _Lexicon(terms=tuple(terms), metric_keywords=tuple(metric_keywords))


def _ascii_pattern(keyword: str) -> re.Pattern[str]:
    parts = [p for p in re.split(r"[\s_]+", keyword) if p]
    body = r"[\s_]+".join(re.escape(p) for p in parts)
    return re.compile(rf"(?<![a-z0-9_]){body}(?![a-z0-9_])")


def match_keyword(keyword: str, normalized: str, compact: str) -> bool:
    """关键词命中：中文按压缩子串，ASCII 按词边界（大小写不敏感）。"""

    if not keyword:
        return False
    if _has_cjk(keyword):
        return _compact(keyword) in compact
    return _ascii_pattern(keyword).search(normalized) is not None


def _empty_trace() -> dict[str, Any]:
    return {}


def _graph(catalog: Catalog) -> dict[str, list[tuple[str, Relationship]]]:
    adj: dict[str, list[tuple[str, Relationship]]] = {t.name: [] for t in catalog.tables}
    order = {t.name: i for i, t in enumerate(catalog.tables)}
    for rel in catalog.relationships:
        if not (catalog.is_table_allowed(rel.from_table) and catalog.is_table_allowed(rel.to_table)):
            continue
        adj[rel.from_table].append((rel.to_table, rel))
        adj[rel.to_table].append((rel.from_table, rel))
    for neighbors in adj.values():
        neighbors.sort(
            key=lambda item: (order.get(item[0], 999), item[1].from_table, item[1].to_table)
        )
    return adj


def _edge_between(catalog: Catalog, a: str, b: str) -> Relationship | None:
    rels = catalog.relation_between(a, b)
    return rels[0] if rels else None


def _shortest_path(
    adj: dict[str, list[tuple[str, Relationship]]], sources: set[str], target: str
) -> list[str] | None:
    if target in sources:
        return [target]
    prev: dict[str, str | None] = {s: None for s in sources}
    queue: deque[str] = deque(sorted(sources))
    while queue:
        cur = queue.popleft()
        for nxt, _rel in adj.get(cur, ()):
            if nxt in prev:
                continue
            prev[nxt] = cur
            if nxt == target:
                path = [target]
                node: str | None = target
                while prev[node] is not None:
                    node = prev[node]
                    path.append(node)
                return list(reversed(path))
            queue.append(nxt)
    return None


def _relation_closure(
    catalog: Catalog,
    adj: dict[str, list[tuple[str, Relationship]]],
    ranked: list[tuple[str, int]],
    helper_candidates: set[str],
) -> tuple[list[str], list[dict[str, Any]], str | None]:
    """按分数顺序把强候选连成一棵树；返回 (selected, dropped, failure_reason)。

    路径上若经过分数 ≥2 的候选表（helper candidate），它本来就在候选里，不消耗
    1 张桥表预算；其余中间表才算桥表（最多 ``BRIDGE_BUDGET`` 张）。总表数 ≤
    ``MAX_TABLES``。
    """

    selected: list[str] = []
    dropped: list[dict[str, Any]] = []
    top = ranked[0][1]
    bridge_used = 0
    for table, score in ranked:
        if table in selected:
            continue
        if not selected:
            selected.append(table)
            continue
        path = _shortest_path(adj, set(selected), table)
        if path is None:
            # 白名单关系图不应断开；保守回退
            if score >= max(MIN_TOP_SCORE, math.ceil(top * STRONG_DROP_RATIO)):
                return selected, dropped, "disconnected"
            dropped.append({"table": table, "score": score, "reason": "disconnected"})
            continue
        intermediates = [t for t in path[1:-1] if t not in selected]
        bridge_additions = [t for t in intermediates if t not in helper_candidates]
        if bridge_used + len(bridge_additions) > BRIDGE_BUDGET:
            if score >= max(MIN_TOP_SCORE, math.ceil(top * STRONG_DROP_RATIO)):
                return selected, dropped, "bridge_budget_exceeded"
            dropped.append({"table": table, "score": score, "reason": "bridge_budget"})
            continue
        if len(selected) + len(intermediates) + 1 > MAX_TABLES:
            if score >= max(MIN_TOP_SCORE, math.ceil(top * STRONG_DROP_RATIO)):
                return selected, dropped, "table_budget_exceeded"
            dropped.append({"table": table, "score": score, "reason": "table_budget"})
            continue
        for bridge in intermediates:
            selected.append(bridge)
            if bridge not in helper_candidates:
                bridge_used += 1
        selected.append(table)
    return selected, dropped, None


def _fill_to_minimum(
    catalog: Catalog,
    adj: dict[str, list[tuple[str, Relationship]]],
    selected: list[str],
    scores: dict[str, int],
) -> list[str]:
    """闭包后不足 MIN_TABLES 时，从被选表邻接表按（分数、目录顺序）补足。"""

    order = {t.name: i for i, t in enumerate(catalog.tables)}
    current = list(selected)
    while len(current) < MIN_TABLES:
        current_set = set(current)
        frontier: set[str] = set()
        for t in current:
            for nxt, _rel in adj.get(t, ()):
                if nxt not in current_set:
                    frontier.add(nxt)
        if not frontier:
            break
        nxt_table = min(frontier, key=lambda name: (-scores.get(name, 0), order.get(name, 999)))
        current.append(nxt_table)
    return current


def _add_adjacent_candidates(
    catalog: Catalog,
    adj: dict[str, list[tuple[str, Relationship]]],
    selected: list[str],
    scored: list[tuple[str, int]],
) -> list[str]:
    """把与已选表直接相邻、分数 ≥2 的候选补进来（不引入新桥；最多到 MAX_TABLES）。"""

    order = {t.name: i for i, t in enumerate(catalog.tables)}
    current = list(selected)
    while len(current) < MAX_TABLES:
        current_set = set(current)
        adjacent = {
            nxt
            for t in current
            for nxt, _rel in adj.get(t, ())
            if nxt not in current_set
        }
        extras = [(t, s) for t, s in scored if t in adjacent and s >= MIN_TOP_SCORE]
        if not extras:
            break
        extras.sort(key=lambda kv: (-kv[1], order.get(kv[0], 999)))
        current.append(extras[0][0])
    return current


def _components(adj: dict[str, list[tuple[str, Relationship]]], catalog: Catalog) -> dict[str, int]:
    comp: dict[str, int] = {}
    cid = 0
    for table in catalog.tables:
        if table.name in comp:
            continue
        stack = [table.name]
        comp[table.name] = cid
        while stack:
            cur = stack.pop()
            for nxt, _rel in adj.get(cur, ()):
                if nxt not in comp:
                    comp[nxt] = cid
                    stack.append(nxt)
        cid += 1
    return comp


def select_pitfalls(
    catalog: Catalog, selected_tables: set[str], normalized: str, compact: str
) -> list[tuple[str, str]]:
    """按规则选 pitfalls（最多 4 条）；返回 [(id, raw_text)]，顺序确定性。"""

    chosen: list[int] = []
    for keywords, tables_any, ids in PITFALL_RULES:
        kw_hit = any(match_keyword(_normalize_keyword(k), normalized, compact) for k in keywords)
        table_hit = bool(tables_any and selected_tables.intersection(tables_any))
        if kw_hit or table_hit:
            for pid in ids:
                if 1 <= pid <= len(catalog.pitfalls) and pid not in chosen:
                    chosen.append(pid)
    chosen = chosen[:MAX_PITFALLS]
    return [(f"P{pid:02d}", catalog.pitfalls[pid - 1]) for pid in chosen]


def _select_metrics(
    catalog: Catalog, normalized: str, compact: str
) -> list[Metric]:
    scored: list[tuple[int, int, Metric]] = []
    for idx, metric in enumerate(catalog.metrics):
        keywords = METRIC_KEYWORDS.get(metric.metric_id, (metric.metric_name,))
        direct = 0
        for kw in keywords:
            if match_keyword(_normalize_keyword(kw), normalized, compact):
                direct += 2
        if direct > 0:
            scored.append((-direct, idx, metric))
    scored.sort(key=lambda item: (item[0], item[1]))
    return [metric for _neg, _idx, metric in scored[:MAX_METRICS]]


@dataclass(frozen=True)
class LinkResult:
    """schema linking 结果；``prompts.build_messages`` 消费它，``as_trace`` 进结果 trace。"""

    linking_mode: str  # "linked" | "full_fallback"
    tables: tuple[str, ...]
    allowed_tables: tuple[str, ...]
    candidates: tuple[dict[str, Any], ...]
    dropped: tuple[dict[str, Any], ...]
    relations: tuple[Relationship, ...]
    metrics: tuple[Metric, ...]
    pitfalls: tuple[tuple[str, str], ...]
    reason: str
    bridge_tables: tuple[str, ...]
    catalog_digest: str
    dataset_version: str
    as_of_date: str
    window: tuple[str, str]

    def table_objects(self, catalog: Catalog) -> list[CatalogTable]:
        out: list[CatalogTable] = []
        for name in self.tables:
            t = catalog.table(name)
            if t is not None:
                out.append(t)
        return out

    def as_trace(self) -> dict[str, Any]:
        """可序列化 trace（不含问题原文、不含排除表/列名）。"""

        return {
            "linking_mode": self.linking_mode,
            "tables": list(self.tables),
            "allowed_tables": list(self.allowed_tables),
            "candidates": [dict(c) for c in self.candidates],
            "dropped": [dict(d) for d in self.dropped],
            "relations": [r.to_dict() for r in self.relations],
            "metrics": [m.metric_id for m in self.metrics],
            "pitfalls": [pid for pid, _text in self.pitfalls],
            "reason": self.reason,
            "bridge_tables": list(self.bridge_tables),
            "catalog_digest": self.catalog_digest,
            "dataset_version": self.dataset_version,
            "as_of_date": self.as_of_date,
            "window": {"start": self.window[0], "end": self.window[1]},
        }

    def to_dict(self) -> dict[str, Any]:
        return self.as_trace()


def _full_fallback(
    catalog: Catalog,
    *,
    candidates: list[dict[str, Any]],
    dropped: list[dict[str, Any]],
    reason: str,
) -> LinkResult:
    return LinkResult(
        linking_mode="full_fallback",
        tables=tuple(catalog.allowed_tables),
        allowed_tables=tuple(catalog.allowed_tables),
        candidates=tuple(candidates),
        dropped=tuple(dropped),
        relations=tuple(catalog.relationships),
        metrics=tuple(catalog.metrics),
        pitfalls=tuple(
            (f"P{i + 1:02d}", text) for i, text in enumerate(catalog.pitfalls)
        ),
        reason=reason,
        bridge_tables=(),
        catalog_digest=catalog.digest,
        dataset_version=catalog.dataset_version,
        as_of_date=catalog.as_of_date,
        window=(catalog.window_start, catalog.window_end),
    )


def link_question(catalog: Catalog, question: str) -> LinkResult:
    """确定性地把自然语言问题链接到 v2 白名单 schema。"""

    normalized = normalize_question(question)
    compact = _compact(normalized)
    lexicon = build_lexicon(catalog)

    scores: dict[str, int] = {}
    hits: dict[str, list[str]] = {}

    def record(table: str, weight: int, keyword: str) -> None:
        if not catalog.is_table_allowed(table):
            return
        scores[table] = scores.get(table, 0) + weight
        bucket = hits.setdefault(table, [])
        if keyword not in bucket:
            bucket.append(keyword)

    for term in lexicon.terms:
        if not match_keyword(term.keyword, normalized, compact):
            continue
        for table in term.tables:
            record(table, term.weight, term.keyword)

    order = {t.name: i for i, t in enumerate(catalog.tables)}
    ranked_all = sorted(scores.items(), key=lambda kv: (-kv[1], order.get(kv[0], 999)))
    candidate_traces = [
        {"table": table, "score": score, "hits": hits.get(table, [])[:10]}
        for table, score in ranked_all
    ]

    if not ranked_all:
        return _full_fallback(
            catalog, candidates=[], dropped=[], reason="no_match"
        )
    top_score = ranked_all[0][1]
    if top_score < MIN_TOP_SCORE:
        return _full_fallback(
            catalog,
            candidates=candidate_traces,
            dropped=[
                {"table": t, "score": s, "reason": "below_threshold"}
                for t, s in ranked_all
            ],
            reason="below_threshold",
        )

    adj = _graph(catalog)
    # 若存在跨连通分量的命中候选（如 user_role 在 25 边图中是孤立表），无法用 ≤1
    # 张桥表连通 → 按规划回退全量目录（仍包含全部 16 表，模型可按列描述 join）。
    components = _components(adj, catalog)
    top_component = components.get(ranked_all[0][0])
    cross_component = [
        (t, s) for t, s in ranked_all[1:] if s >= MIN_TOP_SCORE and components.get(t) != top_component
    ]
    if cross_component:
        return _full_fallback(
            catalog,
            candidates=candidate_traces,
            dropped=[
                {"table": t, "score": s, "reason": "disconnected"}
                for t, s in cross_component
            ],
            reason="disconnected",
        )

    # 顶分封顶后再取 50%，避免同义短语叠加（长短语 + 短语子串）把阈值抬得过高
    threshold = max(
        MIN_TOP_SCORE, math.ceil(min(top_score, TOP_SCORE_CAP) * TOP_RATIO)
    )
    strong = [(t, s) for t, s in ranked_all if s >= threshold][:MAX_STRONG_TABLES]
    helper_candidates = {t for t, s in ranked_all if s >= MIN_TOP_SCORE}

    selected, closure_dropped, closure_failure = _relation_closure(
        catalog, adj, strong, helper_candidates
    )
    if closure_failure is not None:
        return _full_fallback(
            catalog,
            candidates=candidate_traces,
            dropped=[
                {"table": t, "score": s, "reason": closure_failure} for t, s in strong
            ],
            reason=closure_failure,
        )

    selected = _fill_to_minimum(catalog, adj, selected, scores)
    selected = _add_adjacent_candidates(catalog, adj, selected, ranked_all)
    # 保持目录顺序，prompt/trace 可复现
    selected_set = set(selected) & set(catalog.allowed_tables)
    final_tables = tuple(t for t in catalog.allowed_tables if t in selected_set)
    final_set = set(final_tables)

    if len(final_tables) < MIN_TABLES:
        return _full_fallback(
            catalog,
            candidates=candidate_traces,
            dropped=[
                {"table": t, "score": s, "reason": "insufficient_tables"}
                for t, s in ranked_all
                if t not in final_set
            ],
            reason="insufficient_tables",
        )

    # dropped = 有分但未进最终表的候选（含低于阈值、桥预算不足、超出强候选上限）
    dropped: list[dict[str, Any]] = []
    drop_reason = {d["table"]: d["reason"] for d in closure_dropped}
    for table, score in ranked_all:
        if table in final_set:
            continue
        if table in drop_reason:
            reason = drop_reason[table]
        elif score < MIN_TOP_SCORE or score < threshold:
            reason = "below_threshold"
        else:
            reason = "candidate_limit"
        dropped.append({"table": table, "score": score, "reason": reason})

    relations = tuple(catalog.relations_for_tables(final_tables))
    metric_objs = _select_metrics(catalog, normalized, compact)
    pitfalls = select_pitfalls(catalog, final_set, normalized, compact)
    strong_names = {s for s, _ in strong}
    bridge_tables = tuple(t for t in final_tables if t not in strong_names)

    return LinkResult(
        linking_mode="linked",
        tables=final_tables,
        allowed_tables=tuple(catalog.allowed_tables),
        candidates=tuple(candidate_traces),
        dropped=tuple(dropped),
        relations=relations,
        metrics=tuple(metric_objs),
        pitfalls=tuple(pitfalls),
        reason="matched",
        bridge_tables=bridge_tables,
        catalog_digest=catalog.digest,
        dataset_version=catalog.dataset_version,
        as_of_date=catalog.as_of_date,
        window=(catalog.window_start, catalog.window_end),
    )


__all__ = [
    "LinkResult",
    "build_lexicon",
    "link_question",
    "match_keyword",
    "normalize_question",
    "select_pitfalls",
]
