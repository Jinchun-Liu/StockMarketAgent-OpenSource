"""AT-14. Inspect actual page boxes and decoded text from both delivery formats."""

from datetime import UTC, datetime
from decimal import Decimal
from io import BytesIO
from uuid import uuid4

from pypdf import PdfReader

from stock_assistant.contracts import research_v3 as v
from stock_assistant.modules.research.v3_pdf import evidence_appendix, render_pdf
from stock_assistant.modules.research.v3_tools import build_chart


def _report(count: int = 3) -> v.ReportVersionV3:
    known = datetime(2026, 10, 29, 7, tzinfo=UTC)
    points = [
        v.ChartDataPointV3(
            schema_version="3.0",
            chart_point_id=str(i),
            label=f"经营现金流{i}",
            value=Decimal(72),
            unit="百万元",
            period="2026Q3",
            known_at=known,
            evidence_ids=["yc26r1:cash"],
        )
        for i in range(count)
    ]
    claim = v.ReportClaimItemV3(
        schema_version="3.0",
        claim_id="cash",
        category="fact",
        text="前三季度现金净流入72百万元。",
        known_at=known,
        evidence_ids=["yc26r1:cash"],
    )
    return v.ReportVersionV3(
        schema_version="3.0",
        session_id=uuid4(),
        version=2,
        title="远川制造经营分析",
        subjects=[],
        scope="合并口径",
        as_of=known,
        model_mode="offline_deterministic",
        model_id="offline",
        data_authenticity="synthetic_demo",
        completeness_status="partial",
        summary_30s=v.Summary30sV3(
            schema_version="3.0",
            headline="利润与经营现金走势不同",
            core_answer="应收项目影响较大。",
            metrics=[],
            counter_evidence_or_gap="缺少账龄信息",
            next_step="核验下一期年报",
        ),
        charts_3m=[build_chart("line_bar", "现金变动", points)],
        sections_full=[
            v.ReportSectionV3(
                schema_version="3.0",
                anchor="cash",
                title="口径说明",
                plain_blocks=[claim],
                professional_blocks=[claim],
            )
        ],
        methods_ledger=[],
        calculations=[],
    )


def _pages(report: v.ReportVersionV3, kind: v.ExportKindV3) -> list[str]:
    data, count = render_pdf(report, kind)
    document = PdfReader(BytesIO(data), strict=True)
    assert count == len(document.pages)
    result = []
    for index, page in enumerate(document.pages, 1):
        assert abs(float(page.mediabox.width) - 595.28) < 0.1
        assert abs(float(page.mediabox.height) - 841.89) < 0.1
        text = page.extract_text()
        assert f"第 {index} 页" in text and "报告版本 V2" in text
        assert "合成测试数据" in text and "2026-10-29 15:00:00" in text
        result.append(text)
    return result


def test_at14_one_page_and_overflow_appendix() -> None:
    report = _report()
    assert evidence_appendix(report) == ["yc26r1:cash"]
    (page,) = _pages(report, "one_page_pdf")
    assert "远川制造经营分析" in page and "图注" in page and "[1] yc26r1:cash" in page
    report.summary_30s.core_answer = "应收项目影响较大。" * 220 + "结尾验证"
    pages = _pages(report, "one_page_pdf")
    assert len(pages) > 1 and "主要风险" in pages[0] and "图注" in pages[0]
    assert "附录" in pages[1] and "结尾验证" in "".join(pages[1:]).replace("\n", "")


def test_at14_long_professional_table_repeats_units_and_citations() -> None:
    pages = _pages(_report(180), "full_report_pdf")
    tables = [p for p in pages if "经营现金流" in p]
    assert len(tables) >= 4 and all(
        "数值 (单位 百万元)" in p and "项目 / 期间" in p for p in tables
    )
    assert any("口径说明" in p and "前三季度现金净流入" in p for p in pages)
    assert any("引用脚注" in p and "[1] yc26r1:cash" in p for p in pages)
    assert all("图注" in p for p in pages if "序列较长" in p)
