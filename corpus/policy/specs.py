"""合成制度文档的确定性规格。

8 个制度域 × 4 个组织单元 × 2 个版本 = 64 份制度文档，约 2,176 个结构化块。
文本全部由本模块按模板和参数生成，不使用任何真实制度原文；不同组织单元归属
不同租户，金融与政务单元为「机密」，用于作用域过滤与版本选择的检索评测。
"""

from __future__ import annotations

from dataclasses import dataclass

from corpus.policy.model import PolicyChapter, PolicyDoc, PolicySection, PolicyTable


@dataclass(frozen=True)
class VersionParams:
    limit: str
    approver: str
    apply_days: int
    deadline_days: int
    retention_days: int
    review_cycle: str
    response_time: str
    recovery_time: str
    temp_auth: str
    privileged_review: str


@dataclass(frozen=True)
class DomainSpec:
    code: str
    name: str
    short: str
    dept: str
    system: str
    action: str
    objects: str
    record: str
    artifact: str
    owner: str
    executor: str
    approver: str
    supervisor: str
    risk_item: str
    domain_rule: str
    v1: VersionParams
    v2: VersionParams


ORGS: tuple[tuple[str, str, str, str], ...] = (
    ("HD", "华东运营中心", "default", "内部"),
    ("HN", "华南运营中心", "tenant-south", "内部"),
    ("JR", "金融事业部", "tenant-finance", "机密"),
    ("ZW", "政务事业部", "tenant-gov", "机密"),
)

VERSIONS: tuple[tuple[str, str, str, str], ...] = (
    ("V1.0", "2025-01-01", "2025-12-31", "v1"),
    ("V2.0", "2026-01-01", "2028-12-31", "v2"),
)

