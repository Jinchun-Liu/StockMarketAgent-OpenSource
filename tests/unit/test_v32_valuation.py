"""PIT valuation and source coverage across the five-year EOD window."""

from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from statistics import median
from zoneinfo import ZoneInfo

import exchange_calendars

from stock_assistant.contracts.finance_v3 import PriceBarV3, WindowV3
from stock_assistant.modules.research.finance_market import market, valuation_values
from stock_assistant.modules.research.finance_math import Fact, Traces, display

SUBJECT = "XNAS:TEST"
KNOWN = datetime(2020, 2, 10, 20, tzinfo=UTC)


def _bar(day: date, value: int) -> PriceBarV3:
    price = Decimal(value)
    return PriceBarV3(
        schema_version="3.1",
        day=day,
        open=price,
        close=price,
        high=price,
        low=price,
        volume=Decimal(100),
        known_at=datetime.combine(day, time(16), ZoneInfo("America/New_York")),
        calculation_id=f"price:{day}",
        evidence_ids=[f"bar:{day}"],
        event_ids=[],
        incomplete=False,
    )


def _facts() -> list[Fact]:
    start = date(2019, 1, 1)
    result = [
        Fact(
            SUBJECT,
            name,
            Decimal(q * value),
            "USD",
            start,
            end,
            KNOWN,
            f"sec:{name}:{q}",
            disclosed_at=KNOWN,
        )
        for q, end in enumerate(
            (date(2019, 3, 31), date(2019, 6, 30), date(2019, 9, 30), date(2019, 12, 31)), 1
        )
        for name, value in (("net_income", 25_000_000), ("revenue", 250_000_000))
    ]
    result.append(
        Fact(
            SUBJECT,
            "diluted_shares",
            Decimal(1_000_000),
            "shares",
            start,
            date(2019, 12, 31),
            KNOWN,
            "sec:diluted",
        )
    )
    return result


def test_five_year_daily_history_complete_traces_and_warmup() -> None:
    dates = [
        s.date()
        for s in exchange_calendars.get_calendar("XNYS").sessions_in_range(
            "2020-02-11", "2025-06-30"
        )
    ][:1320]
    assert len(dates) == 1320
    bars = [_bar(d, i) for i, d in enumerate(dates, 1)]
    traces: Traces = {}
    candles, series, gaps = market(
        SUBJECT,
        bars,
        WindowV3.DAY,
        traces,
        as_of=bars[-1].known_at,
        timezone="America/New_York",
        currency="USD",
        calendar=set(dates),
        facts=_facts(),
    )
    assert len(candles) == 1320 and not gaps
    points = {
        name: [p for s in series if s.metric_id == name for p in s.points]
        for name in {s.metric_id for s in series}
    }
    for n in (20, 50, 60, 200):
        ma = points[f"ma{n}"]
        assert ma[n - 2].is_missing and ma[n - 1].value == Decimal(n + 1) / 2
        ref = ma[-1].calculation_id
        assert ref and len(traces[ref].inputs) == n
        assert [p.value for p in traces[ref].inputs] == [b.close for b in bars[-n:]]
    assert points["market_cap"][-1].value == 1320
    assert points["pe_ttm"][-1].value == Decimal("13.2")
    assert points["ps_ttm"][-1].value == Decimal("1.32")
    pe = points["pe_ttm"][-1]
    assert set(pe.evidence_ids) == {
        f"bar:{dates[-1]}",
        "sec:diluted",
        *(f"sec:net_income:{q}" for q in range(1, 5)),
    }
    assert pe.calculation_id
    assert len(traces[pe.calculation_id].inputs) == 9  # close, shares, 1Q and three YTD differences
    cutoff = dates[-1].replace(year=dates[-1].year - 5)
    sample = [b for b in bars if b.day >= cutoff]
    for prefix, divisor in (("pe", 100), ("ps", 1000)):
        middle = points[f"{prefix}_median_5y"]
        assert len(middle) == 1
        assert middle[0].value == display(median([b.close / divisor for b in sample]))
        rank = points[f"{prefix}_percentile_5y"][-1]
        assert rank.value == display(Decimal(100) - Decimal(50) / len(sample))
        assert rank.calculation_id
        leaves = traces[rank.calculation_id].inputs
        assert [p.value for p in leaves if p.label == "close"] == [b.close for b in sample]
        assert {p.label for p in leaves} == {
            "close",
            "diluted_shares",
            "net_income" if prefix == "pe" else "revenue",
        }


