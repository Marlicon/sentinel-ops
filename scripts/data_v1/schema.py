"""sentinelops_data_v1 冻结表结构与数据字典元数据。

这里同时驱动三件事，避免字典与库表漂移：
1. SQLite 冻结包 DDL（离线评测）；
2. 项目一 MySQL 迁移/导入 SQL 的字段清单；
3. D3 的 text2sql 数据字典（说明、枚举、单位、示例、text2sql_allowed）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Column:
    name: str
    type: str
    nullable: bool
    description: str
    semantic: str = "dimension"  # id | dimension | enum | time | measure | text | flag | json
    enum: tuple[str, ...] | None = None
    unit: str | None = None
    example: Any = None
    allow: bool | None = None      # None = 跟随表是否 text2sql_allowed
    sensitive: bool = False
    note: str | None = None


@dataclass(frozen=True)
class Table:
    name: str
    business_name: str
    description: str
    grain: str
    primary_key: tuple[str, ...]
    text2sql_allowed: bool
    columns: tuple[Column, ...]
    time_column: str | None = None
    note: str | None = None
    indexes: tuple[tuple[str, ...], ...] = field(default_factory=tuple)


def C(name: str, type_: str, nullable: bool, description: str, semantic: str = "dimension", **kwargs: Any) -> Column:
    return Column(name=name, type=type_, nullable=nullable, description=description, semantic=semantic, **kwargs)


TABLES: tuple[Table, ...] = (
    Table(
        "enterprise_customer", "企业客户", "政企客户主数据；每行一家企业。",
        "一行 = 一家企业客户", ("id",), True, (
            C("id", "BIGINT", False, "企业主键，其他表的 enterprise_id 指向它", "id", example=1),
            C("enterprise_name", "VARCHAR(200)", False, "企业展示名称", "dimension", example="客户企业01"),
            C("credit_code", "VARCHAR(32)", False, "统一社会信用代码（演示环境为虚构值）", "dimension", example="91440000MASK0001X"),
            C("industry", "VARCHAR(100)", False, "行业", "enum", enum=("制造", "金融", "政务", "医疗", "教育", "物流"), example="制造"),
            C("region", "VARCHAR(100)", False, "所属大区", "enum", enum=("华东", "华南", "华北", "西南", "华中", "东北"), example="华南"),
            C("status", "VARCHAR(32)", False, "企业状态", "enum", enum=("ACTIVE", "INACTIVE"), example="ACTIVE"),
            C("created_at", "DATETIME", False, "建档时间", "time", example="2025-07-01 00:00:00"),
            C("updated_at", "DATETIME", False, "最近更新资料时间", "time", example="2025-07-01 00:00:00"),
        ),
    ),
    Table(
        "product_package", "产品套餐", "可销售的运营商产品目录；8 个产品编码沿用既有定义。",
        "一行 = 一个产品套餐", ("id",), True, (
            C("id", "BIGINT", False, "产品主键", "id", example=1),
            C("product_code", "VARCHAR(64)", False, "产品编码", "dimension", example="IOT-BASE"),
            C("product_name", "VARCHAR(200)", False, "产品名称", "dimension", example="物联网基础套件"),
            C("description", "VARCHAR(1000)", False, "产品说明", "text"),
            C("billing_cycle", "VARCHAR(32)", False, "计费周期", "enum", enum=("MONTHLY", "YEARLY"), example="MONTHLY"),
            C("monthly_price", "DECIMAL(12,2)", False, "月单价（元/月）", "measure", unit="元/月", example=3159.43),
            C("target_customer_type", "VARCHAR(64)", False, "适用客户类型", "enum", enum=("ENTERPRISE",), example="ENTERPRISE"),
            C("status", "VARCHAR(32)", False, "产品状态", "enum", enum=("DRAFT", "ON_SALE", "OFF_SALE"), example="ON_SALE"),
            C("created_at", "DATETIME", False, "产品建档时间", "time"),
        ),
    ),
    Table(
        "marketing_campaign", "营销活动", "区域营销活动；活动按区域投放，订单可在活动期内引用。",
        "一行 = 一个区域营销活动", ("id",), True, (
            C("id", "BIGINT", False, "活动主键", "id", example=1),
            C("campaign_name", "VARCHAR(200)", False, "活动名称", "dimension"),
            C("campaign_type", "VARCHAR(64)", False, "活动类型", "enum", enum=("DISCOUNT", "COUPON", "REFERRAL"), example="DISCOUNT"),
            C("region", "VARCHAR(100)", False, "活动投放区域；订单活动关联必须同区域", "enum",
              enum=("华东", "华南", "华北", "西南", "华中", "东北"), example="华东",
              note="v1 为 marketing_campaign 新增的列（旧表没有区域），满足活动关联同区域校验。"),
            C("discount_rate", "DECIMAL(5,2)", True, "折扣系数：0.90=九折，1.00=原价，NULL=无折扣", "measure", example=0.90),
            C("start_at", "DATETIME", False, "活动开始时间（含）", "time"),
            C("end_at", "DATETIME", False, "活动结束时间（含）", "time"),
            C("status", "VARCHAR(32)", False, "活动状态：DRAFT 未投放、ACTIVE 统计日进行中、ENDED 已结束", "enum",
              enum=("DRAFT", "ACTIVE", "ENDED"), example="ENDED"),
            C("created_by", "BIGINT", False, "创建活动的平台运营 user_account.id", "id"),
            C("created_at", "DATETIME", False, "活动创建时间", "time"),
        ),
    ),
    Table(
        "user_account", "用户账号", "平台登录账号与业务参照用户；v1 基线只有两个 OPS_ADMIN 可登录账号。",
        "一行 = 一个用户/参照用户", ("id",), True, (
            C("id", "BIGINT", False, "用户主键", "id", example=1),
            C("enterprise_id", "BIGINT", True, "所属企业；NULL=平台人员", "id"),
            C("username", "VARCHAR(100)", False, "登录名", "dimension", example="ops_admin"),
            C("display_name", "VARCHAR(100)", False, "显示名称", "dimension", example="平台运营管理员"),
            C("password_hash", "VARCHAR(255)", False, "密码摘要；敏感列，禁止 sql-query 查询", "text",
              allow=False, sensitive=True, note="V1 敏感列黑名单：text2sql_allowed=false。"),
            C("status", "VARCHAR(32)", False, "账号状态", "enum", enum=("ACTIVE", "LOCKED", "DISABLED"), example="ACTIVE"),
            C("created_at", "DATETIME", False, "账号创建时间", "time"),
        ),
    ),
    Table(
        "user_role", "用户角色", "账号—角色多对多关系；v1 基线只给 2 个 OPS_ADMIN 账号授予角色。",
        "一行 = 一个账号的一个角色", ("user_id", "role_code"), True, (
            C("user_id", "BIGINT", False, "user_account.id", "id"),
            C("role_code", "VARCHAR(64)", False, "角色码", "enum",
              enum=("OPS_ADMIN", "CUSTOMER_MANAGER", "ENTERPRISE_ADMIN", "SERVICE_AGENT"), example="OPS_ADMIN"),
        ),
    ),
    Table(
        "customer_manager_assignment", "客户经理分配", "客户经理与企业客户的负责关系；v1 每家企业恰好 1 位基线经理。",
        "一行 = 一个企业—经理分配", ("enterprise_id", "manager_id"), True, (
            C("enterprise_id", "BIGINT", False, "enterprise_customer.id", "id"),
            C("manager_id", "BIGINT", False, "客户经理参照用户 user_account.id", "id"),
            C("assigned_at", "DATETIME", False, "分配时间", "time"),
        ),
        note="demo_manager overlay 另追加 12 条分配，不计入基线 72 条。",
    ),
    Table(
        "sales_lead", "销售线索", "客户经理前期跟进线索；每条线索属于一家企业、一名经理。",
        "一行 = 一条销售线索", ("id",), True, (
            C("id", "BIGINT", False, "线索主键", "id"),
            C("enterprise_id", "BIGINT", False, "线索所属企业", "id"),
            C("manager_id", "BIGINT", False, "跟进经理（该企业已分配经理）", "id"),
            C("source", "VARCHAR(64)", False, "线索来源", "enum",
              enum=("WEB_CAMPAIGN", "PARTNER", "EXHIBITION", "REFERRAL", "OUTBOUND"), example="WEB_CAMPAIGN"),
            C("contact_name", "VARCHAR(100)", False, "联系人姓名", "dimension"),
            C("contact_phone", "VARCHAR(32)", False, "联系人手机号；敏感列，禁止 sql-query 查询", "text",
              allow=False, sensitive=True, note="V1 敏感列黑名单：text2sql_allowed=false。"),
            C("stage", "VARCHAR(32)", False, "线索阶段", "enum",
              enum=("NEW", "QUALIFIED", "PROPOSAL", "WON", "LOST"), example="QUALIFIED"),
            C("next_follow_up_at", "DATETIME", True, "下一次跟进时间；已成交/已流失为 NULL，其余不晚于 as_of", "time"),
            C("created_at", "DATETIME", False, "线索创建时间", "time"),
            C("updated_at", "DATETIME", False, "线索最近更新时间", "time"),
        ),
    ),
    Table(
        "sales_order", "销售订单", "产品订购记录；所有指标与合同都从订单链路出发。",
        "一行 = 一笔订单", ("id",), True, (
            C("id", "BIGINT", False, "订单主键", "id"),
            C("order_no", "VARCHAR(64)", False, "订单编号，唯一", "dimension"),
            C("enterprise_id", "BIGINT", False, "下单企业", "id"),
            C("product_id", "BIGINT", False, "产品", "id"),
            C("manager_id", "BIGINT", False, "负责该企业的客户经理", "id"),
            C("campaign_id", "BIGINT", True, "关联活动；必须同区域且下单时间在活动期内；允许 NULL", "id"),
            C("quantity", "INT", False, "订购数量", "measure", unit="套"),
            C("total_amount", "DECIMAL(12,2)", False, "订单金额快照（元）", "measure", unit="元"),
            C("version", "INT", False, "乐观锁/状态流转版本号", "measure"),
            C("status", "VARCHAR(32)", False, "订单状态", "enum",
              enum=("PENDING_APPROVAL", "APPROVED", "REJECTED", "CANCELLED"), example="APPROVED"),
            C("ordered_at", "DATETIME", False, "下单时间", "time"),
            C("updated_at", "DATETIME", False, "最近状态更新时间", "time"),
        ),
        time_column="ordered_at",
    ),
    Table(
        "service_contract", "服务合同", "订单审批通过后生成的履约合同；v1 与 APPROVED 订单严格 1:1。",
        "一行 = 一份合同（同时对应一张已批准订单）", ("id",), True, (
            C("id", "BIGINT", False, "合同主键", "id"),
            C("contract_no", "VARCHAR(64)", False, "合同号，唯一；文档/条款表通过它关联", "dimension"),
            C("order_id", "BIGINT", False, "来源订单；唯一，只有 APPROVED 订单有合同", "id"),
            C("enterprise_id", "BIGINT", False, "合同所属企业，必须与订单企业一致", "id"),
            C("start_date", "DATE", False, "合同生效日", "time"),
            C("end_date", "DATE", False, "合同到期日（含）", "time"),
            C("amount", "DECIMAL(12,2)", False, "合同金额（元）", "measure", unit="元"),
            C("status", "VARCHAR(32)", False, "合同状态（as_of 时点）；v1 不产生 DRAFT", "enum",
              enum=("ACTIVE", "EXPIRED", "TERMINATED"), example="ACTIVE"),
        ),
        time_column="start_date",
    ),
    Table(
        "service_ticket", "服务工单", "合同履约后的客户报障/服务请求；SLA 与满意度指标的事实表。",
        "一行 = 一张工单", ("id",), True, (
            C("id", "BIGINT", False, "工单主键", "id"),
            C("ticket_no", "VARCHAR(64)", False, "工单编号，唯一", "dimension"),
            C("enterprise_id", "BIGINT", False, "报障企业", "id"),
            C("contract_id", "BIGINT", True, "关联合同；非空 ≥95%，且合同企业必须一致", "id"),
            C("created_by", "BIGINT", False, "创建人工单的参照用户 user_account.id", "id"),
            C("assignee_id", "BIGINT", True, "处理客服参照用户 user_account.id；非空 ≥95%", "id"),
            C("category", "VARCHAR(64)", False, "问题类别", "enum", enum=("CLOUD", "IOT", "NETWORK", "ACCOUNT")),
            C("priority", "VARCHAR(32)", False, "优先级", "enum", enum=("LOW", "NORMAL", "HIGH", "URGENT")),
            C("title", "VARCHAR(200)", False, "工单摘要", "text"),
            C("description", "VARCHAR(2000)", False, "问题详细描述", "text"),
            C("status", "VARCHAR(32)", False, "工单状态", "enum", enum=("OPEN", "IN_PROGRESS", "RESOLVED", "CLOSED")),
            C("version", "INT", False, "乐观锁/状态流转版本号", "measure"),
            C("sla_deadline", "DATETIME", False, "SLA 截止时间，恒晚于 created_at", "time"),
            C("resolved_at", "DATETIME", True, "实际解决时间；RESOLVED/CLOSED 非空，OPEN/IN_PROGRESS 为空", "time"),
            C("created_at", "DATETIME", False, "工单创建时间", "time"),
            C("updated_at", "DATETIME", False, "工单最近更新时间", "time"),
        ),
        time_column="created_at",
    ),
    Table(
        "ticket_satisfaction", "工单满意度", "已关闭工单的客户评价；每单最多一条。",
        "一行 = 一条工单评价", ("id",), True, (
            C("id", "BIGINT", False, "评价主键", "id"),
            C("ticket_id", "BIGINT", False, "service_ticket.id，唯一；只对应 CLOSED 工单", "id"),
            C("score", "TINYINT", False, "满意度评分（1 最低，5 最高）", "measure", unit="分（1–5）"),
            C("comment", "VARCHAR(1000)", True, "评价内容", "text"),
            C("created_at", "DATETIME", False, "评价时间，晚于工单 resolved_at", "time"),
        ),
        time_column="created_at",
    ),
    Table(
        "agent_metric_daily", "指标日表（派生）", "由 v1 业务事实按冻结口径离线计算的派生分析数据；不属于 sql-query 表白名单。",
        "一行 = 一条事实观测或一条逐日存量快照（不是独立随机数）", ("id",), False, tuple(
            C(name, typ, nullable, desc, semantic, allow=False)
            for name, typ, nullable, desc, semantic in (
                ("id", "BIGINT", False, "行主键", "id"),
                ("enterprise_id", "BIGINT", False, "归属企业 id（事实所属企业；不再按区域硬编码 1/2）", "id"),
                ("metric_id", "VARCHAR(64)", False, "指标目录 id（10 个之一）", "dimension"),
                ("stat_date", "DATE", False, "统计日期/业务日期", "time"),
                ("region", "VARCHAR(64)", True, "企业所在区域（物化维度）", "dimension"),
                ("industry", "VARCHAR(100)", True, "企业所属行业（物化维度）", "dimension"),
                ("category", "VARCHAR(64)", True, "工单类别（仅工单类指标）", "dimension"),
                ("product_code", "VARCHAR(64)", True, "产品编码（订单/工单类指标；视图别名 product）", "dimension"),
                ("campaign_id", "BIGINT", True, "活动 id（订单类指标；视图别名 campaign）", "id"),
                ("priority", "VARCHAR(32)", True, "工单优先级（仅工单类指标）", "dimension"),
                ("assignee_id", "BIGINT", True, "工单处理人 id（仅工单类指标）", "id"),
                ("value", "DECIMAL(18,4)", False, "指标观测值：计数/金额=1或金额，0/1标记或评分；聚合用 SUM 或 AVG", "measure"),
                ("anomaly_case_id", "VARCHAR(64)", True, "异常案例标注（若有）；正常行为 NULL", "dimension"),
            )
        ),
        time_column="stat_date",
        note="V1 禁止 sql-query 访问；继续走既有 /api/v1/queries 指标接口。",
    ),
    Table(
        "agent_runtime_anomaly", "运行态异常事件", "冻结指标数据后生成的异常案例运行态视图；不含 ground truth。不属于 sql-query 表白名单。",
        "一行 = 一个异常案例", ("case_id",), False, (
            C("case_id", "VARCHAR(64)", False, "异常案例 id，唯一", "id", allow=False),
            C("enterprise_id", "BIGINT", False, "归属企业；平台级范围=0（不按区域硬编码企业）", "id", allow=False),
            C("detected_at", "DATETIME", False, "检出时间（基线窗口内）", "time", allow=False),
            C("window_start", "DATETIME", False, "异常观察窗口开始", "time", allow=False),
            C("window_end", "DATETIME", False, "异常观察窗口结束", "time", allow=False),
            C("metric_id", "VARCHAR(64)", False, "指标 id", "dimension", allow=False),
            C("metric_name", "VARCHAR(128)", False, "指标中文名", "dimension", allow=False),
            C("scope_json", "JSON", False, "异常范围 JSON（region/industry 等取值均存在于基线）", "json", allow=False),
            C("observed_value", "DECIMAL(18,4)", True, "观察窗口指标值（可由 agent_metric_daily 回查）", "measure", allow=False),
            C("baseline_value", "DECIMAL(18,4)", True, "基线窗口指标值（可由 agent_metric_daily 回查）", "measure", allow=False),
            C("deviation_ratio", "DECIMAL(18,4)", True, "相对基线偏离比例", "measure", allow=False),
            C("zscore", "DECIMAL(18,4)", True, "相对基线波动显著性", "measure", allow=False),
            C("symptom_text", "TEXT", False, "面向用户的异常症状描述", "text", allow=False),
        ),
        time_column="detected_at",
    ),
    Table(
        "contract_document", "合同文档主数据", "合同文档级主数据；一份合同号一份主文档，24 份文档覆盖 24 家客户。",
        "一行 = 一份合同文档（contract_no 唯一）", ("document_id",), True, (
            C("document_id", "VARCHAR(64)", False, "文档主键", "id"),
            C("contract_no", "VARCHAR(64)", False, "合同号，唯一，对应 service_contract.contract_no", "dimension"),
            C("enterprise_id", "BIGINT", False, "客户企业 id，必须与合同所属企业一致", "id"),
            C("customer_name", "VARCHAR(200)", False, "客户名称", "dimension"),
            C("doc_type", "VARCHAR(16)", False, "文档类型", "enum", enum=("MAIN",), example="MAIN"),
            C("confidentiality", "VARCHAR(16)", False, "密级", "enum", enum=("内部", "机密"), example="内部"),
            C("tenant", "VARCHAR(64)", False, "租户标识（演示环境 default）", "dimension"),
            C("created_at", "DATETIME", False, "入库时间", "time"),
            C("updated_at", "DATETIME", False, "最近更新时间", "time"),
        ),
    ),
    Table(
        "contract_version", "合同版本", "主合同与补充协议版本；锚点 23 个版本 + 新增 14 份主合同 = 37 个版本。",
        "一行 = 某合同的一个版本（V1.0 主合同，V2.0/V3.0 补充协议）", ("version_id",), True, (
            C("version_id", "VARCHAR(64)", False, "版本主键", "id"),
            C("document_id", "VARCHAR(64)", False, "所属合同文档 contract_document.document_id", "id"),
            C("contract_no", "VARCHAR(64)", False, "合同号（冗余便于关联，与 document/service_contract 一致）", "dimension"),
            C("version", "VARCHAR(16)", False, "版本号（V1.0/…）", "dimension"),
            C("doc_type", "VARCHAR(16)", False, "版本类型 MAIN=主合同，SUPPLEMENT=补充协议", "enum", enum=("MAIN", "SUPPLEMENT")),
            C("effective_from", "DATE", False, "本版本生效日（含）", "time"),
            C("effective_to", "DATE", False, "本版本截至日（含）；补充协议继承或调整主合同终止日", "time"),
            C("page_count", "INT", False, "原文页数", "measure", unit="页"),
            C("source_path", "VARCHAR(512)", False, "原文受控存储相对路径；敏感，禁止 sql-query 查询", "text",
              allow=False, sensitive=True, note="V1 敏感列黑名单：text2sql_allowed=false。"),
            C("source_name", "VARCHAR(255)", False, "原文文件名", "text"),
            C("sha256", "CHAR(64)", False, "原文文件 SHA-256，与归档 manifest 一致", "dimension"),
            C("tables_json", "JSON", True, "原文表格（caption/page/rows）结构化快照；仅供归档，不在 SQL 白名单", "json", allow=False),
        ),
        time_column="effective_from",
    ),
    Table(
        "contract_clause", "合同条款", "合同条款全文与定位；正文/条款号/页码保持原文锚点不变。",
        "一行 = 一个版本的一条条款", ("clause_id",), True, (
            C("clause_id", "VARCHAR(128)", False, "条款主键（version_id:clause_no）", "id"),
            C("version_id", "VARCHAR(64)", False, "contract_version.version_id", "id"),
            C("clause_no", "VARCHAR(32)", False, "条款号（如 1.1、6.2）", "dimension"),
            C("article_no", "INT", False, "条号", "dimension"),
            C("article_title", "VARCHAR(200)", False, "条标题", "dimension"),
            C("text", "TEXT", False, "条款全文（原文文本）", "text"),
            C("page", "INT", False, "条款所在页码（原文）", "measure", unit="页"),
            C("sort_key", "INT", False, "条款在版本内顺序", "measure"),
            C("raw_label", "VARCHAR(64)", False, "解析时原始标签（原文锚点）", "text"),
            C("confidence", "DECIMAL(5,4)", False, "条款抽取置信度 0–1", "measure"),
        ),
    ),
    Table(
        "contract_sla_term", "合同 SLA/赔付参数（版本生效快照）", "每个版本生效日的完整有效值快照：继承前版并应用补充协议显式变更。",
        "一行 = 一个合同版本的一个 term_code", ("id",), True, (
            C("id", "BIGINT", False, "主键", "id"),
            C("contract_no", "VARCHAR(64)", False, "合同号", "dimension"),
            C("version_id", "VARCHAR(64)", False, "版本（快照所属版本）", "id"),
            C("term_code", "VARCHAR(64)", False, "条款参数编码", "enum",
              enum=("monthly_availability", "p1_response", "p1_recovery", "p2_response", "p3_response",
                    "penalty_single_incident_cap", "penalty_annual_cap")),
            C("term_name", "VARCHAR(100)", False, "参数中文名", "dimension"),
            C("value_text", "VARCHAR(64)", False, "原文取值文本（如 99.50%、15 分钟、2 小时）", "dimension"),
            C("value_num", "DECIMAL(12,2)", False, "可比较数值：可用性单位 %，时限统一换算为分钟，上限单位 %", "measure"),
            C("unit", "VARCHAR(32)", False, "数值单位：%、分钟", "dimension"),
            C("cycle", "VARCHAR(32)", False, "统计周期（自然月/单次事件/单次事故/年度累计）", "dimension"),
            C("source_clause_no", "VARCHAR(32)", False, "本值来源条款号", "dimension"),
            C("source_page", "INT", False, "本值来源页码", "measure", unit="页"),
            C("source_version_id", "VARCHAR(64)", False, "本值最初设定的版本（补充协议覆盖时指向补充协议版本）", "id"),
        ),
        note="可用性/响应等时限 value_num 统一为分钟；monthly_availability 的 value_num 为百分数数值（99.50 表示 99.50%）。",
    ),
    Table(
        "contract_penalty_tier", "合同服务费减免阶梯（版本生效快照）", "按生效版本可用性目标给出的 4 档连续、不重叠区间；[availability_min, availability_max] 的开闭由 lower/upper_inclusive 指明。",
        "一行 = 一个合同版本的一档赔付阶梯", ("id",), True, (
            C("id", "BIGINT", False, "主键", "id"),
            C("contract_no", "VARCHAR(64)", False, "合同号", "dimension"),
            C("version_id", "VARCHAR(64)", False, "版本（快照所属版本）", "id"),
            C("tier_order", "INT", False, "档位顺序 1=达标档 2/3/4=未达标逐级档", "measure"),
            C("availability_min", "DECIMAL(6,2)", False, "可用性区间下界（%），0 表示无最低可用性下限", "measure", unit="%"),
            C("availability_max", "DECIMAL(6,2)", False, "可用性区间上界（%），100 表示无更高上限", "measure", unit="%"),
            C("lower_inclusive", "TINYINT(1)", False, "是否包含下界（1=闭，0=开）", "flag"),
            C("upper_inclusive", "TINYINT(1)", False, "是否包含上界（1=闭，0=开）", "flag"),
            C("reduction_pct", "DECIMAL(5,2)", False, "服务费减免比例（%）", "measure", unit="%"),
            C("note", "VARCHAR(255)", False, "档位说明（原文）", "text"),
            C("range_label", "VARCHAR(64)", False, "原文/规范化区间表达式", "dimension"),
            C("source_page", "INT", False, "阶梯表来源页码", "measure", unit="页"),
            C("source_version_id", "VARCHAR(64)", False, "推导本档边界的可用性目标来源版本", "id"),
        ),
        note="v1 决策：补充协议提高/调整月度可用性目标时，赔付阶梯边界按 目标、目标-0.50、目标-1.00 同式重算（档位比例照主合同表 2）。",
    ),
)

TABLE_BY_NAME = {t.name: t for t in TABLES}
TABLE_NAMES = tuple(t.name for t in TABLES)

# D3：冻结的 Text2SQL 函数白名单（与接口边界文档 §4.1 一致；新增须评审）。
TEXT2SQL_FUNCTIONS = {
    "aggregates": ["COUNT", "SUM", "AVG", "MIN", "MAX"],
    "scalar": ["ROUND", "ABS", "COALESCE", "NULLIF", "DATE", "DATE_FORMAT", "YEAR", "MONTH", "QUARTER", "DAY"],
    "notes": [
        "COUNT(*) 允许；SELECT * / table.* 投影禁止，必须显式列出白名单列。",
        "日期/时间条件用字面量（如 '2026-09-30'），禁止 NOW()/CURRENT_DATE 等非确定函数。",
        "聚合函数仅允许上述 5 类；标量/日期函数仅允许上述 10 个；新增需评审。",
    ],
}

# D3：关系/可用 JOIN 路径。
RELATIONSHIPS = [
    ("enterprise_customer", "id", "sales_order", "enterprise_id", "1:N", "企业的订单"),
    ("enterprise_customer", "id", "service_contract", "enterprise_id", "1:N", "企业的合同"),
    ("enterprise_customer", "id", "service_ticket", "enterprise_id", "1:N", "企业的工单"),
    ("enterprise_customer", "id", "sales_lead", "enterprise_id", "1:N", "企业的线索"),
    ("enterprise_customer", "id", "customer_manager_assignment", "enterprise_id", "1:N", "企业—经理分配（v1 每企业 1 行）"),
    ("enterprise_customer", "id", "user_account", "enterprise_id", "1:N", "企业账号/参照用户"),
    ("enterprise_customer", "id", "contract_document", "enterprise_id", "1:N", "企业的合同文档"),
    ("product_package", "id", "sales_order", "product_id", "1:N", "产品的订单"),
    ("marketing_campaign", "id", "sales_order", "campaign_id", "1:N（可空）", "订单引用的营销活动"),
    ("user_account", "id", "sales_order", "manager_id", "1:N", "订单负责经理"),
    ("user_account", "id", "sales_lead", "manager_id", "1:N", "线索跟进经理"),
    ("user_account", "id", "customer_manager_assignment", "manager_id", "1:N", "经理负责企业"),
    ("user_account", "id", "marketing_campaign", "created_by", "1:N", "活动创建人"),
    ("user_account", "id", "service_ticket", "created_by", "1:N", "工单创建人"),
    ("user_account", "id", "service_ticket", "assignee_id", "1:N（可空）", "工单处理客服"),
    ("sales_order", "id", "service_contract", "order_id", "1:1", "已批准订单唯一合同"),
    ("service_contract", "id", "service_ticket", "contract_id", "1:N（可空）", "工单关联合同"),
    ("service_ticket", "id", "ticket_satisfaction", "ticket_id", "1:0..1", "已关闭工单至多一条评价"),
    ("service_contract", "contract_no", "contract_document", "contract_no", "1:0..1", "有长文文档的合同：24 份"),
    ("service_contract", "contract_no", "contract_version", "contract_no", "1:N", "合同的全部版本（主合同+补充协议）"),
    ("contract_document", "document_id", "contract_version", "document_id", "1:N", "文档的全部版本"),
    ("contract_version", "version_id", "contract_clause", "version_id", "1:N", "版本的条款"),
    ("contract_version", "version_id", "contract_sla_term", "version_id", "1:N", "版本的 SLA 参数生效快照"),
    ("contract_version", "version_id", "contract_penalty_tier", "version_id", "1:N", "版本的赔付阶梯生效快照"),
    ("contract_version", "contract_no", "contract_document", "contract_no", "N:1", "版本所属合同号"),
]

# D3 常见误用 / 口径提醒，写入字典，供 schema linking 的提示词使用。
COMMON_PITFALLS = [
    "agent_metric_daily / agent_runtime_anomaly 不在 sql-query 白名单，指标走既有 /api/v1/queries 接口。",
    "service_contract 与订单是 1:1：只统计已批准订单产生的合同，非批准订单没有合同。",
    "同一合同可能有多个 contract_version（主合同+补充协议）；按 as_of_date 取当前有效版本时用 "
    "effective_from <= 日期 AND effective_to >= 日期，并按 effective_from DESC（同日起按 version DESC）取一条，不能把多版本当多份合同重复相加。",
    "contract_sla_term / contract_penalty_tier 已按 version_id 存每个版本生效日的完整快照；查当前版本参数直接 join version 快照，不要再对多个版本 SUM。",
    "contract_document 只覆盖 24 份主合同；其余 service_contract 只有主数据，没有长文/条款。",
    "sales_order.status 用 PENDING_APPROVAL/APPROVED/REJECTED/CANCELLED；没有 COMPLETED。",
    "活动关联 campaign_id 可空；有活动订单必须同区域且 ordered_at 在 start_at..end_at 内。",
    "工单合同 contract_id / assignee_id 可空；ticket_satisfaction 只覆盖部分 CLOSED 工单（720/936），不要用评价数反推全量工单。",
    "指标时间统一按 dataAsOf=2026-09-30 与业务日期字面量；禁止 NOW()/CURRENT_DATE。",
    "折扣系数 discount_rate：0.90 表示九折；不是减免 90%。",
    "合同可用性 value_num 是百分数数值（99.50 表示 99.50%），不是 0–1 比例；SLA 时限 value_num 统一为分钟。",
    "contract_penalty_tier 边界含闭开标志：lower_inclusive/upper_inclusive=1 闭、0 开；区间连续覆盖 0–100，不重叠。",
]
