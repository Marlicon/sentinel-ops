"""生成 R4 的 3 份自撰结构样本（DOCX，确定性可复现；无真实客户信息）。

覆盖：多级标题（章 + 条款/附件）、不同编号体系（十进制、条内「1、」、
节内「（一）」、附件「1.」）、附件、跨页续表（表题与表体分页、第二页续表）。
这些样本不进入 136 条金标集；由 eval/real_doc_smoke.py 单独报告。

运行：python corpus/real_samples/build_real_samples.py
"""

from __future__ import annotations

from pathlib import Path

from docx import Document

OUT = Path(__file__).resolve().parent


def _base_document() -> Document:
    doc = Document()
    style = doc.styles["Normal"]
    style.font.name = "Calibri"
    return doc


def _add(doc: Document, text: str, style: str | None = None) -> None:
    if style:
        doc.add_paragraph(text, style=style)
    else:
        doc.add_paragraph(text)


def _table(doc: Document, rows: list[list[str]]) -> None:
    table = doc.add_table(rows=len(rows), cols=len(rows[0]))
    table.style = "Table Grid"
    for row_index, row in enumerate(rows):
        for col_index, value in enumerate(row):
            table.cell(row_index, col_index).text = value


def _meta(doc: Document, **values: str) -> None:
    for key, value in values.items():
        _add(doc, f"{key}：{value}")


def build_multilevel(path: Path) -> None:
    doc = _base_document()
    _meta(
        doc,
        **{
            "合同编号": "RS-21001", "版本号": "V1.0", "文档类型": "主合同",
            "甲方": "星海物流有限公司", "乙方": "云桥数智服务有限公司",
            "生效日期": "2026-01-01", "终止日期": "2026-12-31", "密级": "内部",
        },
    )
    _add(doc, "星海物流仓储调度平台运维服务合同", "Title")

    _add(doc, "第一章 总则", "Heading 1")
    _add(doc, "1.1 本合同由甲方星海物流有限公司与乙方云桥数智服务有限公司签订，用于约定仓储调度平台的订阅、实施与运维支持服务。")
    _add(doc, "1.2 服务期限自 2026-01-01 起至 2026-12-31 止；期满前 30 个自然日任一方未书面提出异议的，按年度自动续约。")
    _add(doc, "1.3 工作日指法定工作日；自然日指日历日。除特别说明外，本合同期限以自然日计算。")

    _add(doc, "第二章 服务范围与级别", "Heading 1")
    _add(doc, "2.1 乙方提供仓储调度平台的部署、监控、故障修复与版本升级服务，服务范围以附件一的交付清单为准。")
    _add(doc, "2.2 乙方应在每月第 5 个工作日前提交月度服务报告。")
    _add(doc, "2.3 甲方对月度服务报告有异议的，应在收到后 5 个工作日内书面提出，乙方应在 3 个工作日内复核并书面答复。")
    _add(doc, "2.4 计划内维护应提前 2 个工作日书面通知甲方，单次不超过 4 小时，每月累计不超过 8 小时。")

    _add(doc, "第三章 费用与赔付", "Heading 1")
    _add(doc, "3.1 合同含税总价为人民币 386,000 元，按季度支付。甲方逾期付款超过 30 个自然日的，乙方可书面通知暂停服务。")
    _add(doc, "3.2 月度可用性未达到 99.90% 的，按表 A 的阶梯减免当月服务费；减免金额 = 当月服务费 × 对应减免比例。")
    _add(doc, "3.3 因乙方原因导致延迟交付超过 10 个工作日的，每延迟一日按未交付部分服务费的万分之五支付违约金，累计不超过该部分服务费的 10%。")
    _add(doc, "3.4 发生数据泄露事件时，乙方应在 4 小时内通知甲方，并在 2 个工作日内提交事件报告。")

    _add(doc, "附件一 交付清单与服务级别", "Heading 2")
    _add(doc, "（一）交付物包括调度看板、异常告警、报表中心与接口适配四项，验收以附件一的交付清单为准。")
    _add(doc, "（二）核心服务可用性目标为 99.90%，P1 级故障响应时限为 10 分钟、恢复时限为 1 小时。")
    _add(doc, "（三）乙方应在服务期内每季度至少组织一次应急处置演练，并保存演练记录。")

    _add(doc, "表 A 服务级别与响应时限")
    doc.add_page_break()
    _table(doc, [
        ["服务等级", "恢复时间目标 RTO", "恢复点目标 RPO", "演练频次"],
        ["核心服务", "1 小时", "5 分钟", "每季度一次"],
        ["重要服务", "4 小时", "30 分钟", "每半年一次"],
        ["一般服务", "24 小时", "4 小时", "每年一次"],
    ])
    _add(doc, "表 A 服务级别与响应时限（续）")
    doc.add_page_break()
    _table(doc, [
        ["响应等级", "首次响应时限", "进展通报频率", "升级对象"],
        ["P1 级", "10 分钟", "每 30 分钟", "乙方服务总监"],
        ["P2 级", "30 分钟", "每 2 小时", "值班经理"],
        ["P3 级", "4 小时", "每工作日一次", "平台主管"],
    ])
    doc.save(path)