DOMAINS: tuple[DomainSpec, ...] = (
    DomainSpec(
        code="DATA",
        name="数据安全与个人信息保护管理办法",
        short="数据安全",
        dept="数据治理部",
        system="数据中台",
        action="数据导出与共享",
        objects="数据分级清单、脱敏规则、对外导出与共享接口",
        record="数据导出审批单",
        artifact="数据分级清单与脱敏规则",
        owner="数据治理专员",
        executor="数据管理员",
        approver="数据安全官",
        supervisor="信息安全委员会",
        risk_item="数据泄露与违规导出",
        domain_rule=(
            "涉及患者标识或个人信息的数据导出，应先按{artifact}完成脱敏，"
            "并经{approver}复核后方可交付。"
        ),
        v1=VersionParams("5000 条", "数据安全官", 3, 5, 180, "季度", "4 小时", "24 小时", "72 小时", "90 天"),
        v2=VersionParams("2000 条", "信息安全委员会", 5, 3, 365, "月度", "2 小时", "12 小时", "48 小时", "60 天"),
    ),
    DomainSpec(
        code="CHANGE",
        name="生产变更与发布管理办法",
        short="变更发布",
        dept="平台运维部",
        system="核心交易系统",
        action="生产变更",
        objects="变更申请、发布窗口、灰度发布与回滚操作",
        record="生产变更申请单",
        artifact="变更方案与回滚预案",
        owner="变更经理",
        executor="发布负责人",
        approver="变更审批人",
        supervisor="运维总监",
        risk_item="变更失败与业务中断",
        domain_rule=(
            "重大变更必须准备经评审的回滚预案，回滚操作应在{recovery_time}内完成"
            "并验证核心交易链路。"
        ),
        v1=VersionParams("50 万元", "变更审批人", 3, 3, 180, "季度", "15 分钟", "30 分钟", "24 小时", "90 天"),
        v2=VersionParams("20 万元", "运维总监", 5, 5, 365, "月度", "10 分钟", "15 分钟", "12 小时", "60 天"),
    ),
    DomainSpec(
        code="INCIDENT",
        name="故障与应急响应管理办法",
        short="故障应急",
        dept="运维保障部",
        system="监控告警平台",
        action="故障应急处置",
        objects="故障发现、定级、通报、处置与复盘",
        record="故障应急处置记录单",
        artifact="故障分级标准与应急预案",
        owner="事件经理",
        executor="一线值班工程师",
        approver="值班主管",
        supervisor="技术负责人",
        risk_item="故障扩大与恢复超时",
        domain_rule=(
            "P1 级故障须在{response_time}内完成初步通报，恢复后 {deadline_days} "
            "个工作日内提交复盘报告。"
        ),
        v1=VersionParams("2 小时", "值班主管", 2, 5, 365, "季度", "15 分钟", "4 小时", "24 小时", "90 天"),
        v2=VersionParams("1 小时", "技术负责人", 3, 3, 730, "月度", "10 分钟", "2 小时", "12 小时", "60 天"),
    ),
    DomainSpec(
        code="SERVICE",
        name="客户服务与工单管理办法",
        short="客户服务",
        dept="客户成功部",
        system="客服工单系统",
        action="客户工单处理",
        objects="工单受理、分派、升级、回访与投诉处理",
        record="客户工单处理单",
        artifact="工单分级标准与回访记录",
        owner="服务经理",
        executor="一线客服",
        approver="二线支持主管",
        supervisor="客户成功总监",
        risk_item="工单超时与客户投诉升级",
        domain_rule=(
            "超时未响应的工单自动升级至二线支持，投诉类工单应在办结后 48 小时内"
            "完成客户回访。"
        ),
        v1=VersionParams("24 小时", "二线支持主管", 2, 3, 365, "季度", "30 分钟", "24 小时", "48 小时", "90 天"),
        v2=VersionParams("12 小时", "客户成功总监", 3, 2, 730, "月度", "15 分钟", "12 小时", "24 小时", "60 天"),
    ),
    DomainSpec(
        code="BILLING",
        name="计费结算与费用减免管理办法",
        short="计费结算",
        dept="财务结算部",
        system="计费结算系统",
        action="费用减免与结算",
        objects="账单核对、费用减免、发票开具与结算争议",
        record="费用减免申请单",
        artifact="对账单与减免计算依据",
        owner="结算专员",
        executor="商务经理",
        approver="财务复核岗",
        supervisor="财务负责人",
        risk_item="错账、超额减免与结算纠纷",
        domain_rule=(
            "费用减免申请须附对账单和计算依据，减免比例超过审批权限的须报{supervisor}"
            "复核后方可开票。"
        ),
        v1=VersionParams("5 万元", "财务复核岗", 3, 5, 365, "季度", "1 个工作日", "3 个工作日", "24 小时", "90 天"),
        v2=VersionParams("3 万元", "财务负责人", 5, 3, 730, "月度", "4 小时", "2 个工作日", "12 小时", "60 天"),
    ),
    DomainSpec(
        code="METRIC",
        name="指标口径与报表发布管理办法",
        short="指标口径",
        dept="数据平台部",
        system="指标与报表平台",
        action="指标口径变更",
        objects="指标定义、口径评审、报表发布与口径追溯",
        record="指标口径变更申请单",
        artifact="指标字典与口径评审记录",
        owner="指标管理员",
        executor="报表开发工程师",
        approver="口径评审组",
        supervisor="数据平台负责人",
        risk_item="口径不一致与报表数据失真",
        domain_rule=(
            "同名指标口径发生冲突时，以指标字典中最新评审通过的版本为准，"
            "并在报表页脚标注口径版本。"
        ),
        v1=VersionParams("20 个指标", "口径评审组", 3, 5, 730, "季度", "2 个工作日", "5 个工作日", "24 小时", "90 天"),
        v2=VersionParams("10 个指标", "数据平台负责人", 5, 3, 1095, "月度", "1 个工作日", "3 个工作日", "12 小时", "60 天"),
    ),
    DomainSpec(
        code="ACCESS",
        name="账号权限与最小授权管理办法",
        short="账号权限",
        dept="信息安全部",
        system="统一身份认证平台",
        action="账号权限授予",
        objects="账号开通、权限申请、特权账号与离岗回收",
        record="账号权限申请单",
        artifact="权限矩阵与账号台账",
        owner="账号管理员",
        executor="系统管理员",
        approver="直属主管",
        supervisor="信息安全官",
        risk_item="越权访问与账号滥用",
        domain_rule=(
            "员工离岗或转岗后，账号管理员应在 1 个工作日内完成权限回收；"
            "特权账号须每{privileged_review}复核一次。"
        ),
        v1=VersionParams("3 个系统", "直属主管", 1, 2, 365, "季度", "2 小时", "4 小时", "24 小时", "90 天"),
        v2=VersionParams("1 个系统", "信息安全官", 2, 1, 730, "月度", "1 小时", "2 小时", "12 小时", "60 天"),
    ),
    DomainSpec(
        code="VENDOR",
        name="供应商与外包服务管理办法",
        short="供应商外包",
        dept="采购管理部",
        system="供应商协同平台",
        action="供应商准入与外包管理",
        objects="供应商准入、外包人员入场、年度评价与退出交接",
        record="供应商准入评估表",
        artifact="准入评估材料与保密协议",
        owner="供应商经理",
        executor="外包接口人",
        approver="采购评审组",
        supervisor="采购负责人",
        risk_item="外包泄密与服务中断",
        domain_rule=(
            "外包人员入场前须签署保密协议并通过安全评估，供应商退出时须完成"
            "数据交接与介质销毁确认。"
        ),
        v1=VersionParams("100 万元", "采购评审组", 5, 10, 730, "年度", "2 个工作日", "5 个工作日", "48 小时", "90 天"),
        v2=VersionParams("50 万元", "采购负责人", 7, 15, 1095, "半年", "1 个工作日", "3 个工作日", "24 小时", "60 天"),
    ),
)


