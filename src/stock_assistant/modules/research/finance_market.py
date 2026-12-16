"""PIT price bars, weekly candles and risk series computed ahead of pagination."""

from __future__ import annotations

from bisect import bisect_left, bisect_right, insort
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, localcontext
from itertools import groupby, pairwise
from zoneinfo import ZoneInfo

from stock_assistant.contracts.finance_v3 import MetricSeriesV3, PriceBarV3, WindowV3
from stock_assistant.contracts.research_v3 import ChartDataPointV3
from stock_assistant.modules.research.finance_math import (
    FINANCE_CONTEXT,
    Fact,
    Trace,
    Traces,
    display,
    key,
    leaf,
    point,
)

_COLUMNS = ("open", "high", "low", "close", "volume")
_RISK = {
    "simple_return": "简单收益率",
    "log_return": "对数收益率",
    "volatility": "滚动年化波动率",
    "drawdown": "回撤",
    "max_drawdown": "最大回撤",
    "percentile": "收盘价历史分位",
}


def _close(day: date, zone: ZoneInfo) -> datetime:
    return datetime.combine(
        day, time(16 if zone.key == "America/New_York" else 15), zone
    ).astimezone(UTC)


def synthetic_bars(subject: str, as_of: datetime) -> list[PriceBarV3]:
    """Stable per-subject synthetic weekday calendar, with no moving-window reseeding."""
    zone = ZoneInfo("Asia/Shanghai")
    day = as_of.astimezone(zone).date()
    seed = int(key("synthetic-market.v1", subject)[:8], 16)
    bars: list[PriceBarV3] = []
    while len(bars) < 350:
        cutoff = _close(day, zone)
        if day.weekday() < 5 and cutoff <= as_of:
            cycle = (day.toordinal() + seed) % 121
            noise = int(key(seed, day)[:8], 16)
            close = Decimal(2800 + seed % 3500 + min(cycle, 121 - cycle) * 17 + noise % 81) / 100
            opening = close + Decimal(noise % 61 - 30) / 100
            evidence = "bar:" + key("synthetic-market.v1", subject, day)
            bars.append(
                PriceBarV3(
                    schema_version="3.1",
                    day=day,
                    open=opening,
                    high=max(opening, close) + Decimal("0.35"),
                    low=min(opening, close) - Decimal("0.25"),
                    close=close,
                    volume=Decimal(500000 + noise % 1000000),
                    known_at=cutoff,
                    calculation_id="bar.v1:" + key(evidence),
                    evidence_ids=[evidence],
                    event_ids=[],
                    incomplete=False,
                )
            )
        day -= timedelta(days=1)
    return list(reversed(bars))


def _operand(subject: str, bar: PriceBarV3, name: str, currency: str) -> Fact:
    return Fact(
        subject,
        name,
        getattr(bar, name),
        "股" if name == "volume" else currency,
        None,
        bar.day,
        bar.known_at,
        bar.evidence_ids[-1],
    )


def _candle(
    subject: str,
    days: list[PriceBarV3],
    currency: str,
    window: WindowV3,
    incomplete: bool,
    traces: Traces,
) -> PriceBarV3:
    evidence = list(dict.fromkeys(e for d in days for e in d.evidence_ids))
    events = list(dict.fromkeys(e for d in days for e in d.event_ids))
    identifier = "bar.v1:" + key(
        subject, currency, window, *(d.calculation_id for d in days), *evidence
    )
    result = PriceBarV3(
        schema_version="3.1",
        day=days[-1].day,
        open=days[0].open,
        high=max(d.high for d in days),
        low=min(d.low for d in days),
        close=days[-1].close,
        volume=sum((d.volume for d in days), Decimal(0)),
        known_at=max(d.known_at for d in days),
        calculation_id=identifier,
        evidence_ids=evidence,
        event_ids=events[:16],
        incomplete=incomplete,
    )
    operands = [_operand(subject, d, name, currency) for d in days for name in _COLUMNS]
    operation = "week.v1 first/max/min/last/sum" if window == WindowV3.WEEK else "identity.v1"
    values = ",".join(str(getattr(result, n)) for n in _COLUMNS)
    traces[identifier] = Trace(
        f"{operation} OHLCV | {subject} {result.day} {currency},股 → {values}",
        [leaf(f, i) for i, f in enumerate(operands)],
    )
    return result