def test_close_cutoff_after_dst_switch_revisions_and_future_end() -> None:
    bars = [_bar(date(2020, 3, day), 100) for day in (9, 10, 11)]
    after_close = bars[0].known_at + timedelta(seconds=1)
    facts = _facts()
    shares = facts.pop()
    facts.extend(
        [
            replace(
                shares,
                metric_id="common_shares",
                start=None,
                value=Decimal(500_000),
                evidence_id="sec:common",
                basis="dei",
            ),
            replace(shares, disclosed_at=after_close),
            replace(
                shares, end=date(2020, 3, 31), value=Decimal(9_000_000), evidence_id="sec:future"
            ),
            replace(
                shares, subject_ref="XNAS:OTHER", value=Decimal(8_000_000), evidence_id="sec:other"
            ),
            replace(
                facts[-2],
                value=Decimal(-1),
                known_at=bars[1].known_at + timedelta(seconds=1),
                evidence_id="sec:restated",
            ),
            replace(
                facts[-1],
                unit="EUR",
                value=Decimal(8),
                known_at=after_close,
                evidence_id="sec:foreign",
            ),
        ]
    )
    values = valuation_values(SUBJECT, bars, facts)
    assert [p.amount for p in values["market_cap"]] == [50, 100, 100]
    assert [p.amount for p in values["pe_ttm"]] == [Decimal("0.5"), 1, None]
    assert [p.amount for p in values["ps_ttm"]] == [Decimal("0.05"), Decimal("0.1"), Decimal("0.1")]
    assert values["pe_ttm"][-1].reason == "nonpositive_base"
    assert values["pe_percentile_5y"][0].amount == 75
    assert all(
        f.known_at <= bar.known_at
        for bar, v in zip(bars, values["pe_ttm"], strict=True)
        for f in v.leaves
    )
    assert not any(
        f.evidence_id in {"sec:future", "sec:other", "sec:foreign"}
        for series in values.values()
        for p in series
        for f in p.leaves
    )


def test_missing_quarter_does_not_allow_annual_total_as_ttm() -> None:
    bars = [_bar(date(2020, 3, 9), 100)]
    facts = [f for f in _facts() if f.evidence_id != "sec:net_income:2"]
    values = valuation_values(SUBJECT, bars, facts)
    assert values["pe_ttm"][0].amount is None
    assert values["ps_ttm"][0].amount == Decimal("0.1")
    assert values["pe_median_5y"][0].amount is None


def test_us_holiday_week_is_complete_but_partial_boundary_weeks_are_not() -> None:
    # Thanksgiving Thursday is closed, while Friday is an actual trading day.
    bars = [_bar(date(2024, 11, 22), 100)]
    bars.extend(_bar(date(2024, 11, day), 100) for day in (25, 26, 27, 29))
    bars.append(_bar(date(2024, 12, 2), 100))
    weekly, _, _ = market(
        SUBJECT,
        bars,
        WindowV3.WEEK,
        {},
        as_of=bars[-1].known_at,
        timezone="America/New_York",
        currency="USD",
    )
    assert [week.incomplete for week in weekly] == [True, False, True]
    assert weekly[1].volume == 400


def test_conflicting_share_counts_cannot_be_resolved_by_evidence_order() -> None:
    facts = _facts()
    facts.append(replace(facts[-1], value=Decimal(42), evidence_id="sec:conflict"))
    bars = [_bar(date(2020, 3, 9), 100)]
    assert valuation_values(SUBJECT, bars, facts)["market_cap"][0].amount is None
    facts.append(
        replace(
            facts[-1],
            metric_id="common_shares",
            start=None,
            value=Decimal(500000),
            evidence_id="sec:fallback",
        )
    )
    assert valuation_values(SUBJECT, bars, facts)["market_cap"][0].amount == 50