def build_article_numbering(path: Path) -> None:
    doc = _base_document()
    _meta(
        doc,
        **{
            "合同编号": "RS-21002", "版本号": "V2.0", "文档类型": "主合同",
            "甲方": "北辰医疗科技有限公司", "乙方": "云桥数智服务有限公司",
            "生效日期": "2026-03-01", "终止日期": "2027-02-28", "密级": "内部",
        },
    )
    _add(doc, "北辰医疗数据平台运维服务合同", "Title")

    _add(doc, "第一条 定义", "Heading 1")
    _add(doc, "1、服务级别：指本条后附服务时限表所列的响应与恢复目标。")
    _add(doc, "2、服务费：指甲方按季度向乙方支付的服务费用。")

    _add(doc, "第二条 服务要求", "Heading 1")
    _add(doc, "1、乙方提供医疗数据脱敏导出、设备巡检与质量指标分析服务。")
    _add(doc, "2、乙方应在收到甲方故障工单后 15 分钟内响应，并在 4 小时内恢复核心功能。")
    _add(doc, "3、涉及患者标识的数据导出须经甲方数据安全负责人书面批准。")

    _add(doc, "第三条 费用与结算", "Heading 1")
    _add(doc, "1、合同含税总价为人民币 512,000 元，甲方应在每个季度首月 10 日前支付当季费用。")
    _add(doc, "2、逾期付款超过 15 个自然日的，乙方有权暂停服务。")
    _add(doc, "3、因乙方原因迟延交付超过 7 个工作日的，每日按未交付部分服务费的万分之三支付违约金，累计不超过 8%。")

    _add(doc, "第四条 审计与留痕", "Heading 1")
    _add(doc, "1、乙方应保存操作日志不少于 36 个月，并配合甲方每季度开展一次审计。")
    _add(doc, "2、发生数据安全事件时，乙方应在 1 小时内通知甲方，并在 3 个工作日内提交事件报告。")

    _add(doc, "附表 1 服务时限与赔付标准")
    doc.add_page_break()
    _table(doc, [
        ["指标项", "目标值", "统计周期", "说明"],
        ["月度可用性", "99.95%", "自然月", "按监控平台统计"],
        ["P1 响应时限", "10 分钟", "单次事件", "自工单受理起算"],
        ["P1 恢复时限", "1 小时", "单次事件", "自工单受理起算"],
        ["违约金累计上限", "8%", "单个违约事件", "按未交付部分服务费计算"],
    ])
    _add(doc, "附表 1 服务时限与赔付标准（续）")
    doc.add_page_break()
    _table(doc, [
        ["减免档位", "适用月度可用性", "减免比例"],
        ["一档", "99.90% 至 99.95%（不含）", "2%"],
        ["二档", "99.50% 至 99.90%（不含）", "5%"],
        ["三档", "低于 99.50%", "10%"],
    ])

    _add(doc, "附件二 数据保护与交接", "Heading 2")
    _add(doc, "（一）乙方仅可在甲方书面授权范围内处理患者标识数据。")
    _add(doc, "（二）合同终止后 30 个自然日内，乙方应按要求返还数据并出具删除确认。")
    _add(doc, "（三）乙方不得将甲方数据用于科研、模型训练或其他目的。")
    doc.save(path)