def _timeline(
    subject: str,
    bars: list[PriceBarV3],
    window: WindowV3,
    traces: Traces,
    as_of: datetime,
    zone: ZoneInfo,
    currency: str,
    events: dict[str, datetime],
    calendar: set[date] | None,
    gaps: set[str],
) -> list[PriceBarV3]:
    daily = sorted(
        (b for b in bars if b.known_at <= as_of and _close(b.day, zone) <= as_of),
        key=lambda b: b.day,
    )
    if len({b.day for b in daily}) != len(daily):
        raise ValueError("duplicate trading day")
    if not daily:
        return []
    earliest = daily[0].day - timedelta(days=7)
    closes = [_close(d.day, zone) for d in daily]
    event_map: dict[date, list[str]] = defaultdict(list)
    for evidence_id, known in sorted(events.items()):
        if known.astimezone(zone).date() < earliest:
            continue
        i = bisect_left(closes, known)
        if i < len(daily) and known <= as_of:
            event_map[daily[i].day].append(evidence_id)
    daily = [
        b.model_copy(update={"event_ids": list(dict.fromkeys(b.event_ids + event_map[b.day]))[:16]})
        for b in daily
    ]
    if window == WindowV3.DAY:
        return [_candle(subject, [bar], currency, window, bar.incomplete, traces) for bar in daily]
    result: list[PriceBarV3] = []
    for _, week in groupby(daily, key=lambda d: d.day.isocalendar()[:2]):
        days = list(week)
        first = days[0].day
        monday = first - timedelta(days=first.weekday())
        expected = {monday + timedelta(days=i) for i in range(5)}
        if calendar is not None:
            expected &= calendar
        incomplete = any(d.incomplete for d in days) or {d.day for d in days} != expected
        if incomplete:
            gaps.add("incomplete_week")
        result.append(_candle(subject, days, currency, window, incomplete, traces))
    return result


def _volatility(samples: list[Fact], annual: int) -> Decimal:
    logs = [(b.value / a.value).ln() for a, b in pairwise(samples)]
    mean = sum(logs, Decimal(0)) / len(logs)
    variance = sum(((x - mean) ** 2 for x in logs), Decimal(0)) / (len(logs) - 1)
    return (variance * annual).sqrt() * 100


def _sessions(subject: str, timezone: str, bars: list[PriceBarV3]) -> set[date] | None:
    if not bars or subject.startswith("demo-"):
        return None
    exchange = {"XNAS": "XNYS", "XNYS": "XNYS", "XSHG": "XSHG", "XSHE": "XSHG"}.get(
        subject.partition(":")[0]
    ) or {"America/New_York": "XNYS", "Asia/Shanghai": "XSHG"}.get(timezone)
    if not exchange:
        return None
    import exchange_calendars

    calendar = exchange_calendars.get_calendar(exchange)
    first = min(b.day for b in bars)
    last = max(b.day for b in bars)
    if first < calendar.first_session.date() or last > calendar.last_session.date():
        return None
    return {session.date() for session in calendar.sessions_in_range(first, last)}


def _discontinuous(prev: date, day: date, window: WindowV3, calendar: set[date] | None) -> bool:
    if window == WindowV3.WEEK or calendar is None:
        return (day - prev).days > 10
    cursor = prev + timedelta(days=1)
    while cursor < day:
        if cursor in calendar:
            return True
        cursor += timedelta(days=1)
    return False


def market(
    subject: str,
    bars: list[PriceBarV3],
    window: WindowV3,
    traces: Traces,
    *,
    as_of: datetime,
    timezone: str = "Asia/Shanghai",
    currency: str = "CNY",
    events: dict[str, datetime] | None = None,
    calendar: set[date] | None = None,
    breaks: set[date] | None = None,
) -> tuple[list[PriceBarV3], list[MetricSeriesV3], list[str]]:
    """One already-authorized source, with optional exchange calendar and raw split breaks."""
    if window not in (WindowV3.DAY, WindowV3.WEEK):
        raise ValueError("invalid market window")
    gaps: set[str] = set()
    with localcontext(FINANCE_CONTEXT):
        candles = _timeline(
            subject,
            bars,
            window,
            traces,
            as_of,
            ZoneInfo(timezone),
            currency,
            events or {},
            calendar,
            gaps,
        )
        if not candles:
            return [], [], ["market_display_not_granted"]
        if window == WindowV3.DAY and calendar is None:
            calendar = _sessions(subject, timezone, candles)
        series = _indicators(
            subject, candles, window, traces, currency, calendar, breaks or set(), gaps
        )
        return candles, series, sorted(gaps)


