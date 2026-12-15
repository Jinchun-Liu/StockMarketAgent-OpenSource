"""N04A-10. Verify that recursive calculations have only true source citations."""

from datetime import UTC, datetime
from io import BytesIO
from uuid import uuid4

import pytest
from pypdf import PdfReader

from stock_assistant.contracts import research_v3 as v
from stock_assistant.modules.research.v3_evidence import (
    published_items,
    resolve_leaves,
    source_ids,
    validate_bindings,
)
from stock_assistant.modules.research.v3_harness import HarnessResult, run_research
from stock_assistant.modules.research.v3_pdf import evidence_appendix, render_pdf


@pytest.fixture
async def comparison() -> HarnessResult:
    request = v.ResearchRequestCreateV3(
        schema_version="3.0",
        question="比较更正前后两版三季报的现金利润比变化",
        as_of=datetime(2026, 11, 4, tzinfo=UTC),
        subjects=[
            v.ResearchSubjectRefV3(
                schema_version="3.0",
                kind="instrument",
                ref="demo-yuanchuan",
                display_name="远川制造",
            )
        ],
    )
    grants = v.V3PermissionSet(
        schema_version="3.0",
        enabled_plugin_ids=list(v.PLUGIN_IDS),
        allow_raw_disclosure_text=True,
        allow_governed_web=False,
        allow_external_model_export=False,
    )
    return await run_research(request, grants, session_id=uuid4())


def test_n04a10_recursive_resolver_binds_every_published_operand(comparison: HarnessResult):
    report = comparison.report
    validate_bindings(report, comparison.evidence.keys())
    traces = {c.calculation_id: c for c in report.calculations}
    assert all(
        set(item.evidence_ids) <= comparison.evidence.keys() for item in published_items(report)
    )
    for doc in ("yc26r1", "yc26r2"):
        key = doc + ":ratio_pp"
        assert traces[key].operand_evidence_ids == [doc + ":ratio", doc + ":prior_ratio"]
        assert source_ids(report, [key]) == [
            doc + ":" + k for k in ("cash", "profit", "prior_cash", "prior_profit")
        ]
    assert source_ids(report, ["diff:yc26r2:ratio:yc26r1:ratio"]) == [
        "yc26r2:cash",
        "yc26r2:profit",
        "yc26r1:cash",
        "yc26r1:profit",
    ]
    # Corrupt persisted references must never turn into self-justifying footnotes.
    traces["yc26r2:ratio"].operand_evidence_ids[0] = "yc26r2:ratio_pp"
    with pytest.raises(ValueError, match="circular"):
        resolve_leaves(traces, ["yc26r2:ratio_pp"])
    traces["yc26r2:ratio"].operand_evidence_ids[0] = "unknown:cash"
    with pytest.raises(ValueError, match="unbound"):
        validate_bindings(report, comparison.evidence.keys())


def test_n04a10_pdf_footnotes_resolve_ratios_to_source_cells(comparison: HarnessResult):
    report = comparison.report
    refs = evidence_appendix(report)
    assert len(refs) == len(set(refs)) and set(refs) == set(comparison.evidence)
    data, count = render_pdf(report, "full_report_pdf")
    pdf = PdfReader(BytesIO(data), strict=True)
    assert len(pdf.pages) == count
    text = "".join(page.extract_text() for page in pdf.pages)
    compact = "".join(text.split())
    assert "引用脚注" in text
    for index, ref in enumerate(refs, 1):
        assert f"[{index}]{ref}" in compact
    for doc in ("yc26r1", "yc26r2"):
        assert doc + ":ratio" not in text and doc + ":prior_ratio" not in text
        refs_used = source_ids(report, [doc + ":ratio_pp"])
        citation = "".join(f"[{refs.index(ref) + 1}]" for ref in refs_used)
        assert citation in compact
    assert "percentage_point_change" in compact
