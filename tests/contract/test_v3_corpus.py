"""Point-in-time evidence and answer-key integrity for the offline research corpus."""

from collections import Counter
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from fractions import Fraction

import pytest

from stock_assistant.modules.research.v3_corpus import (
    ANNUAL_REVIEW_CASES,
    BenchmarkCalculationV3,
    SyntheticDisclosureV3,
    load_benchmark,
    load_disclosures,
    visible_disclosures,
)

_PUBLISHED = datetime(2026, 10, 28, 12, tzinfo=UTC)
_CORRECTED = datetime(2026, 11, 3, 1, tzinfo=UTC)
_ANNUAL = datetime(2027, 3, 28, 1, tzinfo=UTC)
_TICK = timedelta(microseconds=1)


def _yuanchuan(at: datetime, *, loss: bool = False) -> dict[str, SyntheticDisclosureV3]:
    docs = [
        d for d in visible_disclosures(at, negative_profit=loss) if d.company_id == "demo-yuanchuan"
    ]
    assert len(docs) == len({doc.period for doc in docs})
    return {doc.period: doc for doc in docs}


def test_yuanchuan_reconciliation_and_revision_cutoffs() -> None:
    with pytest.raises(ValueError, match="timezone"):
        visible_disclosures(_PUBLISHED.replace(tzinfo=None))
    assert not _yuanchuan(_PUBLISHED - _TICK)
    original = _yuanchuan(datetime.fromisoformat("2026-10-29T15:00:00+08:00"))
    prior, current = original["2025Q3"], original["2026Q3"]
    assert prior.disclosed_at == current.disclosed_at == _PUBLISHED
    assert current.ticker == "XSHE:000999" and current.display_name == "远川制造"
    assert current.missing_disclosures == ("应收账款账龄", "应收票据结算拆分")
    assert _yuanchuan(_CORRECTED - _TICK) == original
    revised = _yuanchuan(_CORRECTED)["2026Q3"]
    assert revised.known_at == _CORRECTED
    assert revised.supersedes == current.document_id
    assert revised.document_key == current.document_key
    assert (current.revision_no, revised.revision_no) == (1, 2)

    first, second = current.pages[-2:]
    assert (first.page_no, second.page_no) == (14, 15)
    assert first.table_id == second.table_id == "bridge"
    assert first.header == ("项目", "2025Q3", "2026Q3") and first.unit == "百万元"
    assert not second.header and second.unit is None
    for doc, expected in (
        (prior, (100, -20, -10, 15, 25, 110)),
        (current, (120, -75, -18, 22, 23, 72)),
        (revised, (120, -69, -18, 22, 23, 78)),
    ):
        assert doc.period_start == date(int(doc.period[:4]), 1, 1)
        assert doc.period_end == date(int(doc.period[:4]), 9, 30)
        cells = [cell for page in doc.pages if page.table_id == "bridge" for cell in page.cells]
        assert tuple(cell.value for cell in cells if cell.period == doc.period) == expected
        if doc != prior:
            assert tuple(cell.value for cell in cells if cell.period == prior.period) == (
                100,
                -20,
                -10,
                15,
                25,
                110,
            )
        assert doc.net_profit == expected[0]
        assert doc.operating_cash_flow == sum(expected[:-1]) == expected[-1]
    for doc, ratio in ((prior, 110), (current, 60), (revised, 65)):
        assert doc.operating_cash_flow * 100 / doc.net_profit == ratio


def test_annual_scenarios_are_mutually_exclusive() -> None:
    for loss in (False, True):
        assert "2026FY" not in _yuanchuan(_ANNUAL - _TICK, loss=loss)
    annual = _yuanchuan(_ANNUAL)["2026FY"]
    negative = _yuanchuan(_ANNUAL, loss=True)["2026FY"]
    assert annual.known_at == negative.known_at == _ANNUAL
    assert (annual.net_profit, annual.operating_cash_flow) == (160, 144)
    assert (negative.net_profit, negative.operating_cash_flow) == (-12, 15)
    for case, doc in zip(ANNUAL_REVIEW_CASES, (annual, negative), strict=True):
        assert doc.document_id == case.document_id and case.established_at < doc.known_at
        assert case.prior_probability == Decimal("0.65")
        if doc.net_profit <= 0:
            assert case.expected_ruling == "not_applicable" and case.expected_brier_error is None
        else:
            assert doc.operating_cash_flow / doc.net_profit == case.threshold == Decimal("0.90")
            assert case.expected_ruling == "satisfied"
            assert (
                (case.prior_probability - 1) ** 2 == case.expected_brier_error == Decimal("0.1225")
            )