def _indicators(
    subject: str,
    candles: list[PriceBarV3],
    window: WindowV3,
    traces: Traces,
    currency: str,
    calendar: set[date] | None,
    breaks: set[date],
    gaps: set[str],
) -> list[MetricSeriesV3]:
    annual = 252 if window == WindowV3.DAY else 52
    series: dict[str, list[ChartDataPointV3]] = defaultdict(list)
    history: list[Fact] = []
    distribution: list[Decimal] = []
    peak: Fact | None = None
    trough: Fact | None = None
    worst_peak: Fact | None = None
    recovery: Fact | None = None
    worst = Decimal(0)
    for candle in candles:
        day = candle.day
        current = _operand(subject, candle, "close", currency)
        if history and (
            _discontinuous(history[-1].end, day, window, calendar)
            or any(history[-1].end < d <= day for d in breaks)
        ):
            gaps.add("non_contiguous_trading_days")
            history.clear()
            distribution.clear()
            peak = trough = worst_peak = recovery = None
            worst = Decimal(0)
        values: dict[str, tuple[Decimal, Sequence[Fact], str]] = {}
        if not candle.incomplete:
            if history:
                ratio = current.value / history[-1].value
                values["simple_return"] = ((ratio - 1) * 100, [current, history[-1]], "(x/y-1)*100")
                values["log_return"] = (ratio.ln() * 100, [current, history[-1]], "ln(x/y)*100")
            history.append(current)
            for n in (5, 20, 60):
                if len(history) >= n:
                    sample = history[-n:]
                    mean = sum((f.value for f in sample), Decimal(0)) / n
                    values[f"ma{n}"] = (mean, sample, f"sum(close)/{n}")
            if len(history) >= 21:
                sample = history[-21:]
                values["volatility"] = (
                    _volatility(sample, annual),
                    sample,
                    f"std_sample(20 ln returns)*sqrt({annual})*100",
                )
            if peak is None or current.value > peak.value:
                peak = current
            drawdown = (current.value / peak.value - 1) * 100
            values["drawdown"] = (drawdown, [current, peak], "(close/peak-1)*100")
            if trough is None or drawdown < worst:
                worst, worst_peak, trough, recovery = drawdown, peak, current, None
            if (
                worst_peak
                and not recovery
                and current.value >= worst_peak.value
                and current.end > trough.end
            ):
                recovery = current
            if worst_peak:
                path = [worst_peak, trough] + ([recovery] if recovery else [])
                values["max_drawdown"] = (
                    worst,
                    path,
                    f"(trough/peak-1)*100 peak={worst_peak.end} trough={trough.end} "
                    f"recovery={recovery.end if recovery else 'null'}",
                )
            insort(distribution, current.value)
            if len(distribution) >= 50:
                left = bisect_left(distribution, current.value)
                right = bisect_right(distribution, current.value)
                rank = Decimal(50) * (left + right) / len(distribution)
                values["percentile"] = (
                    rank,
                    [history[0], current],
                    f"ordered close range {history[0].end}..{day} "
                    f"100*({left}+0.5*{right - left})/{len(distribution)}",
                )
        for name in ("ma5", "ma20", "ma60", *_RISK):
            ma = name.startswith("ma") and name[2:].isdigit()
            item = values.get(name)
            series[name].append(
                point(
                    traces,
                    subject=subject,
                    window=window,
                    panel="market_ma" if ma else "market_risk",
                    metric=name,
                    label=_RISK.get(name, name.upper()),
                    unit=currency if ma else "%",
                    period=day.isoformat(),
                    role=name if ma else "value",
                    value=display(item[0]) if item else None,
                    facts=item[1] if item else (),
                    formula=f"{name}@1 {item[2]}" if item else "",
                    reason="incomplete_week" if candle.incomplete else "insufficient_samples",
                )
            )
    if not any(p.value is not None for p in series["percentile"]):
        gaps.add("insufficient_samples percentile")
    results: list[MetricSeriesV3] = []
    for name, points in series.items():
        ma = name.startswith("ma") and name[2:].isdigit()
        for i in range(0, len(points), 256):
            results.append(
                MetricSeriesV3(
                    schema_version="3.1",
                    subject_ref=subject,
                    window=window,
                    points=points[i : i + 256],
                    panel_id="market_ma" if ma else "market_risk",
                    metric_id=name,
                    label=_RISK.get(name, name.upper()),
                    unit=currency if ma else "%",
                    plot="ma" if ma else "area" if name == "drawdown" else "line",
                    role=name if ma else "value",
                )
            )
    return results
