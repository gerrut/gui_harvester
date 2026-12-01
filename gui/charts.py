"""Small helpers around QtCharts."""
from __future__ import annotations

import math

from PySide6.QtCharts import (
    QBarCategoryAxis, QBarSeries, QBarSet, QChart, QChartView, QHorizontalBarSeries, QHorizontalPercentBarSeries,
    QHorizontalStackedBarSeries,
    QPercentBarSeries, QStackedBarSeries, QValueAxis,
)
from PySide6.QtCore import QMargins, Qt
from PySide6.QtGui import QColor, QCursor, QPainter
from PySide6.QtWidgets import QApplication, QToolTip

PALETTE = ["#4e79a7", "#f28e2b", "#59a14f", "#e15759", "#76b7b2", "#edc948", "#b07aa1", "#ff9da7",
           "#9c755f", "#bab0ac", "#86bcb6", "#d37295"]
REPO_COLOR = "#4e79a7"
ALL_COLOR = "#bab0ac"
SEMANTIC = {  # fixed colours for categories that mean something
    "Open access file": "#59a14f", "Embargoed file": "#edc948", "Closed / restricted file": "#e15759",
    "No file": "#bab0ac", "Publisher DOI": "#4e79a7", "DataCite DOI": "#76b7b2", "Other DOI": "#b07aa1",
    "DOI, agency not looked up": "#edc948", "Invalid DOI value": "#e15759", "No DOI": "#bab0ac", "URN:NBN and handle": "#59a14f",
    "URN:NBN only": "#4e79a7", "Handle only": "#76b7b2", "None": "#e15759", "(no licence)": "#bab0ac",
    "Other": "#d0d0d0",
}


def _dark() -> bool:
    return QApplication.palette().window().color().lightness() < 128


def _fmt(v: float, percent: bool) -> str:
    return f"{v:.1f}%" if percent else f"{int(round(v)):,}".replace(",", ".")


def bar_chart(title: str, categories: list[str], series: dict[str, list[float]], kind: str = "stacked",
              horizontal: bool = False, percent_values: bool = False, colors: dict[str, str] | None = None) -> QChartView:
    """kind: stacked | grouped | percent (100% stacked). ``series`` maps a legend name to one value per category."""
    chart = QChart()
    chart.setTitle(title)
    chart.setAnimationOptions(QChart.NoAnimation)
    chart.setTheme(QChart.ChartThemeDark if _dark() else QChart.ChartThemeLight)
    chart.setMargins(QMargins(4, 4, 4, 4))
    chart.legend().setAlignment(Qt.AlignBottom)
    chart.legend().setVisible(len(series) > 1)
    chart.legend().setShowToolTips(True)  # full name when a legend label is shortened
    if horizontal:
        cls = {"stacked": QHorizontalStackedBarSeries, "grouped": QHorizontalBarSeries,
               "percent": QHorizontalPercentBarSeries}[kind]
    else:
        cls = {"stacked": QStackedBarSeries, "grouped": QBarSeries, "percent": QPercentBarSeries}[kind]
    bars = cls()
    for i, (name, values) in enumerate(series.items()):
        s = QBarSet(name)
        for v in values:
            s.append(float(v or 0))
        color = (colors or {}).get(name) or SEMANTIC.get(name) or PALETTE[i % len(PALETTE)]
        s.setColor(QColor(color))
        s.setBorderColor(QColor(color))
        s.hovered.connect(lambda state, idx, s=s, name=name: QToolTip.showText(
            QCursor.pos(), f"{categories[idx]} · {name}: {_fmt(s.at(idx), percent_values)}") if state else QToolTip.hideText())
        bars.append(s)
    bars.setBarWidth(0.8)
    chart.addSeries(bars)
    cat_axis = QBarCategoryAxis()
    cat_axis.append([str(c) for c in categories])
    if hasattr(cat_axis, "setTruncateLabels"):
        cat_axis.setTruncateLabels(False)  # show full category names
    val_axis = QValueAxis()
    if kind == "percent" or percent_values:
        val_axis.setLabelFormat("%.0f%%")
        top = 100.0
        if kind != "percent":
            peak = max([max((v or 0 for v in vals), default=0) for vals in series.values()] + [1])
            top = min(100.0, math.ceil(peak * 1.05 / 20) * 20)
        val_axis.setRange(0, top)
        val_axis.setTickCount(int(top / 20) + 1)
    else:
        val_axis.setLabelFormat("%d")
    if not horizontal and len(categories) > 12:
        cat_axis.setLabelsAngle(-90)
    chart.addAxis(cat_axis, Qt.AlignLeft if horizontal else Qt.AlignBottom)
    chart.addAxis(val_axis, Qt.AlignBottom if horizontal else Qt.AlignLeft)
    bars.attachAxis(cat_axis)
    bars.attachAxis(val_axis)
    if kind != "percent" and not percent_values:
        val_axis.applyNiceNumbers()
    view = QChartView(chart)
    view.setRenderHint(QPainter.Antialiasing)
    view.setMinimumHeight(260)
    return view
