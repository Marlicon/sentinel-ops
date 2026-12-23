"""报告里的数字与口径格式化（批次三 T014）。

报告和驾驶舱显示同一个数，是「口径一致」这件事的最后一道防线：
两边都从这里取格式化规则，指标值、环比、比率的写法才不会各算各的。
"""

from __future__ import annotations

from typing import Any

COUNT_UNITS = {"笔", "单", "次", "个"}


def fmt_value(value: Any, unit: str = "") -> str:
    """按单位决定小数位：计数取整、比率与均分保留两位。"""
    if value is None:
        return "—"
    if not isinstance(value, (int, float)):
        return str(value)
    if unit in COUNT_UNITS:
        return f"{value:,.0f}"
    return f"{value:,.2f}"


def fmt_with_unit(value: Any, unit: str = "") -> str:
    text = fmt_value(value, unit)
    if text == "—" or not unit:
        return text
    return f"{text}{unit}" if unit == "%" else f"{text} {unit}"


def fmt_delta(ratio: Any) -> str:
    """环比：涨跌幅带方向，缺上期时给破折号而不是 0%。"""
    if ratio is None:
        return "—"
    if not isinstance(ratio, (int, float)):
        return str(ratio)
    percent = ratio * 100
    if abs(percent) < 0.05:
        return "持平"
    arrow = "↑" if percent > 0 else "↓"
    return f"{arrow}{abs(percent):.1f}%"


def fmt_ratio(value: Any, digits: int = 2) -> str:
    if value is None:
        return "—"
    return f"{value:.{digits}f}"


def scope_text(scope: dict[str, Any] | None) -> str:
    """异常范围压成一行：区域 / 行业 / 品类 / 优先级，缺哪项省哪项。"""
    if not scope:
        return "全域"
    parts = [
        str(scope[key])
        for key in ("region", "industry", "category", "priority", "product")
        if scope.get(key)
    ]
    return " / ".join(parts) if parts else "全域"
