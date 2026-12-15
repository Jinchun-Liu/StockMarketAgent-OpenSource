"""Semantic report comparisons over independently published point-in-time evidence."""

from datetime import datetime
from decimal import Decimal
from uuid import uuid4

import pytest

from stock_assistant.contracts import research_v3 as v
from stock_assistant.modules.research.v3_comparison import compare_versions
from stock_assistant.modules.research.v3_harness import run_research


async def report(
    *,
    version: int = 1,
    corrected: bool = False,
    subject: str = "demo-yuanchuan",
    question: str = "利润增长, 为什么经营现金流下降?",
) -> v.ReportVersionV3:
    cutoff = "2026-11-03" if corrected else "2026-10-29"
    request = v.ResearchRequestCreateV3(
        schema_version="3.0",
        question=question,
        as_of=datetime.fromisoformat(cutoff + "T12:00:00+08:00"),
        subjects=[
            v.ResearchSubjectRefV3(
                schema_version="3.0", kind="instrument", ref=subject, display_name=subject
            )
        ],
    )
    permissions = v.V3PermissionSet(
        schema_version="3.0",
        allow_raw_disclosure_text=False,
        allow_external_model_export=False,
        allow_governed_web=False,
        enabled_plugin_ids=list(v.PLUGIN_IDS),
    )
    result = await run_research(request, permissions, session_id=uuid4(), version=version)
    return result.report


async def test_n04b10_real_revisions_preserve_corrected_cells_and_calculated_metrics():
    early = await report()
    late = await report(version=2, corrected=True)
    late.summary_30s.metrics[0].label = "经营现金流 (更正后)"
    diff = compare_versions(early, late)
    assert (diff.base, diff.target) == (1, 2)
    corrected = {
        (item.before, item.after): item.evidence_ids
        for item in diff.items
        if item.kind == "corrected_evidence"
    }
    assert set(corrected) == {("72 百万元", "78 百万元"), ("-75 百万元", "-69 百万元")}
    assert {"yc26r1:cash", "yc26r2:cash", "yc26r1:bridge_cash", "yc26r2:bridge_cash"} == set(
        corrected["72 百万元", "78 百万元"]
    )
    assert corrected["-75 百万元", "-69 百万元"] == ["yc26r1:receivables", "yc26r2:receivables"]
    assert not any(item.kind == "added_evidence" for item in diff.items)
    assert {(m.before, m.after) for m in diff.items if m.kind == "metric"} == {
        ("72 百万元", "78 百万元"),
        ("60 %", "65 %"),
        ("-38 百万元", "-32 百万元"),
    }
    assert any(m.kind == "judgment" and m.before != m.after for m in diff.items)
    assert {m.description for m in diff.items if m.kind == "unresolved"} == set(late.gaps)


async def test_n04b10_real_nonstandard_fiscal_year_and_parent_scope_incomparable():
    early = await report()
    peer = await report(version=2, subject="demo-donghai")
    items = compare_versions(early, peer).items
    reasons = [i.incomparable_reason for i in items if i.kind == "incomparable"]
    assert len(reasons) == 1 and all(
        token in reasons[0]
        for token in (
            "期间",
            "财年截止日",
            "03-31",
            "12-31",
            "合并范围",
            "parent_only",
            "consolidated",
        )
    )
    assert all(i.kind not in ("metric", "corrected_evidence") for i in items)
    assert any(i.kind == "added_evidence" for i in items)


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("unit", "万元", "单位"),
        ("unit", "USD", "币种"),
        ("period", "2025Q3", "期间"),
        ("scope", "parent_only", "覆盖范围"),
        ("trace_scope", "parent_only", "合并范围"),
    ],
)
async def test_n04b10_equal_amount_different_basis_never_silently_compared(field, value, reason):
    base = await report()
    target = base.model_copy(deep=True, update={"version": 2})
    if field == "scope":
        target.scope = value
    elif field == "trace_scope":
        key = target.summary_30s.metrics[1].calculation_id
        next(t for t in target.calculations if t.calculation_id == key).scope = value
    else:
        setattr(target.summary_30s.metrics[0], field, value)
    items = compare_versions(base, target).items
    assert any(i.kind == "incomparable" and reason in i.incomparable_reason for i in items)
    assert not any(i.kind in ("metric", "judgment", "corrected_evidence") for i in items)


async def test_n04b10_same_display_label_does_not_link_unrelated_metric_ids():
    base = await report()
    target = base.model_copy(deep=True, update={"version": 2})
    target.summary_30s.metrics[0].metric_id = "unrelated"
    target.summary_30s.metrics[0].value = Decimal(999)
    assert not any(i.kind == "metric" for i in compare_versions(base, target).items)


async def test_n04b10_simple_lookup_does_not_expose_unreferenced_bridge():
    early = await report(question="经营现金流是多少")
    late = await report(version=2, corrected=True, question="经营现金流是多少")
    items = compare_versions(early, late).items
    refs = {key for item in items for key in item.evidence_ids}
    assert "yc26r2:cash" in refs
    assert not any("receivables" in key for key in refs)
