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
