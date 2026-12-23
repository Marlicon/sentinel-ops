"""赔付计算的字段映射配置（纯 Python 常量，无第三方依赖）。

为什么是配置而不是正则硬编码
----------------------------
旧实现把赔付计算绑死在合成语料的模板上：表 caption 必须以「表 1」/「表 2」开头、
上限条款号必须恰好是 ``6.2``、区间只认 ``A≥N%`` / ``N%≤A<N%`` / ``A<N%`` 三种写法。
真实合同的编号体系、表头措辞、区间写法各不相同，任何一处不同就让计算器整体失效，
而且失效方式是「静默返回 0 命中」，排查时看不出是哪一句正则没匹配上。

把「哪个角色、从哪一列、按什么关键词取哪个字段」显式写成配置后：

- 识别依据从「编号/序号」变成「表头与内容的语义词」，换编号体系不需要改代码；
- 遇到没覆盖的写法，只需要往下面的词表里加词，不用改解析逻辑；
- 单份合同有特殊写法时，用 ``OVERRIDES`` 按合同号覆盖，不必污染全局词表；
- 词表本身是可评审的业务资产：法务/交付同学能直接核对「哪些词算指标列」，
  而不是去读正则。

配置只描述「怎么找」，不描述「怎么算」：金额、可用性、上限口径的计算逻辑仍在
``calculator.py`` 里，未识别到结构时一律走既有的澄清/拒绝语义，绝不猜测。
"""

from __future__ import annotations

import copy
from typing import Any

# ---------------------------------------------------------------------------
# 默认映射
# ---------------------------------------------------------------------------
# table_roles      表格角色识别：看表头/caption/首列与数据行的语义词，不看 caption 序号。
# columns          列语义同义词：按表头单元格包含关系定位列，找不到时回退到固定列序。
# intervals        区间写法：比较符/中文措辞/区间分隔符，以及区间是否含端点。
# caps             上限条款：按「范围词 + 上限词 + 百分比」定位，条款号只用于展示与引用。
# formula          可用性公式条款：按关键词定位引用。
# supplements      补充协议对目标值/上限的修订写法。
# availability_metric_keywords  SLA 表里「哪一行是可用性」的判定词。

DEFAULT_MAPPING: dict[str, Any] = {
    "table_roles": {
        # SLA/可用性目标表：表头或首列出现指标类词，且数据行出现可用性类词。
        "sla_target": {
            "header_any": ["指标", "指标项", "项目", "服务指标"],
            "data_any": ["可用性", "在线率", "availability"],
            "min_percent_rows": 0,
        },
        # 赔付阶梯表：出现赔付类词之一，且至少两行含百分比区间或阈值。
        "penalty_tier": {
            "header_any": ["赔付", "减免", "违约金", "比例", "阶梯", "区间"],
            "data_any": [],
            "min_percent_rows": 2,
        },
    },
    "columns": {
        # 指标名列（SLA 表）
        "metric": ["指标", "指标项", "项目", "服务指标", "指标名称"],
        # 目标值列（SLA 表）
        "target": ["目标", "目标值", "标准", "要求", "承诺值", "SLA"],
        # 区间/档位列（赔付阶梯表）
        "range": ["区间", "档位", "范围", "条件", "适用情形"],
        # 赔付比例列（赔付阶梯表）
        "rate": ["赔付", "减免", "违约金", "比例", "阶梯"],
        # 周期列（仅用于识别，不参与取值）
        "period": ["周期", "统计周期", "考核周期"],
        # 说明列（仅用于识别，取值时跳过）
        "note": ["说明", "备注", "描述", "注"],
    },
    "availability_metric_keywords": ["可用性", "在线率", "availability"],
    "intervals": {
        # 区间里代表「实际可用性」的变量写法
        "variable": ["A", "a", "可用性", "在线率", "实际可用性"],
        # 关键字按长度降序参与匹配，">=" 必须先于 ">" 被识别
        "lower_inclusive": [">=", "≥", "不低于", "不少于", "不小于", "大于等于", "达到", "以上", "及以上"],
        "lower_exclusive": [">", "高于", "大于", "超过"],
        "upper_inclusive": ["<=", "≤", "不超过", "不高于", "小于等于", "至多"],
        # 「以下」按档位互不重叠的惯例处理为不含端点（99% 以下 == A < 99%）
        "upper_exclusive": ["<", "低于", "小于", "不足", "以下"],
        # 「N%~M%」这类区间写法：按 [下界, 上界) 解析，避免相邻档位重叠
        "range_separators": ["~", "～", "-", "—", "–", "至", "到"],
        "range_lower_inclusive": True,
        "range_upper_inclusive": False,
    },
    "caps": {
        "single_scope": ["单次"],
        "annual_scope": ["年度", "累计"],
        "cap_keywords": ["上限", "不超过", "减免"],
        # 从范围词起向后扫描的窗口长度（字符），窗口在句末截断
        "window": 48,
    },
    "formula": {
        # 公式条款必须同时命中「主体词」与「细节词」
        "subject_any": ["可用性", "在线率"],
        "detail_any": ["计算公式", "统计周期", "不可用分钟数", "÷", "除以"],
    },
    "supplements": {
        "target_change_trigger": ["月度可用性目标值"],
        "target_change_pattern": r"月度可用性目标值由\s*(\d+(?:\.\d+)?)%\s*调整为\s*(\d+(?:\.\d+)?)%",
        "cap_change_trigger": ["年度累计减免上限", "单次事故减免上限"],
        "annual_cap_pattern": r"年度累计减免上限由\s*(\d+(?:\.\d+)?)%\s*调整为\s*(\d+(?:\.\d+)?)%",
        "single_cap_pattern": r"单次事故减免上限由\s*(\d+(?:\.\d+)?)%\s*调整为\s*(\d+(?:\.\d+)?)%",
    },
}

# ---------------------------------------------------------------------------
# 按合同号覆盖
# ---------------------------------------------------------------------------
# 某一份合同的表头/写法与默认词表不一致时，在这里补一条；键是合同号。
# 覆盖是「合并」而非「替换」：dict 递归合并，list 追加去重（保持原顺序），
# 标量直接替换。默认留空：没有哪份合同需要特例时，这里就应该是空的。
#
# 例：
# OVERRIDES = {
#     "CT-00042": {
#         "columns": {"range": ["达成率档位"]},
#         "caps": {"single_scope": ["单次事件"]},
#     },
# }
OVERRIDES: dict[str, dict[str, Any]] = {}


def _merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """递归合并覆盖项：dict 合并、list 追加去重、标量替换。"""
    for key, value in override.items():
        current = base.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            _merge(current, value)
        elif isinstance(current, list) and isinstance(value, list):
            for item in value:
                if item not in current:
                    current.append(item)
        else:
            base[key] = copy.deepcopy(value)
    return base


def resolve_mapping(contract_no: str | None = None) -> dict[str, Any]:
    """返回默认映射 + 该合同号覆盖项的深拷贝；调用方可以安全改写。"""
    mapping = copy.deepcopy(DEFAULT_MAPPING)
    override = OVERRIDES.get((contract_no or "").strip())
    if override:
        _merge(mapping, override)
    return mapping
