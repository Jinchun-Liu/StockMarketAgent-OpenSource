"""Build financial panels from comparable, issuer-specific fiscal periods."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, localcontext

from stock_assistant.contracts.finance_v3 import MetricSeriesV3, PlotV3, WindowV3
from stock_assistant.contracts.research_v3 import ChartDataPointV3
from stock_assistant.modules.research.finance_math import (
    FINANCE_CONTEXT,
    Fact,
    Traces,
    display,
    point,
)

_MILLION = Decimal(1_000_000)
_DAY = timedelta(days=1)
_LABELS = {
    "revenue": "营业收入",
    "gross_profit": "毛利润",
    "net_income": "净利润",
    "operating_income": "营业利润",
    "rd": "研发费用",
    "assets": "资产总额",
    "liabilities": "负债总额",
    "equity": "股东权益",
    "cash": "现金及现金等价物",
    "inventory": "存货",
    "receivables": "应收账款",
    "cfo": "经营现金流",
    "capex": "资本支出",
    "fcf": "简化自由现金流",
    "investing_cf": "投资现金流",
    "financing_cf": "筹资现金流",
    "gross_margin": "毛利率",
    "operating_margin": "营业利润率",
    "rd_ratio": "研发费用率",
    "net_margin": "净利率",
    "roe": "净资产收益率",
    "cash_conversion": "盈利现金转化率",
    "residual": "未解释差额",
    "depreciation": "折旧摊销",
    "noncash_adjustments": "其他非现金调整",
    "working_capital_change": "营运资金变动",
    "cost_of_revenue": "营业成本",
    "operating_expenses": "营业费用",
    "other_assets": "其他资产",
    "pe": "市盈率",
    "pb": "市净率",
}
_PANELS = {
    "income": ("revenue", "gross_profit", "net_income", "operating_income", "rd"),
    "balance": ("assets", "liabilities", "equity", "cash", "receivables", "inventory"),
    "cashflow": ("cfo", "capex", "fcf", "investing_cf", "financing_cf"),
    "profitability": (
        "gross_margin",
        "operating_margin",
        "net_margin",
        "rd_ratio",
        "roe",
        "cash_conversion",
    ),
}
_LABELS.update(
    {
        "financial_quality": "营收与盈利增长质量(同比较低值)",
        "margin_stability": "毛利率稳定性(同比绝对差)",
        "valuation_context": "估值数据完备度",
    }
)


@dataclass(frozen=True, slots=True)
class _Value:
    amount: Decimal
    leaves: tuple[Fact, ...]
    expression: str = "x"


type _Row = dict[str, _Value]
type _Periods = dict[tuple[date, date], _Row]


def fiscal_span(start: date, end: date) -> int:
    days = (end - start).days + 1
    return next((n for n in range(1, 5) if abs(days - 91 * n) <= 15), 0)


def _difference(a: _Value, b: _Value) -> _Value:
    return _Value(a.amount - b.amount, a.leaves + b.leaves, f"({a.expression}-{b.expression})")


def _pct(a: _Value, b: _Value, *, growth: bool = False) -> _Value | None:
    if b.amount <= 0:
        return None
    return _Value(
        (a.amount / b.amount - int(growth)) * 100,
        a.leaves + b.leaves,
        f"({a.expression}/{b.expression}-{int(growth)})*100",
    )


def _derive_liabilities(row: _Row) -> None:
    if "liabilities" in row:
        return
    for left, right in (("liabilities_current", "liabilities_noncurrent"), ("assets", "equity")):
        if left not in row or right not in row:
            continue
        a, b = row[left], row[right]
        if a.leaves[0].document_key != b.leaves[0].document_key:
            continue
        row["liabilities"] = (
            _difference(a, b)
            if left == "assets"
            else _Value(a.amount + b.amount, a.leaves + b.leaves, "(x+x)")
        )
        return


_NON_ADDITIVE = {"diluted_shares", "eps_diluted"}


def _quarters(raw: _Periods, gaps: set[str]) -> _Periods:
    # Adjacent cumulative values must share the metric and fiscal start. A 10-K
    # supplies span four, so the same rule covers FY - 9M as well as Q2 and Q3.
    quarters: _Periods = {k: v.copy() for k, v in raw.items() if fiscal_span(*k) == 1}
    cumulative: dict[tuple[date, str, int], tuple[date, _Value]] = {}
    for (start, end), row in sorted(raw.items()):
        length = fiscal_span(start, end)
        for name, current in row.items():
            if name in _NON_ADDITIVE:
                continue
            cumulative[start, name, length] = end, current
            previous = cumulative.get((start, name, length - 1))
            if not previous:
                continue
            prev, prior = previous
            if fiscal_span(prev + _DAY, end) != 1:
                continue
            if current.leaves[0].corrected != prior.leaves[0].corrected:
                gaps.add("period_mismatch")
                continue
            quarter = quarters.setdefault((prev + _DAY, end), {})
            quarter.setdefault(name, _difference(current, prior))
    return quarters


def _periods(items: list[Fact], window: WindowV3, gaps: set[str]) -> _Periods:
    raw: _Periods = defaultdict(dict)
    balances: dict[date, _Row] = defaultdict(dict)
    conflicts: set[tuple[date | None, date, str]] = set()
    for fact in sorted(items, key=lambda f: (f.known_at, f.evidence_id)):
        if fact.start is not None and not fiscal_span(fact.start, fact.end):
            continue
        row = balances[fact.end] if fact.start is None else raw[fact.start, fact.end]
        coord = (fact.start, fact.end, fact.metric_id)
        old = row.get(fact.metric_id)
        if old and old.leaves[0].known_at == fact.known_at and old.amount != fact.value:
            conflicts.add(coord)
        elif not old or old.leaves[0].known_at < fact.known_at:
            conflicts.discard(coord)
        row[fact.metric_id] = _Value(fact.value, (fact,))
    for start, end, name in conflicts:
        (balances[end] if start is None else raw[start, end]).pop(name)
        gaps.add("revision_conflict")
    for end, balance in balances.items():
        if (None, end, "liabilities") not in conflicts:
            _derive_liabilities(balance)
    quarters = _quarters(raw, gaps)
    if window == WindowV3.TTM:
        result: _Periods = {}
        ending = {end: start for start, end in quarters}
        latest = max(ending, default=None)
        for start, end in quarters:
            first = start
            chain = [quarters[start, end]]
            while len(chain) < 4 and first - _DAY in ending:
                previous = first - _DAY
                first = ending[previous]
                chain.insert(0, quarters[first, previous])
            if len(chain) != 4 or fiscal_span(first, end) != 4:
                if end == latest:
                    gaps.add("insufficient_quarters")
                continue
            values: _Row = {}
            for name in set.intersection(*(set(q) for q in chain)) - _NON_ADDITIVE:
                parts = [q[name] for q in chain]
                values[name] = _Value(
                    sum((part.amount for part in parts), Decimal(0)),
                    tuple(f for part in parts for f in part.leaves),
                    "(" + "+".join(part.expression for part in parts) + ")",
                )
            result[first, end] = values
    elif window == WindowV3.QUARTER:
        result = quarters
    elif window == WindowV3.YTD:
        starts = {s for s, e in raw if fiscal_span(s, e) > 1}
        starts.update(e + _DAY for s, e in raw if fiscal_span(s, e) == 4)
        result = {k: v for k, v in raw.items() if k[0] in starts and fiscal_span(*k) < 4}
    else:
        result = {k: v for k, v in raw.items() if fiscal_span(*k) == 4}
    for (start, end), row in result.items():
        row.update(balances.get(end, {}))
        if "gross_profit" not in row and "revenue" in row and "cost_of_revenue" in row:
            row["gross_profit"] = _difference(row["revenue"], row["cost_of_revenue"])
        if "capex" in row and row["capex"].amount < 0:
            del row["capex"]
            gaps.add("capex_sign_unverified")
        if "cfo" in row and "capex" in row:
            row["fcf"] = _difference(row["cfo"], row["capex"])
        for name, n, d in (
            ("gross_margin", "gross_profit", "revenue"),
            ("operating_margin", "operating_income", "revenue"),
            ("rd_ratio", "rd", "revenue"),
            ("net_margin", "net_income", "revenue"),
            ("cash_conversion", "cfo", "net_income"),
        ):
            if n in row and d in row and (ratio := _pct(row[n], row[d])):
                row[name] = ratio
        opening = balances.get(start - _DAY, {}).get("equity")
        closing = row.get("equity")
        if opening and closing and min(opening.amount, closing.amount) > 0 and "net_income" in row:
            average = _Value(
                (opening.amount + closing.amount) / 2, opening.leaves + closing.leaves, "((x+x)/2)"
            )
            if roe := _pct(row["net_income"], average):
                row["roe"] = roe
    return result


@dataclass(slots=True)
class _Builder:
    subject: str
    window: WindowV3
    currency: str
    traces: Traces
    points: dict[tuple[str, str, str, str, PlotV3], list[ChartDataPointV3]]

    def emit(
        self,
        period: str,
        panel: str,
        name: str,
        item: _Value | None,
        *,
        role: str = "value",
        plot: PlotV3 = "bar",
        unit: str | None = None,
        reason: str = "source_unavailable",
    ) -> None:
        if unit is None:
            unit = f"百万{self.currency}"
            if item:
                item = _Value(item.amount / _MILLION, item.leaves, f"{item.expression}/1000000")
        p = point(
            self.traces,
            subject=self.subject,
            window=self.window,
            panel=panel,
            metric=name,
            label=_LABELS[name],
            unit=unit,
            period=period,
            role=role,
            value=display(item.amount) if item else None,
            facts=item.leaves if item else (),
            formula=f"{name}.{role}@1 " + (item.expression if item else ""),
            reason=reason,
        )
        # Once one period is non-additive, keep the full series in a table.
        if plot == "table" and (panel, name, unit, role, "treemap") in self.points:
            self.points[panel, name, unit, role, plot] = self.points.pop(
                (panel, name, unit, role, "treemap")
            )
        if (panel, name, unit, role, "table") in self.points:
            plot = "table"
        self.points.setdefault((panel, name, unit, role, plot), []).append(p)

    def series(self) -> list[MetricSeriesV3]:
        return [
            MetricSeriesV3(
                schema_version="3.1",
                panel_id=panel,
                subject_ref=self.subject,
                metric_id=name,
                label=_LABELS[name],
                unit=unit,
                window=self.window,
                plot=plot,
                role=role,
                points=points[i : i + 256],
            )
            for (panel, name, unit, role, plot), points in self.points.items()
            for i in range(0, len(points), 256)
        ]

    def financials(
        self, period: str, row: _Row, prior: _Row, previous: _Row, gaps: set[str], *, latest: bool
    ) -> None:
        for panel, names in _PANELS.items():
            ratios = panel == "profitability"
            for name in names:
                item = row.get(name)
                if latest and item is None:
                    gaps.add(f"source_unavailable {name}")
                self.emit(
                    period,
                    panel,
                    name,
                    item,
                    plot="line" if ratios else "bar",
                    unit="%" if ratios else None,
                )
                if not item:
                    continue
                for role, baseline in (("yoy", prior), ("qoq", previous)):
                    if name not in baseline or (ratios and role == "qoq"):
                        continue
                    before = baseline[name]
                    change = (
                        _difference(item, before) if ratios else _pct(item, before, growth=True)
                    )
                    self.emit(
                        period,
                        panel,
                        name,
                        change,
                        role="delta_pp" if ratios else role,
                        plot="line",
                        unit="pp" if ratios else "%",
                        reason="nonpositive_base",
                    )
                    if not change:
                        self.emit(
                            period,
                            panel,
                            name,
                            _difference(item, before),
                            role=f"{role}_delta",
                            plot="table",
                        )
        if "net_income" in row and "cfo" in row:
            self.emit(
                period,
                "profit_to_cash",
                "net_income",
                row["net_income"],
                role="start",
                plot="waterfall",
            )
            residual = _difference(row["cfo"], row["net_income"])
            for name in ("depreciation", "noncash_adjustments", "working_capital_change"):
                if name in row:
                    residual = _difference(residual, row[name])
                    self.emit(
                        period,
                        "profit_to_cash",
                        name,
                        row[name],
                        role="contribution",
                        plot="waterfall",
                    )
            self.emit(
                period, "profit_to_cash", "residual", residual, role="residual", plot="waterfall"
            )
            self.emit(period, "profit_to_cash", "cfo", row["cfo"], role="end", plot="waterfall")
        if "assets" in row:
            composition = {k: row[k] for k in ("cash", "receivables") if k in row}
            if composition:
                residual = row["assets"]
                for item in composition.values():
                    residual = _difference(residual, item)
                composition["other_assets"] = residual
                for name, item in composition.items():
                    self.emit(
                        period,
                        "balance_mix",
                        name,
                        item,
                        plot="treemap"
                        if min(v.amount for v in composition.values()) >= 0
                        else "table",
                    )
        for name in ("cost_of_revenue", "operating_expenses"):
            if name in row:
                self.emit(period, "expense_mix", name, row[name], plot="table")
        if "liabilities" in row and "equity" in row:
            for name in ("liabilities", "equity"):
                self.emit(period, "balance_mix", name, row[name], plot="table")
        gaps.add("source_unavailable revenue_mix")

    def peer(self, period: str, row: _Row, prior: _Row, scatter: bool) -> None:
        for name in (
            "revenue",
            "net_income",
            "gross_margin",
            "net_margin",
            "cash_conversion",
            "roe",
        ):
            self.emit(
                period,
                "peer_metrics",
                name,
                row.get(name),
                unit="%" if name in _PANELS["profitability"] else None,
            )
        growth = (
            _pct(row["revenue"], prior["revenue"], growth=True)
            if "revenue" in row and "revenue" in prior
            else None
        )
        self.emit(period, "peer_metrics", "revenue", growth, role="yoy", unit="%")
        if scatter and growth and "net_margin" in row:
            self.emit(
                period, "peer_growth_margin", "revenue", growth, role="x", unit="%", plot="scatter"
            )
            self.emit(
                period,
                "peer_growth_margin",
                "net_margin",
                row["net_margin"],
                role="y",
                unit="%",
                plot="scatter",
            )
        # Same observable dimensions as the report, with each period's own evidence.
        profit_growth = (
            _pct(row["net_income"], prior["net_income"], growth=True)
            if "net_income" in row and "net_income" in prior
            else None
        )
        quality = None
        if growth and profit_growth:
            quality = _Value(
                min(growth.amount, profit_growth.amount),
                growth.leaves + profit_growth.leaves,
                f"min({growth.expression},{profit_growth.expression})",
            )
        stability = None
        if "gross_margin" in row and "gross_margin" in prior:
            delta = _difference(row["gross_margin"], prior["gross_margin"])
            stability = _Value(abs(delta.amount), delta.leaves, f"abs({delta.expression})")
        for name, item, unit, reason in (
            ("financial_quality", quality, "%", "缺少同口径营收或净利润正基期"),
            ("margin_stability", stability, "pp", "缺少两期可比毛利率"),
            ("cash_conversion", row.get("cash_conversion"), "%", "缺少同期经营现金流或正净利润"),
            ("valuation_context", None, "分", "valuation_inputs_unavailable"),
        ):
            self.emit(period, "peer_quality", name, item, unit=unit, reason=reason)


def prior_period(
    periods: Iterable[tuple[date, date]], begin: date, end: date
) -> tuple[date, date] | None:
    return next(
        (
            (s, e)
            for s, e in periods
            if fiscal_span(s, e) == fiscal_span(begin, end)
            and 350 <= (begin - s).days <= 378
            and 350 <= (end - e).days <= 378
            and abs(((end - begin) - (e - s)).days) <= 8
        ),
        None,
    )


def _prior(periods: _Periods, begin: date, end: date) -> _Row:
    previous = prior_period(periods, begin, end)
    return periods[previous] if previous else {}


def _comparable(periods: _Periods, start: date, end: date) -> bool:
    for (s, e), row in periods.items():
        if (
            abs((s - start).days) > 45
            or abs((e - end).days) > 45
            or abs(((e - s) - (end - start)).days) > 8
        ):
            continue
        prior = _prior(periods, s, e)
        if "net_margin" in row and "revenue" in prior and prior["revenue"].amount > 0:
            return True
    return False


def fundamentals(
    facts: list[Fact], subjects: list[str], window: WindowV3, traces: Traces, *, peers: bool = False
) -> tuple[list[MetricSeriesV3], list[str]]:
    """Calculate before pagination. Callers supply PIT-filtered observations only."""
    if window not in (WindowV3.FY, WindowV3.QUARTER, WindowV3.YTD, WindowV3.TTM):
        raise ValueError("invalid financial window")
    if not 1 <= len(subjects) <= 3:
        raise ValueError("expected one to three subjects")
    with localcontext(FINANCE_CONTEXT):
        return _build(facts, subjects, window, traces, peers)


def _build(
    facts: list[Fact], subjects: list[str], window: WindowV3, traces: Traces, peers: bool
) -> tuple[list[MetricSeriesV3], list[str]]:
    gaps: set[str] = set()
    results: list[MetricSeriesV3] = []
    grouped: dict[tuple[str, str, str], list[Fact]] = defaultdict(list)
    for fact in facts:
        if fact.subject_ref in subjects and len(fact.unit) == 3 and fact.unit.isupper():
            grouped[fact.subject_ref, fact.unit, fact.basis].append(fact)
    data = {key: _periods(values, window, gaps) for key, values in grouped.items()}
    for subject in subjects:
        groups = [k for k in data if k[0] == subject and data[k]]
        if len(groups) != 1:
            gaps.add(f"period_mismatch {subject}" if groups else f"source_unavailable {subject}")
            continue
        _, currency, basis = groups[0]
        periods = data[groups[0]]
        builder = _Builder(subject, window, currency, traces, {})
        sorted_periods = sorted(periods)
        for start, end in sorted_periods:
            row = periods[start, end]
            period = f"{start}/{end}"
            prior = _prior(periods, start, end)
            if peers:
                market = (
                    "US" if subject.startswith(("XNAS:", "XNYS:")) else subject.partition(":")[0]
                )
                scatter = any(
                    other != subject
                    and coin == currency
                    and kind == basis
                    and ("US" if other.startswith(("XNAS:", "XNYS:")) else other.partition(":")[0])
                    == market
                    and _comparable(others, start, end)
                    for (other, coin, kind), others in data.items()
                )
                if not scatter and len(subjects) > 1:
                    gaps.add("period_mismatch")
                builder.peer(period, row, prior, scatter)
            else:
                previous = (
                    next((r for (_, e), r in periods.items() if e + _DAY == start), {})
                    if window == WindowV3.QUARTER
                    else {}
                )
                builder.financials(
                    period, row, prior, previous, gaps, latest=(start, end) == sorted_periods[-1]
                )
            for name in ("pe", "pb"):
                builder.emit(
                    period,
                    "valuation",
                    name,
                    None,
                    plot="table",
                    unit="倍",
                    reason="valuation_inputs_unavailable",
                )
            gaps.add("valuation_inputs_unavailable")
        results.extend(builder.series())
    return results, sorted(gaps)