def test_nvda_five_year_4_to_1_and_10_to_1_split_reconciliation_and_safety_net() -> None:
    """NVDA 4:1 (2021-07-20) + 10:1 (2024-06-10) produces continuous ~45x-75x PE-TTM."""
    from calendar import monthrange

    from stock_assistant.contracts import research_v3 as v
    from stock_assistant.modules.research.finance_math import SplitEvent
    from stock_assistant.modules.research.v3_harness_finance import attach_finance, finance_evidence
    from stock_assistant.modules.research.v3_harness_runtime import Runtime

    nvda = "XNAS:NVDA"
    facts: list[Fact] = []
    # Build quarterly single-quarter revenues, net incomes, and PIT share counts 2019Q1..2025Q2:
    # - Before 2021Q3 (filed <= 2021-05): ~628M shares (pre-4:1 and pre-10:1 = 40x cumulative)
    # - 2021Q3..2024Q1 (filed 2021-10..2024-04): ~2,510M..2,494M shares (post-4:1, pre-10:1 = 10x)
    # - 2024Q2..2025Q2 (filed >= 2024-08): ~24,900M shares (post-10:1 = 1x)
    quarterly_ni: dict[int, int] = {
        2019: 1_500,
        2020: 1_625,
        2021: 2_000,
        2022: 2_500,
        2023: 5_000,
        2024: 12_500,
        2025: 13_750,
    }
    for year in range(2019, 2026):
        for q in range(1, 5):
            if (year, q) > (2025, 2):
                break
            q_start = date(year, 3 * q - 2, 1)
            q_end = date(year, 3 * q, monthrange(year, 3 * q)[1])
            known = datetime(q_end.year, q_end.month, q_end.day, 21, tzinfo=UTC) + timedelta(
                days=28
            )
            doc_key = f"nvda:{year}Q{q}"
            ni = Decimal(quarterly_ni[year] * 1_000_000)
            rev = ni * 4
            if (year, q) <= (2021, 2):
                shares_val = Decimal(628_000_000)
            elif (year, q) <= (2024, 1):
                shares_val = Decimal(2_512_000_000 if year <= 2022 else 2_494_000_000)
            else:
                shares_val = Decimal(24_900_000_000)
            for m_name, val, unit in (
                ("net_income", ni, "USD"),
                ("revenue", rev, "USD"),
                ("diluted_shares", shares_val, "shares"),
            ):
                facts.append(
                    Fact(
                        nvda,
                        m_name,
                        val,
                        unit,
                        q_start,
                        q_end,
                        known,
                        f"sec:{year}Q{q}:{m_name}",
                        disclosed_at=known,
                        title=f"{nvda} 10-Q",
                        locator=f"10-Q {year}Q{q} us-gaap:{m_name}",
                        document_key=doc_key,
                    )
                )

    # Add realistic SEC 10-Q comparative share restatements:
    # 1) 2022Q2 10-Q restates 2021Q2 diluted_shares from 628M -> 2,512M (4:1 split)
    known_2022q2 = datetime(2022, 6, 30, 21, tzinfo=UTC) + timedelta(days=28)
    facts.append(
        Fact(
            nvda,
            "diluted_shares",
            Decimal(2_512_000_000),
            "shares",
            date(2021, 4, 1),
            date(2021, 6, 30),
            known_2022q2,
            "sec:2022Q2:restated_2021Q2_shares",
            disclosed_at=known_2022q2,
            title=f"{nvda} 10-Q",
            locator="10-Q 2022Q2 comparative 2021Q2",
            document_key="nvda:2022Q2",
        )
    )
    # 2) 2025Q1 10-Q restates 2024Q1 diluted_shares from 2,494M -> 24,940M (10:1 split)
    known_2025q1 = datetime(2025, 3, 31, 21, tzinfo=UTC) + timedelta(days=28)
    facts.append(
        Fact(
            nvda,
            "diluted_shares",
            Decimal(24_940_000_000),
            "shares",
            date(2024, 1, 1),
            date(2024, 3, 31),
            known_2025q1,
            "sec:2025Q1:restated_2024Q1_shares",
            disclosed_at=known_2025q1,
            title=f"{nvda} 10-Q",
            locator="10-Q 2025Q1 comparative 2024Q1",
            document_key="nvda:2025Q1",
        )
    )

    # Post-split price path scaled to ~60x PIT TTM net income across all 5 years (~1,280 sessions):
    dates = [
        s.date()
        for s in exchange_calendars.get_calendar("XNYS").sessions_in_range(
            "2020-08-03", "2025-08-29"
        )
    ]
    ni_schedule = sorted(
        ((f.known_at, f.value) for f in facts if f.metric_id == "net_income"),
        key=lambda item: item[0],
    )
    bars: list[PriceBarV3] = []
    for d in dates:
        stamp = datetime.combine(d, time(16), ZoneInfo("America/New_York")).astimezone(UTC)
        visible_ni = [val for known_at, val in ni_schedule if known_at <= stamp][-4:]
        ttm_ni = sum(visible_ni, Decimal(0))
        target_multiple = Decimal(55 + (d.toordinal() % 13))  # 55x..67x realistic band
        post_split_price = (target_multiple * ttm_ni / Decimal(25_000_000_000)).quantize(
            Decimal("0.01")
        )
        bars.append(
            PriceBarV3(
                schema_version="3.1",
                day=d,
                open=post_split_price,
                high=post_split_price,
                low=post_split_price,
                close=post_split_price,
                volume=Decimal(1_000_000),
                known_at=stamp,
                calculation_id=f"bar.v1:{d}",
                evidence_ids=[f"bar:{d}"],
                event_ids=[],
                incomplete=False,
            )
        )

    yahoo_splits = (
        SplitEvent(date(2021, 7, 20), Decimal(4), Decimal(1)),
        SplitEvent(date(2024, 6, 10), Decimal(10), Decimal(1)),
    )
    # Verify BOTH with Yahoo split events AND with SEC comparative restatements alone:
    for mode_splits in (yahoo_splits, ()):
        traces: Traces = {}
        _, series, gaps = market(
            nvda,
            bars,
            WindowV3.DAY,
            traces,
            as_of=bars[-1].known_at,
            timezone="America/New_York",
            currency="USD",
            calendar=set(dates),
            facts=facts,
            splits=mode_splits,
        )
        assert not gaps
        by_metric = {
            name: [p for s in series if s.metric_id == name for p in s.points]
            for name in {s.metric_id for s in series}
        }
        pe_vals = [p.value for p in by_metric["pe_ttm"] if p.value is not None]
        assert len(pe_vals) == len(bars)
        # Continuous ~45x-75x PE-TTM across the entire 5Y window (ZERO 10x or 40x cliff!)
        assert min(pe_vals) >= Decimal("45") and max(pe_vals) <= Decimal("75")
        # Trace formulas explicitly record the exact split multiplier on pre-split regimes:
        early_calc = by_metric["market_cap"][0].calculation_id
        mid_calc = next(
            p.calculation_id for p in by_metric["market_cap"] if p.period == "2024-05-24"
        )
        assert early_calc and "split_factor=40/1" in traces[early_calc].formula
        assert mid_calc and "split_factor=10/1" in traces[mid_calc].formula
        assert Decimal("45") <= by_metric["pe_median_5y"][0].value <= Decimal("75")

    # Verify Runtime.finance_context integration produces clean ~55-65x median without corruption:
    req = v.ResearchRequestCreateV3(
        schema_version="3.0",
        question="分析英伟达五年估值分位",
        as_of=bars[-1].known_at,
        source_policy="authorized_all",
        subjects=[
            v.ResearchSubjectRefV3(
                schema_version="3.0", ref=nvda, display_name="NVDA", kind="instrument"
            )
        ],
    )
    perms = v.V3PermissionSet(
        schema_version="3.0",
        enabled_plugin_ids=list(v.PLUGIN_IDS),
        allow_governed_web=False,
        allow_raw_disclosure_text=True,
        allow_external_model_export=False,
    )
    rt = Runtime(req, perms, [], None, None, None, ())
    attach_finance(rt, finance_evidence(facts, bars[-1].known_at), bars=bars, facts=facts)
    calcs = {
        x["metric_id"]: Decimal(x["value"])
        for x in rt.finance_context
        if x["kind"] == "calculation"
    }
    assert Decimal("45") <= calcs["pe_median_5y"] <= Decimal("75")

    # Fail-Closed Safety Net: remove comparative restatements and Yahoo splits -> must NEVER emit
    # 10x/40x corrupted historical points, instead marking pre-jump points split_basis_unverified!
    unreconciled_facts = [f for f in facts if "restated_" not in f.evidence_id]
    _, unrec_series, unrec_gaps = market(
        nvda,
        bars,
        WindowV3.DAY,
        {},
        as_of=bars[-1].known_at,
        timezone="America/New_York",
        currency="USD",
        calendar=set(dates),
        facts=unreconciled_facts,
        splits=(),
    )
    assert "split_basis_unverified" in unrec_gaps
    unrec_pts = {
        name: [p for s in unrec_series if s.metric_id == name for p in s.points]
        for name in {s.metric_id for s in unrec_series}
    }
    pre_jump = next(p for p in unrec_pts["pe_ttm"] if p.period == "2024-05-24")
    assert pre_jump.value is None and pre_jump.incomparable_reason == "split_basis_unverified"
    assert unrec_pts["pe_median_5y"][0].value is None
    assert unrec_pts["pe_median_5y"][0].incomparable_reason == "split_basis_unverified"


