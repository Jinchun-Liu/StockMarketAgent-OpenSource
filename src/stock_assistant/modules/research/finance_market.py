"""PIT price bars, weekly candles and risk series computed ahead of pagination."""

from __future__ import annotations

from bisect import bisect_left, bisect_right, insort
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, localcontext
from itertools import groupby, pairwise
from statistics import median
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
from stock_assistant.modules.research.finance_metrics import _periods, _Value, fiscal_span

_COLUMNS = ("open", "high", "low", "close", "volume")
_NEW_YORK = ZoneInfo("America/New_York")
_VALUATION = {
    "market_cap": ("总市值", "百万USD"),
    "pe_ttm": ("市盈率(PE-TTM)", "倍"),
    "ps_ttm": ("市销率(PS-TTM)", "倍"),
    "pe_percentile_5y": ("PE-TTM历史分位", "%"),
    "ps_percentile_5y": ("PS-TTM历史分位", "%"),
    "pe_median_5y": ("PE-TTM历史中位数", "倍"),
    "ps_median_5y": ("PS-TTM历史中位数", "倍"),
}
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
    # Include the expected sessions outside a truncated first/last trading week.
    first -= timedelta(days=first.weekday())
    last += timedelta(days=max(0, 4 - last.weekday()))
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
    facts: Sequence[Fact] = (),
) -> tuple[list[PriceBarV3], list[MetricSeriesV3], list[str]]:
    """One already-authorized source, with optional exchange calendar and raw split breaks."""
    if window not in (WindowV3.DAY, WindowV3.WEEK):
        raise ValueError("invalid market window")
    gaps: set[str] = set()
    if calendar is None and window == WindowV3.WEEK and subject.startswith(("XNAS:", "XNYS:")):
        calendar = _sessions(subject, timezone, bars)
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
        if facts and currency == "USD" and subject.startswith(("XNAS:", "XNYS:")):
            series.extend(valuations(subject, candles, window, traces, facts))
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
    us = currency == "USD" and subject.startswith(("XNAS:", "XNYS:"))
    averages = (20, 50, 60, 200) if us else (5, 20, 50, 60, 200)
    labels = {f"ma{n}": f"{n}期均线" for n in averages}
    leaves: dict[date, ChartDataPointV3] = {}
    metadata: dict[str, tuple[str, str, str, str]] = {}
    for name in (*labels, *_RISK):
        if name in labels:
            metadata[name] = (
                "moving_averages" if us else "market_ma",
                labels[name],
                currency,
                "overlay" if us else name,
            )
        elif not us:
            metadata[name] = ("market_risk", _RISK[name], "%", "value")
        elif name in {"drawdown", "volatility"}:
            metadata[name] = ("risk", _RISK[name], "%", "value")
        elif name != "log_return":
            metadata[name] = ("market_summary", _RISK[name], "%", "summary")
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
            leaves[day] = leaf(current, len(leaves))
            for n in averages:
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
        for name, (panel, label, unit, role) in metadata.items():
            if role == "summary" and day != candles[-1].day:
                continue
            item = values.get(name)
            inputs = item[1] if item else ()
            formula = f"{name}@1 {item[2]}" if item else ""
            # Only the endpoints travel on the overview page. Keep every ordered
            # close in the trace and reuse the same leaf across overlapping windows.
            compact = len(inputs) > 2 and (name in labels or name == "volatility")
            if compact:
                sequence = [leaves[f.end] for f in inputs]
                formula += " inputs=" + key(*(p.chart_point_id for p in sequence))
            result = point(
                traces,
                subject=subject,
                window=window,
                panel=panel,
                metric=name,
                label=label,
                unit=unit,
                period=day.isoformat(),
                role=role,
                value=display(item[0]) if item else None,
                facts=[inputs[0], inputs[-1]] if compact else inputs,
                formula=formula,
                reason="incomplete_week" if candle.incomplete else "insufficient_samples",
            )
            if compact and result.calculation_id:
                ref = result.calculation_id
                traces[ref] = Trace(traces[ref].formula, sequence)
                result = result.model_copy(update={"known_at": max(f.known_at for f in inputs)})
            series[name].append(result)
    if not any(p.value is not None for p in series["percentile"]):
        gaps.add("insufficient_samples percentile")
    results: list[MetricSeriesV3] = []
    for name, points in series.items():
        panel, label, unit, role = metadata[name]
        for i in range(0, len(points), 256):
            results.append(
                MetricSeriesV3(
                    schema_version="3.1",
                    subject_ref=subject,
                    window=window,
                    points=points[i : i + 256],
                    panel_id=panel,
                    metric_id=name,
                    label=label,
                    unit=unit,
                    plot="ma"
                    if name in labels
                    else "table"
                    if role == "summary"
                    else "area"
                    if name == "drawdown"
                    else "line",
                    role=role,
                )
            )
    return results