def _slots(domain: DomainSpec, org_name: str, params: VersionParams) -> dict[str, object]:
    return {
        "code": domain.code,
        "name": domain.name,
        "short": domain.short,
        "dept": domain.dept,
        "org": org_name,
        "system": domain.system,
        "action": domain.action,
        "objects": domain.objects,
        "record": domain.record,
        "artifact": domain.artifact,
        "owner": domain.owner,
        "executor": domain.executor,
        "approver": params.approver,
        "supervisor": domain.supervisor,
        "risk_item": domain.risk_item,
        "limit": params.limit,
        "apply_days": params.apply_days,
        "deadline_days": params.deadline_days,
        "retention_days": params.retention_days,
        "review_cycle": params.review_cycle,
        "response_time": params.response_time,
        "recovery_time": params.recovery_time,
        "temp_auth": params.temp_auth,
        "privileged_review": params.privileged_review,
    }


def _chapters(domain: DomainSpec, org_name: str, params: VersionParams, version: str,
              effective_from: str) -> tuple[PolicyChapter, ...]:
    domain_rule = domain.domain_rule.format(**_slots(domain, org_name, params))
    table1 = PolicyTable(
        caption=f"表 1 {domain.short}审批权限表",
        header=("事项", "阈值", "审批人", "办理时限"),
        rows=(
            (f"{domain.action}（常规）", f"不超过 {params.limit}", params.approver, f"{params.apply_days} 个工作日"),
            (f"{domain.action}（超阈值）", f"超过 {params.limit}", domain.supervisor, f"{params.apply_days + 2} 个工作日"),
            ("紧急例外", "经值班主管确认", domain.owner, "1 个工作日内补报"),
        ),
    )
    table2 = PolicyTable(
        caption=f"表 2 {domain.short}时限与考核标准表",
        header=("等级", "响应时限", "办结时限", "违规扣分"),
        rows=(
            ("一级", params.response_time, f"{params.deadline_days} 个工作日", "5 分"),
            ("二级", params.response_time, f"{params.deadline_days + 1} 个工作日", "3 分"),
            ("三级", "下一个工作日", f"{params.deadline_days + 2} 个工作日", "1 分"),
        ),
    )

    s = _slots(domain, org_name, params)
    sections = [
        (
            1, "总则",
            [
                ("1.1", "目的与依据",
                 f"为规范{org_name}{s['action']}活动，防范{s['risk_item']}风险，依据国家有关法律法规和公司《{s['name']}》总体要求，结合{s['system']}运行实际，制定本办法。"),
                ("1.2", "适用范围",
                 f"本办法适用于{org_name}范围内依托{s['system']}开展的{s['objects']}及相关{s['action']}活动；涉及跨部门协同的，按本办法确定的职责分工执行。"),
                ("1.3", "术语定义",
                 f"本办法所称{s['artifact']}，是指围绕{s['objects']}形成的{s['record']}、台账与电子记录；所称{s['action']}，包括申请、审批、执行、变更、复核与归档全流程。"),
                ("1.4", "管理原则",
                 f"{s['action']}遵循分级授权、最小必要、全程留痕、谁主办谁负责的原则；{s['owner']}对制度执行负归口管理责任，{s['executor']}对操作合规性负直接责任。"),
            ],
            None,
        ),
        (
            2, "职责分工",
            [
                ("2.1", "归口部门职责",
                 f"{s['dept']}是{org_name}{s['action']}的归口管理部门，负责制定和完善{s['artifact']}，组织年度检查，并对{s['record']}的完整性进行抽查。"),
                ("2.2", "业务部门职责",
                 f"业务部门负责提出{s['action']}需求，如实填报{s['record']}，配合{s['owner']}完成风险评估；未经审批不得擅自变更{s['objects']}。"),
                ("2.3", "审批人职责",
                 f"{s['approver']}负责在授权范围内审批{s['action']}事项，重点核查申请理由、影响范围和{s['artifact']}是否符合要求，并签署明确意见。"),
                ("2.4", "监督部门职责",
                 f"{s['supervisor']}负责对{s['action']}全过程开展监督检查，受理违规线索，督促责任部门在 {s['deadline_days']} 个工作日内完成整改并反馈。"),
            ],
            None,
        ),
        (
            3, f"{domain.short}分类分级",
            [
                ("3.1", "分类标准",
                 f"{org_name}按照{s['objects']}的业务属性、影响范围和系统归属进行分类，形成{domain.short}分类目录，并明确每一类事项的责任部门与对接人。"),
                ("3.2", "分级标准",
                 f"根据{s['risk_item']}影响程度，{s['action']}事项分为一般、重要、重大三级；重大事项须由{s['approver']}审批并报{s['supervisor']}备案，具体权限见表 1。"),
                ("3.3", "目录与清单维护",
                 f"{s['owner']}负责维护{s['artifact']}和分级清单，每{s['review_cycle']}复核一次；{s['system']}中的配置项与清单不一致时，以最新发布的清单为准。"),
                ("3.4", "标识与归档",
                 f"完成{s['action']}后，责任部门应在{s['record']}中标注事项级别、关联系统与有效期，并按电子档案要求归入{s['system']}档案库，确保可追溯。"),
            ],
            None,
        ),
        (
            4, "计划与审批",
            [
                ("4.1", "年度计划",
                 f"{s['owner']}应于每年 12 月 15 日前汇总下一年度{s['action']}计划，报{s['dept']}审核；未纳入计划的事项原则上不得实施，确需调整的按变更流程办理。"),
                ("4.2", "申请材料",
                 f"申请{s['action']}应提交{s['record']}，并附{s['artifact']}、影响范围说明和回退或处置预案；材料不完整的，{s['owner']}应在 {s['deadline_days']} 个工作日内一次性告知补正。"),
                ("4.3", "审批流程",
                 f"{s['action']}申请实行分级审批：一般事项由{s['approver']}审批，重要及以上事项经{s['owner']}复核后报{s['supervisor']}审批；审批流转时限见表 1。"),
                ("4.4", "紧急审批",
                 f"发生紧急情况需立即{s['action']}的，可先经值班主管口头同意后实施，并在 {s['apply_days']} 个工作日内补交{s['record']}；逾期未补办的按违规处理。"),
            ],
            table1,
        ),
        (
            5, "执行与操作",
            [
                ("5.1", "关键阈值",
                 f"常规{s['action']}单次阈值不超过 {s['limit']}，由{s['approver']}审批；超过阈值的，须由{s['supervisor']}审批并报{s['dept']}备案。{s['record']}应载明申请部门、经办人、复核人和预计完成时间。{version} 版本自 {effective_from} 起执行上述阈值与审批权限。"),
                ("5.2", "双人复核",
                 f"{s['action']}的关键步骤实行双人复核，由{s['executor']}操作、另一名授权人员核对，复核记录随{s['record']}一并归档；{domain_rule}"),
                ("5.3", "时限要求",
                 f"一般{s['action']}事项应在 {s['apply_days']} 个工作日内办结；{s['system']}发生异常时，{s['executor']}应在 {s['response_time']} 内响应，并在 {s['recovery_time']} 内恢复或切换。"),
                ("5.4", "记录留存",
                 f"{s['record']}、审批意见与操作日志应至少留存 {s['retention_days']} 个自然日；到期销毁须经{s['owner']}审批并留存销毁清单。"),
            ],
            None,
        ),
        (
            6, "监控与报告",
            [
                ("6.1", "指标监控",
                 f"{s['owner']}依托{s['system']}对{s['action']}的数量、超时率、异常率等指标开展日常监控，设置预警阈值并明确处置责任人。"),
                ("6.2", "定期报告",
                 f"{s['dept']}每{s['review_cycle']}汇总形成{domain.short}运行报告，内容包括{s['action']}办理情况、超期事项、整改完成率和表 2 考核结果。"),
                ("6.3", "异常上报",
                 f"发现{s['risk_item']}异常或违规{s['action']}线索的，发现人应在 {s['response_time']} 内报告{s['owner']}，重大异常同步报{s['supervisor']}并启动应急处置。"),
                ("6.4", "质量检查",
                 f"{s['owner']}每{s['review_cycle']}组织一次{s['artifact']}质量抽查，抽查比例不低于 10%；发现问题应形成整改清单并跟踪闭环。"),
            ],
            None,
        ),
        (
            7, "例外与应急",
            [
                ("7.1", "例外情形",
                 f"因业务连续性、监管要求或不可抗力确需突破本办法{s['action']}常规要求的，可申请例外处理，但不得降低{s['risk_item']}的底线控制要求。"),
                ("7.2", "临时授权",
                 f"临时授权有效期最长不超过 {s['temp_auth']}，由{s['approver']}审批并明确范围；到期自动失效，确需延期的重新履行审批手续。"
                 f"本条仅适用于{s['short']}领域的{s['action']}紧急事项。"),
                ("7.3", "应急处置",
                 f"发生{s['risk_item']}事件时，{s['executor']}应立即采取隔离、止损和备份恢复措施，{s['owner']}负责统一指挥，并在 {s['recovery_time']} 内完成初步处置。"),
                ("7.4", "事后补报",
                 f"应急处置结束后 {s['deadline_days']} 个工作日内，责任部门应提交事件报告和{s['record']}补报材料，说明原因、影响及改进措施。"),
            ],
            None,
        ),
        (
            8, "监督考核与附则",
            [
                ("8.1", "监督检查",
                 f"{s['supervisor']}每{s['review_cycle']}对{org_name}{s['action']}开展一次专项检查，重点核查{s['record']}完整性、审批合规性和{s['artifact']}执行情况。"),
                ("8.2", "违规处理",
                 f"对未按本办法履行审批或擅自{s['action']}的，视情节给予通报批评、扣减绩效或暂停权限处理；造成损失的依法依规追究责任。"),
                ("8.3", "考核评价",
                 f"{s['action']}合规情况纳入部门月度考核，考核标准见表 2；连续两次考核不合格的，由{s['supervisor']}约谈责任部门负责人。"),
                ("8.4", "解释与生效",
                 f"本办法由{s['dept']}负责解释，自 {effective_from} 起施行；原有关{s['action']}规定与本办法不一致的，以本办法为准。"),
            ],
            table2,
        ),
    ]
    chapters: list[PolicyChapter] = []
    for no, title, items, table in sections:
        policy_sections: list[PolicySection] = []
        for section_no, section_title, text in items:
            attached = table if (table is not None and section_no == ("4.3" if table.caption.startswith("表 1") else "8.3")) else None
            policy_sections.append(
                PolicySection(no=section_no, title=section_title, paragraphs=(text,), table=attached)
            )
        chapters.append(PolicyChapter(no=no, title=title, sections=tuple(policy_sections)))
    return tuple(chapters)


def build_policy_docs() -> tuple[PolicyDoc, ...]:
    """确定性返回全部 64 份制度文档（按 领域 → 组织 → 版本 排序）。"""
    docs: list[PolicyDoc] = []
    for domain in DOMAINS:
        for org_code, org_name, tenant, confidentiality in ORGS:
            policy_id = f"POL-{domain.code}-{org_code}"
            policy_no = f"ZD-{domain.code}-{org_code}"
            title = f"《{org_name}{domain.name}》"
            for version, effective_from, effective_to, attr in VERSIONS:
                params = domain.v1 if attr == "v1" else domain.v2
                docs.append(
                    PolicyDoc(
                        policy_id=policy_id,
                        policy_no=policy_no,
                        title=title,
                        version=version,
                        effective_from=effective_from,
                        effective_to=effective_to,
                        tenant=tenant,
                        confidentiality=confidentiality,
                        org_code=org_code,
                        org_name=org_name,
                        dept=domain.dept,
                        chapters=_chapters(domain, org_name, params, version, effective_from),
                    )
                )
    return tuple(docs)