def test_adr_foreign_private_issuers_20f_and_6k_fail_closed() -> None:
    """20-F / 6-K issuers (TSM, BABA, PDD) fail closed with adr_ratio_unverified."""
    from stock_assistant.contracts import research_v3 as v
    from stock_assistant.modules.research.v3_harness_finance import attach_finance, finance_evidence
    from stock_assistant.modules.research.v3_harness_runtime import Runtime

    for subject, form in (("XNYS:TSM", "20-F"), ("XNYS:BABA", "20-F/A"), ("XNAS:PDD", "6-K")):
        adr_facts = [
            replace(
                f,
                subject_ref=subject,
                title=f"{subject} {form}",
                locator=f"{form} 0001-25-000001 ifrs-full:{f.metric_id}",
            )
            for f in _facts()
        ]
        bars = [_bar(date(2020, 3, 9), 150), _bar(date(2020, 3, 10), 155)]
        _, series, gaps = market(
            subject,
            bars,
            WindowV3.DAY,
            {},
            as_of=bars[-1].known_at,
            timezone="America/New_York",
            currency="USD",
            calendar={b.day for b in bars},
            facts=adr_facts,
        )
        assert "adr_ratio_unverified" in gaps
        for m_name in (
            "market_cap",
            "pe_ttm",
            "ps_ttm",
            "pe_median_5y",
            "ps_median_5y",
            "pe_percentile_5y",
            "ps_percentile_5y",
        ):
            pts = [p for s in series if s.metric_id == m_name for p in s.points]
            assert pts and all(
                p.value is None and p.incomparable_reason == "adr_ratio_unverified" for p in pts
            )

        req = v.ResearchRequestCreateV3(
            schema_version="3.0",
            question="估值分析",
            as_of=bars[-1].known_at,
            source_policy="authorized_all",
            subjects=[
                v.ResearchSubjectRefV3(
                    schema_version="3.0", ref=subject, display_name=subject, kind="instrument"
                )
            ],
        )
        perms = v.V3PermissionSet(
            schema_version="3.0",
            enabled_plugin_ids=list(v.PLUGIN_IDS),
            allow_governed_web=False,
            allow_raw_disclosure_text=True,
            allow_external_model_export=False,
        )
        rt = Runtime(req, perms, [], None, None, None, ())
        attach_finance(
            rt, finance_evidence(adr_facts, bars[-1].known_at), bars=bars, facts=adr_facts
        )
        assert "adr_ratio_unverified" in rt.gaps
        emitted = {x["metric_id"] for x in rt.finance_context if x["kind"] == "calculation"}
        assert not emitted.intersection(
            {"market_cap", "pe_ttm", "ps_ttm", "pe_median_5y", "pe_percentile_5y"}
        )