@dataclass(frozen=True, slots=True)
class Valuation:
    day: date
    amount: Decimal | None
    leaves: tuple[Fact, ...]
    formula: str
    reason: str = "source_unavailable"


def _financials(visible: list[Fact]) -> tuple[Fact | None, dict[str, _Value]]:
    """Select reported shares and contiguous trailing flows, never mixing taxonomies."""
    shares: list[Fact] = []
    flows: dict[str, list[Fact]] = defaultdict(list)
    for fact in visible:
        if fact.unit == "shares":
            shares.append(fact)
        else:
            flows[fact.basis].append(fact)
    share = None
    for metric in ("diluted_shares", "common_shares"):
        candidates = [f for f in shares if f.metric_id == metric]
        if not candidates:
            continue
        latest_share = max(candidates, key=lambda f: (f.end, f.start or date.min, f.known_at))
        # An evidence hash cannot decide between conflicting, equally current filings.
        if latest_share.value > 0 and all(
            f.value == latest_share.value
            for f in candidates
            if (f.start, f.end, f.known_at)
            == (latest_share.start, latest_share.end, latest_share.known_at)
        ):
            share = latest_share
            break
    periods = [
        (end, row)
        for group in flows.values()
        for (_, end), row in _periods(group, WindowV3.TTM, set()).items()
    ]
    latest: dict[str, _Value] = {}
    for _, row in sorted(periods, key=lambda pair: pair[0]):
        for name in ("net_income", "revenue"):
            if name in row:
                latest[name] = row[name]
    return share, latest


def _visible_inputs(subject: str, facts: Sequence[Fact]) -> list[tuple[datetime, Fact]]:
    ordered: list[tuple[datetime, Fact]] = []
    for f in facts:
        if f.subject_ref != subject:
            continue
        if f.metric_id in {"revenue", "net_income"}:
            if f.unit != "USD" or not f.start:
                continue
        elif f.metric_id in {"diluted_shares", "common_shares"}:
            if f.unit != "shares" or (f.start and not fiscal_span(f.start, f.end)):
                continue
        else:
            continue
        known = max(f.known_at, f.disclosed_at or f.known_at)
        ordered.append((max(known, _close(f.end, _NEW_YORK)), replace(f, known_at=known)))
    return sorted(ordered, key=lambda item: (item[0], item[1].evidence_id))


def _summaries(series: dict[str, list[Valuation]], last: date, prefix: str) -> None:
    # Feb 29 maps to Feb 28 in a non-leap comparison year.
    cutoff = last.replace(
        year=last.year - 5, day=28 if (last.month, last.day) == (2, 29) else last.day
    )
    sample: list[Decimal] = []
    inputs: list[Fact] = []
    previous: tuple[Fact, ...] = ()
    for item in series[f"{prefix}_ttm"]:
        if item.day < cutoff or item.amount is None or item.amount <= 0:
            continue
        sample.append(item.amount)
        inputs.append(item.leaves[0])
        # The first close of each new filing regime is followed by its complete
        # ordered SEC operands. Later closes reuse them until they change.
        if previous != item.leaves[1:]:
            previous = item.leaves[1:]
            inputs.extend(previous)
    rank = middle = None
    if sample:
        latest = sample[-1]
        sample.sort()
        rank = (
            Decimal(50) * (bisect_left(sample, latest) + bisect_right(sample, latest)) / len(sample)
        )
        middle = median(sample)
    for metric, value, stat in (
        ("percentile", rank, "100*(less+0.5*equal)/n vs latest valid"),
        ("median", middle, "median"),
    ):
        formula = (
            f"{prefix}_ttm@1 {stat} positive {cutoff}..{last} n={len(sample)};"
            " close*shares/TTM; reuse subsequent SEC leaves until changed;"
            " TTM=sum(4Q), Q=direct or adjacent YTD difference"
        )
        series[f"{prefix}_{metric}_5y"] = [
            Valuation(last, value, tuple(inputs), formula, "insufficient_samples")
        ]