def build_section_numbering(path: Path) -> None:
    doc = _base_document()
    _meta(
        doc,
        **{
            "合同编号": "RS-21003", "版本号": "V1.0", "文档类型": "主合同",
            "甲方": "青禾教育服务有限公司", "乙方": "云桥数智服务有限公司",
            "生效日期": "2026-04-01", "终止日期": "2027-03-31", "密级": "内部",
        },
    )
    _add(doc, "青禾教育学习平台运维服务合同", "Title")

    _add(doc, "一、总则", "Heading 1")
    _add(doc, "（一）为规范学习平台运维服务，明确双方权利义务，订立本合同。")
    _add(doc, "（二）本合同未尽事宜，双方另行签署书面补充协议。")

    _add(doc, "二、职责与授权", "Heading 1")
    _add(doc, "（一）乙方指定服务经理一名，负责故障升级与月度汇报。")
    _add(doc, "（二）临时授权最长有效期不超过 8 小时，须经甲方安全负责人书面批准。")
    _add(doc, "（三）甲方授权乙方在非生产环境使用脱敏后的学习行为数据开展测试。")

    _add(doc, "三、数据留存与退出", "Heading 1")
    _add(doc, "（一）操作日志、审批记录和备份文件的保存期限不少于 24 个月。")
    _add(doc, "（二）合同终止后 45 个自然日内，乙方应完成数据归还、删除确认与文档交接。")
    _add(doc, "（三）乙方及其外包人员离场前应交回门禁卡、账号权限与加密介质。")

    _add(doc, "表 1 授权矩阵")
    doc.add_page_break()
    _table(doc, [
        ["事项类型", "审批人", "办理时限", "是否需要书面审批"],
        ["常规运维操作", "甲方平台主管", "3 个工作日", "否"],
        ["生产变更", "甲方业务负责人与安全负责人", "5 个工作日", "是"],
        ["紧急授权", "甲方安全负责人", "即时生效，2 个工作日内补批", "是"],
    ])

    _add(doc, "四、考核与例外", "Heading 1")
    _add(doc, "（一）乙方每月提交服务报告，甲方在 7 个工作日内确认或提出异议。")
    _add(doc, "（二）发生 P1 级故障时，乙方应在 15 分钟内响应并在 2 小时内恢复。")
    _add(doc, "（三）因不可抗力不能履行合同的，受影响方应在 3 个工作日内书面通知对方。")

    _add(doc, "附件 1：数据留档清单", "Heading 2")
    _add(doc, "1. 用户访问日志：保存不少于 24 个月，并记录查询账号与时间。")
    _add(doc, "2. 数据导出审批记录：保存不少于 3 年，包含申请人与审批意见。")
    _add(doc, "3. 备份介质交接记录：每次交接均应由双方经办人签字确认。")
    doc.save(path)


def main() -> int:
    outputs = {
        OUT / "RS-21001_V1.0_multilevel.docx": build_multilevel,
        OUT / "RS-21002_V2.0_article_numbering.docx": build_article_numbering,
        OUT / "RS-21003_V1.0_section_numbering.docx": build_section_numbering,
    }
    for path, builder in outputs.items():
        builder(path)
        print(path.name, path.stat().st_size)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