def test_drawdown_window_consistency_across_1460_bar_warmup() -> None:
    """AnalysisPageV3 and Runtime.finance_context report identical drawdown over 1,460 bars."""
    from stock_assistant.contracts import research_v3 as v
    from stock_assistant.modules.research.v3_harness_finance import attach_finance
    from stock_assistant.modules.research.v3_harness_runtime import Runtime

    dates = [
        s.date()
        for s in exchange_calendars.get_calendar("XNYS").sessions_in_range(
            "2019-09-01", "2025-07-07"
        )
    ][-1460:]
    assert len(dates) == 1460
    # Peak in early warmup window (bar #20 = 400), trough = 100 (-75%), latest = 200 (-50%)
    bars = [
        _bar(d, 400 if idx == 20 else 100 if idx == 400 else 200) for idx, d in enumerate(dates)
    ]
    _, series, gaps = market(
        SUBJECT,
        bars,
        WindowV3.DAY,
        {},
        as_of=bars[-1].known_at,
        timezone="America/New_York",
        currency="USD",
        calendar=set(dates),
    )
    assert not gaps
    page_max_dd = next(s.points[-1].value for s in series if s.metric_id == "max_drawdown")
    page_curr_dd = next(s.points[-1].value for s in series if s.metric_id == "drawdown")
    assert page_max_dd == Decimal("-75.00")
    assert page_curr_dd == Decimal("-50.00")

    req = v.ResearchRequestCreateV3(
        schema_version="3.0",
        question="回撤分析",
        as_of=bars[-1].known_at,
        source_policy="authorized_all",
        subjects=[
            v.ResearchSubjectRefV3(
                schema_version="3.0", ref=SUBJECT, display_name="Test", kind="instrument"
            )
        ],
    )
    perms = v.V3PermissionSet(
        schema_version="3.0",
        enabled_plugin_ids=list(v.PLUGIN_IDS),
        allow_governed_web=False,
        allow_raw_disclosure_text=True,
        allow_external_model_export=False,
    )
    rt = Runtime(req, perms, [], None, None, None, ())
    attach_finance(rt, [], bars=bars, facts=[])
    ctx = {
        x["metric_id"]: Decimal(x["value"])
        for x in rt.finance_context
        if x["kind"] == "calculation"
    }
    assert ctx["max_drawdown"] == page_max_dd
    assert ctx["drawdown"] == page_curr_dd