def valuation_values(
    subject: str, candles: Sequence[PriceBarV3], facts: Sequence[Fact]
) -> dict[str, list[Valuation]]:
    """Unrounded USD multiples for both memo and chart, from the same closed bars."""
    if not candles:
        return {}
    entries = _visible_inputs(subject, facts)
    visible: list[Fact] = []
    share = None
    trailing: dict[str, _Value] = {}
    series: dict[str, list[Valuation]] = defaultdict(list)
    with localcontext(FINANCE_CONTEXT):
        for bar in candles:
            cutoff = _close(bar.day, _NEW_YORK)
            n = len(visible)
            while len(visible) < len(entries) and entries[len(visible)][0] <= cutoff:
                visible.append(entries[len(visible)][1])
            if n != len(visible):
                share, trailing = _financials(visible)
            close = _operand(subject, bar, "close", "USD")
            cap = close.value * share.value if share and share.value > 0 else None
            operands = (close, share) if share else (close,)
            series["market_cap"].append(
                Valuation(
                    bar.day,
                    cap / 1_000_000 if cap is not None else None,
                    operands,
                    "market_cap@1 close*shares/1000000",
                )
            )
            for metric, name in (("pe_ttm", "net_income"), ("ps_ttm", "revenue")):
                base = trailing.get(name)
                value = cap / base.amount if cap is not None and base and base.amount > 0 else None
                series[metric].append(
                    Valuation(
                        bar.day,
                        value,
                        operands + (base.leaves if base else ()),
                        f"{metric}@1 close*shares/{base.expression if base else name}",
                        "nonpositive_base" if base and base.amount <= 0 else "source_unavailable",
                    )
                )
        for prefix in ("pe", "ps"):
            _summaries(series, candles[-1].day, prefix)
    return series


def valuations(
    subject: str,
    candles: Sequence[PriceBarV3],
    window: WindowV3,
    traces: Traces,
    facts: Sequence[Fact],
) -> list[MetricSeriesV3]:
    results: list[MetricSeriesV3] = []
    for metric, values in valuation_values(subject, candles, facts).items():
        summary = metric.endswith("_5y")
        panel = "valuation_summary" if summary else "valuation"
        role = "summary" if summary else "value"
        label, unit = _VALUATION[metric]
        points: list[ChartDataPointV3] = []
        for v in values:
            p = point(
                traces,
                subject=subject,
                window=window,
                panel=panel,
                metric=metric,
                role=role,
                label=label,
                unit=unit,
                period=v.day.isoformat(),
                value=display(v.amount) if v.amount is not None else None,
                formula=v.formula,
                facts=v.leaves,
                reason=v.reason,
            )
            if summary and v.leaves:
                # The full distribution is paginated by the trace endpoint.
                p = p.model_copy(
                    update={
                        "evidence_ids": list(dict.fromkeys(f.evidence_id for f in v.leaves[-10:]))
                    }
                )
            points.append(p)
        for i in range(0, len(points), 256):
            results.append(
                MetricSeriesV3(
                    schema_version="3.1",
                    subject_ref=subject,
                    window=window,
                    panel_id=panel,
                    metric_id=metric,
                    label=label,
                    unit=unit,
                    plot="table" if summary else "line",
                    role=role,
                    points=points[i : i + 256],
                )
            )
    return results