def test_peer_scope_and_fiscal_periods() -> None:
    docs = {d.ticker: d for d in visible_disclosures(_PUBLISHED) if d.period.startswith("2026")}
    reference, peer, mismatch = (docs[k] for k in ("XSHE:000999", "XSHE:000998", "XSHG:600997"))
    assert peer.display_name == "汉江机电" and mismatch.display_name == "东海重工"
    assert peer.period_start == reference.period_start == date(2026, 1, 1)
    assert peer.period_end == reference.period_end == mismatch.period_end == date(2026, 9, 30)
    assert peer.scope == reference.scope == "consolidated"
    assert mismatch.fiscal_year_end == "03-31" and mismatch.scope == "parent_only"
    assert mismatch.period_start == date(2026, 4, 1)


def _recompute(calc: BenchmarkCalculationV3, values: dict[str, Fraction]) -> Fraction:
    operands = [values[key] for key in calc.operand_evidence_ids]
    if calc.operator == "ratio_delta_pp":
        assert calc.unit == "百分点"
        a, b, c, d = operands
        return (a / b - c / d) * 100
    if calc.operator == "ratio_percent":
        assert calc.unit == "%"
        cash, profit = operands
        return cash / profit * 100
    assert calc.unit == "百万元"
    if calc.operator == "difference":
        left, right = operands
        return left - right
    return sum(operands, Fraction())


def test_benchmark_has_independent_balanced_splits_and_recomputable_citations() -> None:
    docs = {doc.document_id: doc for doc in load_disclosures()}
    assert len(docs) == len(load_disclosures())
    values: dict[str, Fraction] = {}
    for doc in docs.values():
        for page in doc.pages:
            assert len({(c.row_idx, c.col_idx) for c in page.cells}) == len(page.cells)
            for cell in page.cells:
                assert cell.evidence_id not in values
                assert cell.evidence_id.startswith(doc.document_id + ":")
                values[cell.evidence_id] = Fraction(cell.value)
        if doc.period.endswith(("Q3", "H1")):
            assert doc.operating_cash_flow == sum(
                doc.cell(key).value
                for key in ("profit", "receivables", "inventory", "payables", "other")
            )
    cases = load_benchmark()
    assert len(cases) == len({c.item_id for c in cases}) == len({c.question for c in cases}) == 60
    assert len({(c.company_id, c.as_of) for c in cases}) == 60
    assert Counter(c.split for c in cases) == {"debug": 30, "holdout": 30}
    categories = Counter((c.split, c.category) for c in cases)
    assert len(categories) == 12 and set(categories.values()) == {5}
    companies: dict[str, set[str]] = {"debug": set(), "holdout": set()}
    years: dict[str, set[int]] = {"debug": set(), "holdout": set()}
    for case in cases:
        sources = [docs[key] for key in case.allowed_sources]
        assert all(max(d.disclosed_at, d.known_at) <= case.as_of for d in sources)
        assert case.company_id in {d.company_id for d in sources}
        companies[case.split].update(d.company_id for d in sources)
        years[case.split].add(case.as_of.year)
        cited = {cell.evidence_id for d in sources for page in d.pages for cell in page.cells}
        assert set(case.required_evidence_ids) <= cited
        assert case.answerable == (case.category != "insufficient_data_or_rights")
        if case.category == "cross_table_calc":
            assert case.required_calculations
        for calc in case.required_calculations:
            assert _recompute(calc, values) == Fraction(calc.result)
    assert companies["debug"].isdisjoint(companies["holdout"])
    assert years["debug"].isdisjoint(years["holdout"])
