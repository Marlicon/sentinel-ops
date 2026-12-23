"""异构合同语料：编号体系、附件、内嵌表格、无编号段落与扫描件。

`specs.py` 里的 23 份合同是同一套模板生成的，解析器在那上面拿到满分说明不了
真实业务——真实合同的编号体系、表头写法、附件结构各不相同，还有扫描件。
这里补 4 份**故意长得不一样**的合同，让解析器的异构能力有可回归的样本：

- ``HX-00001``（PDF，主合同）：中文编号 ``一、`` + ``（一）``/``1、``/``2.`` 混用，
  条款内嵌无标题表格，附件带 ``附表``，外加一段无条款号的免责段落。
- ``HX-00002``（DOCX，补充协议）：``第一条`` + ``1.1`` 十进制与 ``（一）`` 混用，
  并故意放一条条号与所在容器对不上的 ``3.1``（真实合同里常见的历史编号残留）。
- ``HX-00003``（PDF，主合同）：``第X章`` + ``1、``，表格标题写成 ``附表 1：``。
- ``HX-00004``（PDF，扫描件）：只有图形没有文本层，解析必须显式拒答。

这些文档只用于解析与人工校正能力的回归，**不进检索评测集**：
合同号以 ``HX-`` 开头，与 `data/snapshot.db` 的工单/SLA 快照无对应关系，
混进检索评测只会制造无法解释的噪声。
"""

from __future__ import annotations

from dataclasses import dataclass

from corpus.contracts.model import DocType, FileFormat

B_PARTY = "启元数字服务有限公司"


@dataclass(frozen=True)
class VLine:
    """一条正文行。``expect_clause`` 是解析器应当给出的条款号。"""

    text: str
    expect_clause: str
    source: str  # explicit | paren | arabic | decimal_mismatch | implicit
    raw_label: str = ""

    @property
    def body(self) -> str:
        """条款正文（不含编号标签）：解析器应当还原出的文本。"""
        if self.raw_label and self.text.startswith(self.raw_label):
            return self.text[len(self.raw_label) :].strip()
        return self.text


@dataclass(frozen=True)
class VTable:
    """表格。``after_clause`` 指明它跟在哪个条款后面；``caption`` 为空表示内嵌无标题表格。"""

    key: str
    after_clause: str
    rows: tuple[tuple[str, ...], ...]
    caption: str = ""


@dataclass(frozen=True)
class VSection:
    """一个容器：章 / 条 / 中文编号节 / 附件。"""

    heading: str
    no: int
    title: str
    kind: str  # article | chapter | section | attachment
    lines: tuple[VLine, ...]
    tables: tuple[VTable, ...] = ()
    page_break_before: bool = False


@dataclass(frozen=True)
class VariantDoc:
    contract_no: str
    version: str
    doc_type: DocType
    file_format: FileFormat
    effective_from: str
    effective_to: str
    customer_id: int
    customer_name: str
    confidentiality: str
    numbering: str
    sections: tuple[VSection, ...]
    scanned: bool = False

    @property
    def title(self) -> str:
        return "服务合同" if self.doc_type == "MAIN" else "服务合同补充协议"

    @property
    def doc_type_label(self) -> str:
        return "主合同" if self.doc_type == "MAIN" else "补充协议"

    @property
    def file_name(self) -> str:
        kind = "main" if self.doc_type == "MAIN" else "supplement"
        suffix = "scan" if self.scanned else kind
        return f"{self.contract_no}_{self.version}_{suffix}.{self.file_format}"

    @property
    def all_lines(self) -> tuple[VLine, ...]:
        return tuple(line for section in self.sections for line in section.lines)

    @property
    def all_tables(self) -> tuple[VTable, ...]:
        return tuple(table for section in self.sections for table in section.tables)


