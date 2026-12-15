"""A lesson earns credit only for a measured and executed attribution check."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from stock_assistant.contracts import research_v3 as v
from stock_assistant.modules.research import v3_lessons
from stock_assistant.modules.research.v3_harness import run_research
from stock_assistant.modules.research.v3_lessons import (
    VERSION,
    LessonAvailability,
    candidate_for_benchmark,
    eligible,
    evaluate_attribution,
)

NOW = datetime(2026, 10, 29, tzinfo=UTC)
AVAILABLE = LessonAvailability(disclosed_at=NOW, known_at=NOW, reviewed_at=NOW, enabled_at=NOW)


@pytest.mark.parametrize("field", ["trigger_condition", "recommendation", "version"])
def test_n04a13_candidate_specific_receipt(field: str) -> None:
    candidate = candidate_for_benchmark()
    receipt = evaluate_attribution(candidate, NOW)
    assert receipt.passed and receipt.sample_size == 10
    assert (receipt.repeated_errors_before, receipt.repeated_errors_after) == (5, 0)
    assert 0 < receipt.evidence_support_delta < 1
    assert receipt.refusal_rate_delta == 0 and receipt.cost_delta_units == 0
    enabled = candidate.model_copy(update={"status": "enabled", "evaluation": receipt})
    assert eligible(enabled, NOW, AVAILABLE)
    assert not eligible(enabled, NOW - timedelta(seconds=1), AVAILABLE)
    assert not eligible(enabled.model_copy(update={"status": "revoked"}), NOW, AVAILABLE)
    changed = enabled.model_copy(update={field: "different"})
    assert not eligible(changed, NOW, AVAILABLE)
    mismatch = evaluate_attribution(changed, NOW)
    assert not mismatch.passed and mismatch.holdout_id != receipt.holdout_id
    assert mismatch.repeated_errors_after == mismatch.repeated_errors_before
    assert mismatch.evidence_support_delta == 0


@pytest.mark.parametrize(
    "last_event", ["disclosed_at", "known_at", "reviewed_at", "evaluated_at", "enabled_at"]
)
def test_n04a_r2_01_latest_event_controls_inclusive_lesson_cutoff(last_event: str) -> None:
    candidate = candidate_for_benchmark()
    late = NOW + timedelta(days=1)
    timing = AVAILABLE if last_event == "evaluated_at" else replace(AVAILABLE, **{last_event: late})
    receipt = evaluate_attribution(candidate, late if last_event == "evaluated_at" else NOW)
    enabled = candidate.model_copy(update={"status": "enabled", "evaluation": receipt})
    assert not eligible(enabled, late)
    assert timing.effective_known_at(receipt.evaluated_at) == late
    assert not eligible(enabled, late - timedelta(microseconds=1), timing)
    assert eligible(enabled, late, timing)


def test_n04a13_cost_and_refusal_gate_independent_of_error_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    candidate = candidate_for_benchmark()
    with monkeypatch.context() as changes:
        changes.setitem(v3_lessons._OPERATION_UNITS, "attribution_guard", Decimal("0.01"))
        result = evaluate_attribution(candidate, NOW)
        assert result.repeated_errors_after == 0 and result.cost_delta_units == Decimal("0.07")
        assert not result.passed
    monkeypatch.setattr(v3_lessons, "_guard", lambda *args: "unknown")
    refusal = evaluate_attribution(candidate, NOW)
    assert refusal.repeated_errors_after == 0 and refusal.refusal_rate_delta > 0
    assert not refusal.passed


async def test_n04a13_guard_requires_actual_breakdown_and_attribution_gap() -> None:
    request = v.ResearchRequestCreateV3(
        schema_version="3.0",
        as_of=NOW,
        question="远川利润增长为什么经营现金流下降?",
        subjects=[
            v.ResearchSubjectRefV3(
                schema_version="3.0",
                ref="demo-yuanchuan",
                kind="instrument",
                display_name="远川制造",
            )
        ],
    )
    grants = v.V3PermissionSet(
        schema_version="3.0",
        enabled_plugin_ids=list(v.PLUGIN_IDS),
        allow_governed_web=False,
        allow_external_model_export=False,
        allow_raw_disclosure_text=True,
    )
    baseline = await run_research(request, grants, session_id=uuid4())
    guarded = await run_research(request, grants, session_id=uuid4(), lessons=(VERSION,))
    lookup = await run_research(
        request.model_copy(update={"question": "这份表的经营现金流是多少"}),
        grants,
        session_id=uuid4(),
        lessons=(VERSION,),
    )
    numeric = await run_research(
        request.model_copy(update={"question": "远川经营现金流同比变化多少?"}),
        grants,
        session_id=uuid4(),
        lessons=(VERSION,),
    )
    assert "check_breakdown" in numeric.calls and numeric.report.gaps
    for run in (baseline, lookup, numeric):
        assert not any(m.method_id.startswith("lesson:") for m in run.report.methods_ledger)
    ledger = next(m for m in guarded.report.methods_ledger if m.method_id == "lesson:" + VERSION)
    assert ledger.verified and "check_breakdown" in guarded.calls
    assert "check_breakdown:yc26r1" in ledger.tool_result_refs
    assert "attribution_guard:" + VERSION in ledger.tool_result_refs
    for section in guarded.report.sections_full:
        for blocks in (section.plain_blocks, section.professional_blocks):
            guard = next(c for c in blocks if c.claim_id.startswith("guard:"))
            assert "其他经营往来" in guard.text and guard.claim_id in ledger.bound_refs
            assert set(guard.evidence_ids) == {"yc26r1:receivables", "yc26r1:prior_receivables"}
            assert set(ledger.bound_refs) <= {c.claim_id for c in blocks}
