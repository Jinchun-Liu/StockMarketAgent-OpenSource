"""A4 publication of the authorized report projection, with no source-text lookups."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import timedelta, timezone
from decimal import Decimal
from functools import lru_cache
from io import BytesIO

from reportlab.lib.pagesizes import A4  # type: ignore[import-untyped]
from reportlab.pdfbase import pdfmetrics  # type: ignore[import-untyped]
from reportlab.pdfbase.cidfonts import UnicodeCIDFont  # type: ignore[import-untyped]
from reportlab.pdfgen.canvas import Canvas  # type: ignore[import-untyped]

from stock_assistant.contracts import research_v3 as v
from stock_assistant.modules.research.v3_evidence import published_items, source_ids

_FONT = "STSong-Light"
_LEFT = 42
_WIDTH = float(A4[0]) - 2 * _LEFT
_TOP = float(A4[1]) - 48
_BOTTOM = 56
_INK = "#172C43"
_ACCENT = "#006B65"
_MUTED = "#425974"


def evidence_appendix(report: v.ReportVersionV3) -> list[str]:
    """Stable numbering is identical in preview, chart tables and the reference appendix."""
    refs = [ref for item in published_items(report) for ref in item.evidence_ids]
    refs.extend(trace.calculation_id for trace in report.calculations)
    return source_ids(report, refs)


@lru_cache(maxsize=8192)
def _width(char: str) -> float:
    return float(pdfmetrics.stringWidth(char, _FONT, 1))


def _wrap(text: str, size: int, width: float = _WIDTH) -> list[str]:
    lines = []
    line = ""
    used = 0.0
    for char in " ".join(text.split()):
        advance = _width(char) * size
        if used + advance > width:
            lines.append(line)
            line = ""
            used = 0.0
        line += char
        used += advance
    return [*lines, line]


class _Layout:
    def __init__(self, report: v.ReportVersionV3) -> None:
        pdfmetrics.registerFont(UnicodeCIDFont(_FONT))
        self.report = report
        self.buffer = BytesIO()
        self.pdf = Canvas(self.buffer, pagesize=A4, invariant=1, pageCompression=1)
        self.pdf.setTitle(report.title)
        self.page = 0
        self.notes = {ref: i for i, ref in enumerate(evidence_appendix(report), 1)}
        self.traces = {
            t.calculation_id: source_ids(report, [t.calculation_id]) for t in report.calculations
        }
        self.overflow: list[str] = []
        self.new_page()

    def draw(self, x: float, y: float, text: str, size: int = 11, color: str = _INK) -> None:
        self.pdf.setFillColor(color)
        self.pdf.setFont(_FONT, size)
        self.pdf.drawString(x, y, text)

    def new_page(self) -> None:
        if self.page:
            self.pdf.showPage()
        self.page += 1
        self.y = _TOP
        self.draw(_LEFT, _TOP + 14, "财经Agent", 10, _ACCENT)
        cutoff = self.report.as_of.astimezone(timezone(timedelta(hours=8)))
        status = {
            "synthetic_demo": "合成测试数据",
            "licensed_real": "已授权数据",
            "dev_only_unverified": "开发预览 / 尚未核实",
        }[self.report.data_authenticity]
        self.draw(
            _LEFT,
            28,
            f"报告版本 V{self.report.version}    信息截点 {cutoff:%Y-%m-%d %H:%M:%S} "
            f"(上海时间)    {status}    {self.report.model_mode}",
            8,
            _MUTED,
        )
        self.draw(_LEFT + _WIDTH - 44, 28, f"第 {self.page} 页", 9)
        self.pdf.setStrokeColor("#C6D4DE")
        self.pdf.line(_LEFT, 42, _LEFT + _WIDTH, 42)

    def need(self, height: float) -> None:
        if self.y - height < _BOTTOM:
            self.new_page()

    def compact(self, text: str, size: int, limit: int, width: float = _WIDTH) -> list[str]:
        lines = _wrap(text, size, width)
        if len(lines) <= limit:
            return lines
        self.overflow.append(text)
        end = f"...[{len(self.overflow)}]"
        return [
            *lines[: limit - 1],
            _wrap(lines[limit - 1], size, width - size * len(end))[0] + end,
        ]

    def lines(self, lines: Iterable[str], size: int, color: str = _INK) -> None:
        for line in lines:
            self.need(size + 5)
            self.draw(_LEFT, self.y - size, line, size, color)
            self.y -= size + 5
        self.y -= 6

    def text(self, text: str, size: int = 11, color: str = _INK) -> None:
        self.lines(_wrap(text, size), size, color)

    def section(self, title: str, paragraph: str) -> None:
        header = _wrap(title, 15)
        body = _wrap(paragraph, 11)
        block = len(header) * 20 + len(body) * 16 + 12
        self.need(block if block <= _TOP - _BOTTOM else len(header) * 20 + 42)
        self.lines(header, 15, _ACCENT)
        self.lines(body, 11)

    def citations(self, item: v.BoundValueV3 | v.ReportClaimItemV3) -> str:
        ids = [*item.evidence_ids, *self.traces.get(item.calculation_id or "", [])]
        return "".join(f"[{self.notes[ref]}]" for ref in source_ids(self.report, ids))

    def summary(self) -> None:
        summary = self.report.summary_30s
        self.lines(self.compact(self.report.title, 19, 2), 19)
        self.lines(self.compact(self.report.scope, 10, 1), 10, _MUTED)
        self.lines(self.compact(summary.headline, 14, 2), 14, _ACCENT)
        self.lines(self.compact(summary.core_answer, 12, 4), 12)
        for metric in summary.metrics:
            value = f"{metric.value} {metric.unit}   {metric.period}   {self.citations(metric)}"
            self.lines(self.compact(f"{metric.label}    {value}", 11, 2), 11, _ACCENT)
        self.chart(self.report.charts_3m[0])
        self.lines(self.compact("主要风险    " + summary.counter_evidence_or_gap, 11, 3), 11)
        self.lines(self.compact("下一步    " + summary.next_step, 11, 2), 11)
        if self.notes:
            self.lines(
                self.compact(
                    "引用    " + "   ".join(f"[{n}] {ref}" for ref, n in self.notes.items()), 8, 3
                ),
                8,
                _MUTED,
            )

    def chart(self, chart: v.ControlledChartSpecV3) -> None:
        """Keep the complete figure and its caption together. Long series use a table."""
        points = chart.points
        title = self.compact(chart.takeaway, 12, 2)
        caption = self.compact(
            f"图注    单位 {chart.unit}    {chart.source}    {chart.support}", 9, 2
        )
        long = len(points) > 9
        rows = 1 if long else len(points)
        self.need(len(title) * 17 + rows * 17 + len(caption) * 14 + 30)
        self.lines(title, 12, _ACCENT)
        if long:
            self.lines(["序列较长。完整数据见附表。"], 10)
        else:
            spans = []
            running = Decimal(0)
            for i, point in enumerate(points):
                value = point.value or Decimal(0)
                if chart.kind == "waterfall" and 0 < i < len(points) - 1:
                    spans.append((running, running + value))
                    running += value
                else:
                    spans.append((Decimal(0), value))
                    running = value
            low = min(min(pair) for pair in spans)
            high = max(max(pair) for pair in spans)
            scale = Decimal(200) / ((high - low) or Decimal(1))
            for point, (left, right) in zip(points, spans, strict=True):
                label = self.compact(point.label, 9, 1, 145)[0]
                self.draw(_LEFT, self.y - 11, label, 9)
                if point.value is not None:
                    x = _LEFT + 152 + float((min(left, right) - low) * scale)
                    self.pdf.setFillColor(_ACCENT if right >= left else "#B45732")
                    self.pdf.rect(
                        x, self.y - 12, float(abs(right - left) * scale), 9, stroke=0, fill=1
                    )
                rendered = str(point.value) if point.value is not None else "缺失"
                self.draw(_LEFT + 365, self.y - 11, self.compact(rendered, 9, 1, 140)[0], 9)
                self.y -= 17
        self.lines(caption, 9, _MUTED)

    def table(self, chart: v.ControlledChartSpecV3) -> None:
        self.need(86)
        self.lines(self.compact(chart.takeaway, 12, 2), 12, _ACCENT)

        def header() -> None:
            self.pdf.setFillColor("#E4EFF0")
            self.pdf.rect(_LEFT, self.y - 21, _WIDTH, 21, stroke=0, fill=1)
            self.draw(_LEFT + 4, self.y - 14, "项目 / 期间", 10)
            unit = self.compact(f"数值 (单位 {chart.unit})", 10, 1, 160)[0]
            self.draw(_LEFT + 224, self.y - 14, unit, 10)
            self.draw(_LEFT + 396, self.y - 14, "引用 / 说明", 10)
            self.y -= 26

        header()
        for p in chart.points:
            labels = _wrap(f"{p.label}   {p.period}", 10, 214)
            values = _wrap(str(p.value) if p.value is not None else "缺失", 10, 160)
            notes = _wrap(self.citations(p) + (p.incomparable_reason or ""), 9, 110)
            height = max(len(labels), len(values), len(notes))
            if self.y - 14 * height - 4 < _BOTTOM and height * 14 < _TOP - _BOTTOM - 30:
                self.new_page()
                header()
            for row in range(height):
                if self.y - 14 < _BOTTOM:
                    self.new_page()
                    header()
                for lines, x, size in ((labels, 4, 10), (values, 224, 10), (notes, 396, 9)):
                    if row < len(lines):
                        self.draw(_LEFT + x, self.y - 10, lines[row], size)
                self.y -= 14
            self.y -= 4
        self.y -= 12

    def professional(self) -> None:
        self.new_page()
        for section in self.report.sections_full:
            for i, claim in enumerate(section.professional_blocks):
                paragraph = claim.text + " " + self.citations(claim)
                if i == 0:
                    self.section(section.title, paragraph)
                else:
                    self.text(paragraph)
                if claim.alternative_explanation:
                    self.text("其他解释    " + claim.alternative_explanation, 10, _MUTED)
        for chart in self.report.charts_3m:
            self.chart(chart)
            self.table(chart)
            self.text(chart.alternative_explanation, 10, _MUTED)
        for i, trace in enumerate(self.report.calculations):
            result = (
                str(trace.result)
                if trace.result is not None
                else (f"{trace.numerator}/{trace.denominator}")
            )
            refs = "".join(f"[{self.notes[r]}]" for r in self.traces[trace.calculation_id])
            body = (
                f"{trace.period}   {trace.scope}   {trace.operator} "
                f"({', '.join(map(str, trace.operands))}) = {result} {trace.unit}   {refs}"
            )
            if i == 0:
                self.section("复算记录", body)
            else:
                self.text(body)
        for d in self.report.quality_dimensions:
            value = str(d.score) if d.score is not None else "未评分   " + str(d.unscored_reason)
            self.text(f"{d.dimension}    {value}")
        if self.report.gaps:
            self.section("待核实问题", self.report.gaps[0])
            for gap in self.report.gaps[1:]:
                self.text(gap)
        for ref, index in self.notes.items():
            note = f"[{index}] {ref}"
            if index == 1:
                self.section("引用脚注", note)
            else:
                self.text(note, 10)

    def finish(self) -> tuple[bytes, int]:
        if self.overflow:
            self.new_page()
            self.section("附录    完整文字", f"[1] {self.overflow[0]}")
            for index, item in enumerate(self.overflow[1:], 2):
                self.text(f"[{index}] {item}")
        self.pdf.save()
        return self.buffer.getvalue(), self.page


def render_pdf(report: v.ReportVersionV3, kind: v.ExportKindV3) -> tuple[bytes, int]:
    layout = _Layout(report)
    layout.summary()
    if kind == "full_report_pdf":
        layout.professional()
    elif kind == "one_page_pdf":
        if len(report.charts_3m[0].points) > 9:
            layout.new_page()
            layout.table(report.charts_3m[0])
    else:
        raise ValueError("unknown export kind")
    return layout.finish()