_HX1 = VariantDoc(
    contract_no="HX-00001",
    version="V1.0",
    doc_type="MAIN",
    file_format="pdf",
    effective_from="2026-03-01",
    effective_to="2027-02-28",
    customer_id=9001,
    customer_name="星海能源科技有限公司",
    confidentiality="内部",
    numbering="mixed",
    sections=(
        VSection(
            heading="一、服务范围与交付",
            no=1,
            title="服务范围与交付",
            kind="section",
            lines=(
                VLine(
                    "（一）乙方应向甲方提供运营平台订阅、实施交付与日常运维支持服务，具体服务清单以本合同附件一为准。",
                    "1.1",
                    "paren",
                    "（一）",
                ),
                VLine(
                    "（二）未经甲方书面同意，乙方不得将本合同项下的任何服务分包给第三方，也不得以任何形式转包。",
                    "1.2",
                    "paren",
                    "（二）",
                ),
            ),
            tables=(
                VTable(
                    key="hx1-delivery",
                    after_clause="1.2",
                    rows=(
                        ("服务项", "交付周期", "验收标准"),
                        ("平台订阅", "T+5 工作日", "甲方签署验收单"),
                        ("实施交付", "T+30 自然日", "提交上线报告"),
                    ),
                ),
            ),
        ),
        VSection(
            heading="二、服务级别与赔付",
            no=2,
            title="服务级别与赔付",
            kind="section",
            lines=(
                VLine(
                    "1、乙方应保证月度可用性不低于 99.90%，统计周期为自然月，可用性口径以附件一为准。",
                    "2.1",
                    "arabic",
                    "1、",
                ),
                VLine(
                    "2. 月度可用性低于目标值时，乙方应按照下列档位向甲方支付服务费减免，减免金额在次月账单中抵扣。",
                    "2.2",
                    "arabic",
                    "2.",
                ),
                VLine(
                    "免责条款：因甲方自身系统故障、计划内停机窗口或不可抗力导致的不可用时长，不计入统计周期。",
                    "2.3",
                    "implicit",
                    "",
                ),
            ),
            tables=(
                VTable(
                    key="hx1-penalty",
                    after_clause="2.2",
                    caption="表 1 赔付档位",
                    rows=(
                        ("档位", "赔付比例"),
                        ("99.50%≤A<99.90%", "10%"),
                        ("A<99.50%", "20%"),
                    ),
                ),
            ),
        ),
        VSection(
            heading="附件一　服务清单",
            no=3,
            title="服务清单",
            kind="attachment",
            lines=(
                VLine(
                    "（一）平台订阅服务包含 200 个并发席位与 7×24 小时在线支持，席位数量变更需提前 5 个工作日书面申请。",
                    "3.1",
                    "paren",
                    "（一）",
                ),
            ),
            tables=(
                VTable(
                    key="hx1-attachment",
                    after_clause="3.1",
                    caption="附表 1：服务清单明细",
                    rows=(
                        ("服务项", "数量", "单价"),
                        ("平台订阅", "200 席位", "1800 元/席位/年"),
                    ),
                ),
            ),
        ),
    ),
)

