"""Acceptance of fiscal alignment, market windows and ordered audit values."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from stock_assistant.contracts.finance_v3 import MetricSeriesV3, WindowV3
from stock_assistant.contracts.research_v3 import ChartDataPointV3
from stock_assistant.modules.research.finance_market import market, synthetic_bars
from stock_assistant.modules.research.finance_math import Fact, Traces
from stock_assistant.modules.research.finance_metrics import fundamentals

_NOW = datetime(2026, 12, 16, 12, tzinfo=UTC)
_SUBJECT = "XNAS:NVDA"


def _fact(name: str, start: str | None, end: str, amount: int, subject: str = _SUBJECT) -> Fact:
    return Fact(
        subject,
        name,
        Decimal(amount) * 1_000_000,
        "USD",
        date.fromisoformat(start) if start else None,
        date.fromisoformat(end),
        _NOW,
        f"sec:{subject}:{name}:{end}:{start}",
    )


def _series(series: list[MetricSeriesV3], name: str, role: str = "value") -> list[ChartDataPointV3]:
    return [p for s in series if s.metric_id == name and s.role == role for p in s.points]


def test_non_calendar_fiscal_year_disjoint_quarters_and_ttm() -> None:
    start = "2024-01-29"
    facts = [
        _fact("revenue", start, end, amount)
        for end, amount in (
            ("2024-04-28", 10),
            ("2024-07-28", 25),
            ("2024-10-27", 50),
            ("2025-01-26", 80),
        )
    ]
    facts.append(_fact("revenue", "2024-04-29", "2024-07-28", 15))
    traces: Traces = {}
    quarters, _ = fundamentals(facts, [_SUBJECT], WindowV3.QUARTER, traces)
    values = _series(quarters, "revenue")
    assert [p.value for p in values] == [10, 15, 25, 30]
    assert len(values[1].evidence_ids) == 1
    assert len(values[-1].evidence_ids) == 2
    assert _series(quarters, "revenue", "qoq")[-1].value == 20
    trailing, _ = fundamentals(facts, [_SUBJECT], WindowV3.TTM, traces)
    assert _series(trailing, "revenue")[0].value == 80
    cumulative, _ = fundamentals(facts, [_SUBJECT], WindowV3.YTD, traces)
    assert [p.value for p in _series(cumulative, "revenue")] == [10, 25, 50]


def test_cash_bridge_roe_and_zero_distinct_from_missing() -> None:
    start, end = "2024-01-29", "2025-01-26"
    facts = [
        _fact(name, start, end, amount)
        for name, amount in (
            ("revenue", 50),
            ("cost_of_revenue", 50),
            ("net_income", 5),
            ("cfo", 8),
            ("depreciation", 1),
            ("capex", 4),
        )
    ]
    facts.extend([_fact("equity", None, "2024-01-28", 40), _fact("equity", None, end, 60)])
    traces: Traces = {}
    result, _ = fundamentals(facts, [_SUBJECT], WindowV3.FY, traces)
    assert _series(result, "roe")[0].value == 10
    assert _series(result, "cash_conversion")[0].value == 160
    assert _series(result, "gross_margin")[0].value == 0
    assert _series(result, "fcf")[0].value == 4
    assert _series(result, "assets")[0].value is None
    residual = _series(result, "residual", "residual")[0]
    assert residual.value == 2 and residual.calculation_id
    assert [x.value for x in traces[residual.calculation_id].inputs] == [8000000, 5000000, 1000000]


def test_peer_scatter_requires_two_comparable_periods() -> None:
    items = []
    subjects = [_SUBJECT, "XNAS:AMD"]
    for subject in subjects:
        items.extend(
            [
                _fact("revenue", "2023-01-01", "2023-12-31", 100, subject),
                _fact("revenue", "2024-01-01", "2024-12-31", 120, subject),
                _fact("net_income", "2024-01-01", "2024-12-31", 0, subject),
            ]
        )
    pages, _ = fundamentals(items, subjects, WindowV3.FY, {}, peers=True)
    assert [p.value for p in _series(pages, "revenue", "x")] == [20, 20]
    assert [p.value for p in _series(pages, "net_margin", "y")] == [0, 0]
    assert all(p.value is None for p in _series(pages, "financial_quality"))
    single, _ = fundamentals(items, subjects[:1], WindowV3.FY, {}, peers=True)
    assert not _series(single, "revenue", "x")


def test_synthetic_bars_roll_across_page_and_align_after_close() -> None:
    bars = synthetic_bars("demo", _NOW)
    assert len(bars) >= 320
    assert bars == synthetic_bars("demo", _NOW)
    traces: Traces = {}
    daily, series, _ = market(
        "demo",
        bars,
        WindowV3.DAY,
        traces,
        as_of=_NOW,
        events={"event": bars[1].known_at + timedelta(seconds=1)},
    )
    assert daily[2].event_ids == ["event"]
    assert daily[1].event_ids == []
    ma = _series(series, "ma60", "ma60")
    assert ma[58].value is None
    assert ma[256].value == (sum((b.close for b in daily[197:257]), Decimal(0)) / 60).quantize(
        Decimal("0.01")
    )
    assert ma[256].calculation_id and len(traces[ma[256].calculation_id].inputs) == 60
    volatility = _series(series, "volatility")
    assert volatility[19].value is None and volatility[20].value is not None
    percentile = _series(series, "percentile")
    assert percentile[48].value is None and percentile[49].value is not None
    assert min(p.value for p in _series(series, "max_drawdown") if p.value is not None) < 0
    weekly, weekly_series, gaps = market("demo", bars, WindowV3.WEEK, {}, as_of=_NOW)
    assert weekly[-1].incomplete and "incomplete_week" in gaps
    assert _series(weekly_series, "ma5", "ma5")[-1].value is None
    assert weekly[-1].volume == sum(b.volume for b in daily[-3:])
    assert weekly[-1].close == daily[-1].close


def test_sec_companyfacts_actual_fiscal_spans_and_issuer_aliases():
    from stock_assistant.platform.sources.sec_edgar import parse_companyfacts, resolve_issuer

    issuer = resolve_issuer("英伟达", _NOW)
    assert issuer and issuer == resolve_issuer("NVDA", _NOW) == resolve_issuer("NVIDIA", _NOW)
    index = {}
    items = []
    for n, (end, value) in enumerate(
        [("2024-04-28", 10), ("2024-07-28", 25), ("2024-10-27", 50), ("2025-01-26", 80)]
    ):
        acc = f"0001045810-25-00000{n}"
        form = "10-K" if n == 3 else "10-Q"
        index[acc] = dict(form=form, filingDate="2025-02-20", primaryDocument="report.htm")
        items.append(
            dict(start="2024-01-29", end=end, form=form, accn=acc, val=value * 1000000, fy=2030)
        )
    items.extend([dict(items[0], segment="regional"), dict(items[1], filed="2030-01-01")])
    payload = {"cik": issuer.cik, "facts": {"us-gaap": {"Revenues": {"units": {"USD": items}}}}}
    facts = parse_companyfacts(issuer, index, payload, _NOW)
    assert len(facts) == 4 and all(x.evidence_id.startswith("sec:") for x in facts)
    quarters, _ = fundamentals(facts, [_SUBJECT], WindowV3.QUARTER, {})
    assert [p.value for p in _series(quarters, "revenue")] == [10, 15, 25, 30]


def test_lab_statistics_and_ohlcv_validate_rows():
    from uuid import uuid4

    import pytest

    from stock_assistant.contracts import finance_v3 as f
    from stock_assistant.contracts import research_v3 as v
    from stock_assistant.modules.research.finance_lab import analyze, invalid

    material = v.UserMaterialV3(
        schema_version="3.0",
        material_id=uuid4(),
        kind="csv",
        display_name="daily.csv",
        size_bytes=128,
        status="ready",
        skipped_ranges=[],
        low_confidence_cells=[],
        expires_at=_NOW + timedelta(days=1),
    )
    roles = ["date", "open", "high", "low", "close", "volume"]
    body = f.LabPreviewV3.model_validate(
        dict(
            schema_version="3.1",
            mode="confirm",
            table_id="daily",
            subject_ref=_SUBJECT,
            currency="USD",
            timezone="UTC",
            date_format="iso",
            adjustment="raw",
            columns=[
                dict(
                    schema_version="3.1",
                    column_id=cid,
                    label=role,
                    role=role,
                    unit="USD",
                    multiplier="1",
                )
                for cid, role in zip("ABCDEF", roles, strict=True)
            ],
        )
    )
    text = (
        "daily!A1\t"
        + "\t".join(roles)
        + "\ndaily!A2\t2024-01-02\t10\t12\t8\t10\t100\ndaily!A3\t2025-01-02\t12\t15\t10\t14\t120"
    )
    result = analyze(material, text, body, _NOW, uuid4(), {})[0]
    assert result.market and [x.close for x in result.market.bars] == [10, 14]
    stats = next(s for s in result.stats if s.column_id == "E")
    assert tuple(x.series for x in stats.items) == f.STAT_KEYS
    assert [x.value for x in stats.items if x.series != "sample_std"] == [2, 0, 12, 12, 10, 14, 40]
    assert stats.items[4].value.quantize(Decimal("0.01")) == Decimal("2.83")
    assert all(s.evidence_id.startswith("mat:") for s in result.sources)
    with pytest.raises(type(invalid("test"))):
        analyze(material, text.replace("2025-01-02", "2024-01-02"), body, _NOW, uuid4(), {})


def test_sec_capex_priority_and_overview_axes():
    from stock_assistant.modules.research.finance_pages import overview
    from stock_assistant.platform.sources import sec_edgar as sec

    issuer = sec.resolve_issuer("NVDA", _NOW)
    assert issuer and sec.PARSER == "sec.v3"
    acc = "0001045810-25-000003"
    index = {acc: dict(form="10-K", filingDate="2025-02-20", primaryDocument="report.htm")}
    tags = [
        "PaymentsToAcquirePropertyPlantAndEquipmentAndIntangibleAssets",
        "PaymentsToAcquireProductiveAssets",
    ]
    for offset in (0, 1):
        concepts = {
            tag: {
                "units": {
                    "USD": [
                        dict(
                            start="2024-01-01",
                            end="2024-12-31",
                            form="10-K",
                            accn=acc,
                            val=(i + 1) * 1000000,
                        )
                    ]
                }
            }
            for i, tag in enumerate(tags)
            if i >= offset
        }
        facts = sec.parse_companyfacts(
            issuer, index, {"cik": issuer.cik, "facts": {"us-gaap": concepts}}, _NOW
        )
        assert [f.value for f in facts] == [(offset + 1) * 1000000]
        facts.extend(
            _fact(name, f"{year}-01-01", f"{year}-12-31", value)
            for year in (2023, 2024)
            for name, value in (
                ("revenue", 100),
                ("net_income", 10),
                ("cfo", 15),
                ("gross_profit", 60),
            )
        )
        metrics, _ = fundamentals(facts, [_SUBJECT], WindowV3.FY, {})
        charts = [s for s in overview(metrics) if s.plot != "spark"]
        assert _series(charts, "fcf")[-1].value == 14 - offset
        assert {s.unit for s in charts if s.panel_id == "overview_scale"} == {"百万USD", "%"}
        assert {s.unit for s in charts if s.panel_id == "overview_profitability"} == {"%", "pp"}
        assert {s.metric_id for s in charts if s.role == "yoy"} == {"revenue", "net_income"}
        traces: Traces = {}
        peers, _ = fundamentals(facts, [_SUBJECT], WindowV3.FY, traces, peers=True)
        scores = {s.metric_id: s.points[-1] for s in peers if s.panel_id == "peer_quality"}
        assert scores["financial_quality"].value == scores["margin_stability"].value == 0
        assert scores["cash_conversion"].value == 150
        assert len(traces[scores["financial_quality"].calculation_id].inputs) == 4
        assert scores["valuation_context"].value is None


def test_exchange_holidays_keep_history_but_missing_session_resets():
    import exchange_calendars

    from stock_assistant.modules.research.finance_market import _discontinuous

    bars = synthetic_bars("demo", _NOW)
    for subject, exchange in (("XNAS:NVDA", "XNYS"), ("XSHE:000001", "XSHG")):
        sessions = exchange_calendars.get_calendar(exchange)
        daily = [bar for bar in bars if sessions.is_session(bar.day)][-100:]
        _, series, gaps = market(subject, daily, WindowV3.DAY, {}, as_of=_NOW)
        assert "non_contiguous_trading_days" not in gaps
        assert _series(series, "ma60", "ma60")[59].value is not None
        assert _series(series, "percentile")[49].value is not None
        _, broken, gaps = market(subject, daily[:-2] + daily[-1:], WindowV3.DAY, {}, as_of=_NOW)
        assert "non_contiguous_trading_days" in gaps
        assert _series(broken, "ma60", "ma60")[-1].value is None
    start = date(2026, 1, 1)
    assert not _discontinuous(start, start + timedelta(days=10), WindowV3.DAY, None)
    assert _discontinuous(start, start + timedelta(days=11), WindowV3.DAY, None)