_HX2 = VariantDoc(
    contract_no="HX-00002",
    version="V1.0",
    doc_type="SUPPLEMENT",
    file_format="docx",
    effective_from="2026-06-01",
    effective_to="2027-02-28",
    customer_id=9001,
    customer_name="星海能源科技有限公司",
    confidentiality="内部",
    numbering="mixed",
    sections=(
        VSection(
            heading="第一条　修订范围",
            no=1,
            title="修订范围",
            kind="article",
            lines=(
                VLine(
                    "1.1　本补充协议对主合同 HX-00001 的服务级别与赔付条款作出修订，修订内容以本协议为准。",
                    "1.1",
                    "explicit",
                    "1.1",
                ),
                VLine(
                    "（一）除本补充协议明确修订的内容外，主合同其他条款继续有效，双方权利义务保持不变。",
                    "1.2",
                    "paren",
                    "（一）",
                ),
            ),
        ),
        VSection(
            heading="二、赔付比例调整",
            no=2,
            title="赔付比例调整",
            kind="section",
            lines=(
                VLine(
                    "2.1　自 2026 年 6 月 1 日起，主合同第二条约定的赔付比例按照下表执行。",
                    "2.1",
                    "explicit",
                    "2.1",
                ),
                VLine(
                    "3.1　年度累计减免上限由主合同约定的 30% 调整为 40%，单次事故减免上限保持不变。",
                    "2.2",
                    "decimal_mismatch",
                    "3.1",
                ),
            ),
            tables=(
                VTable(
                    key="hx2-penalty",
                    after_clause="2.2",
                    caption="表 1 修订后赔付档位",
                    rows=(
                        ("档位", "赔付比例"),
                        ("99.50%≤A<99.90%", "15%"),
                        ("A<99.50%", "30%"),
                    ),
                ),
            ),
        ),
        VSection(
            heading="附件二　修订对照表",
            no=3,
            title="修订对照表",
            kind="attachment",
            lines=(
                VLine(
                    "（一）本附件列明本次修订涉及的条款对照关系，供双方核对并作为结算依据。",
                    "3.1",
                    "paren",
                    "（一）",
                ),
            ),
        ),
    ),
)

_HX3 = VariantDoc(
    contract_no="HX-00003",
    version="V1.0",
    doc_type="MAIN",
    file_format="pdf",
    effective_from="2026-04-01",
    effective_to="2027-03-31",
    customer_id=9002,
    customer_name="远岸物流集团股份有限公司",
    confidentiality="机密",
    numbering="mixed",
    sections=(
        VSection(
            heading="第一章　总则",
            no=1,
            title="总则",
            kind="chapter",
            lines=(
                VLine(
                    "1、乙方应按照本合同约定向甲方提供数据平台运维服务，并保证服务连续性与数据完整性。",
                    "1.1",
                    "arabic",
                    "1、",
                ),
                VLine(
                    "2、双方应各自指定项目联系人，联系人变更后应在 3 个工作日内书面通知对方。",
                    "1.2",
                    "arabic",
                    "2、",
                ),
            ),
        ),
        VSection(
            heading="第二章　服务级别",
            no=2,
            title="服务级别",
            kind="chapter",
            lines=(
                VLine(
                    "1、乙方承诺月度可用性不低于 99.95%，统计口径以自然月为准，统计周期总分钟数按自然月实际分钟数计算。",
                    "2.1",
                    "arabic",
                    "1、",
                ),
            ),
            tables=(
                VTable(
                    key="hx3-sla",
                    after_clause="2.1",
                    caption="附表 1：服务级别指标",
                    rows=(
                        ("指标", "目标", "周期"),
                        ("月度可用性", "99.95%", "自然月"),
                    ),
                ),
            ),
        ),
        VSection(
            heading="附件一　指标定义",
            no=3,
            title="指标定义",
            kind="attachment",
            lines=(
                VLine(
                    "（一）月度可用性指统计周期内服务可用分钟数占统计周期总分钟数的比例。",
                    "3.1",
                    "paren",
                    "（一）",
                ),
            ),
        ),
    ),
)

_HX4 = VariantDoc(
    contract_no="HX-00004",
    version="V1.0",
    doc_type="MAIN",
    file_format="pdf",
    effective_from="2026-05-01",
    effective_to="2027-04-30",
    customer_id=9003,
    customer_name="旧档扫描件示例客户",
    confidentiality="内部",
    numbering="none",
    scanned=True,
    sections=(),
)

VARIANTS: tuple[VariantDoc, ...] = (_HX1, _HX2, _HX3, _HX4)

# 异构合同全部出金标：它们的存在意义就是被解析器回归
VARIANT_GOLD_SELECTION: tuple[tuple[str, str], ...] = tuple(
    (doc.contract_no, doc.version) for doc in VARIANTS
)


def build_variants() -> tuple[VariantDoc, ...]:
    return VARIANTS
