"""Project sealed official facts and attributed web leads into the shared runtime."""

from __future__ import annotations

import json
from calendar import monthrange
from collections import defaultdict
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from decimal import Decimal, localcontext
from fractions import Fraction
from itertools import pairwise
from typing import Literal
from zoneinfo import ZoneInfo

from stock_assistant.contracts import research_v3 as v
from stock_assistant.contracts.finance_v3 import PriceBarV3, WindowV3
from stock_assistant.modules.research.finance_market import (
    _close,
    _discontinuous,
    _sessions,
    valuation_values,
)
from stock_assistant.modules.research.finance_math import (
    FINANCE_CONTEXT,
    Fact,
    SplitEvent,
    display,
    key,
)
from stock_assistant.modules.research.finance_metrics import _periods, fiscal_span, prior_period
from stock_assistant.modules.research.v3_directive import topics
from stock_assistant.modules.research.v3_evidence import resolve_leaves
from stock_assistant.modules.research.v3_harness_runtime import Runtime

_LABELS = {
    "revenue": "营业收入",
    "gross_profit": "毛利",
    "net_income": "净利润",
    "cfo": "经营现金流",
    "operating_income": "营业利润",
    "assets": "资产总额",
    "equity": "股东权益",
    "liabilities": "负债总额",
    "receivables": "应收账款",
    "cash": "现金及现金等价物",
    "capex": "资本支出",
    "cost_of_revenue": "营业成本",
    "inventory": "存货",
    "rd": "研发费用",
    "sga": "销售及管理费用",
    "liabilities_current": "流动负债",
    "liabilities_noncurrent": "非流动负债",
    "diluted_shares": "摊薄加权平均股数",
    "common_shares": "普通股股数",
}
_DAY = timedelta(days=1)
_MILLION = Decimal(1_000_000)
_UNITS = {"USD": "百万美元", "shares": "百万股"}
type _Group = dict[str, str]
type _Periods = dict[tuple[date, date], _Group]


def finance_evidence(facts: list[Fact], as_of: datetime) -> list[v.EvidenceDrilldownV3]:
    """Bound report context independently of the full historical analysis dataset."""
    rows: list[v.EvidenceDrilldownV3] = []
    groups: dict[tuple[str, str, str, str], list[Fact]] = defaultdict(list)
    for f in facts:
        disclosed = f.disclosed_at or f.known_at
        if (
            max(disclosed, f.known_at) > as_of
            or f.end > as_of.date()
            or not f.evidence_id.startswith("sec:")
            or f.metric_id not in _LABELS
        ):
            continue
        span = fiscal_span(f.start, f.end) if f.start else 0
        if f.start and not span:
            continue
        kind = {0: "balance", 1: "Q", 2: "YTD", 3: "YTD", 4: "FY"}[span]
        groups[f.subject_ref, f.basis, f.unit, kind].append(f)
    selected: list[Fact] = []
    for group in groups.values():
        periods = sorted(
            {(f.start or f.end, f.end) for f in group}, key=lambda p: (p[1], p[0]), reverse=True
        )
        limit = 16 if group[0].start and fiscal_span(group[0].start, group[0].end) < 4 else 8
        included = set(periods[:limit])
        latest: dict[tuple[str, date | None, date], Fact] = {}
        conflicts = set()
        for f in sorted(group, key=lambda x: (x.known_at, x.evidence_id)):
            if (f.start or f.end, f.end) not in included:
                continue
            coord = f.metric_id, f.start, f.end
            old = latest.get(coord)
            if old and old.known_at == f.known_at:
                if old.value != f.value:
                    conflicts.add(coord)
            else:
                conflicts.discard(coord)
            latest[coord] = f
        selected.extend(f for k, f in latest.items() if k not in conflicts)
    for f in sorted(selected, key=lambda f: (f.end, f.start or f.end, f.known_at), reverse=True):
        disclosed = f.disclosed_at or f.known_at
        period = f"{f.start}至{f.end}" if f.start else str(f.end)
        rows.append(
            v.EvidenceDrilldownV3(
                schema_version="3.0",
                evidence_id=f.evidence_id,
                document_key=f.document_key or f.evidence_id,
                document_version=str(f.chunk_id or f.evidence_id),
                section_path=[
                    f.subject_ref,
                    f.metric_id,
                    period,
                    f.unit,
                    f.locator or f.metric_id,
                    f.basis,
                ],
                as_of=as_of,
                redacted=False,
                excerpt=f"{f.title} {period} {_LABELS[f.metric_id]} {f.value} {f.unit}".strip(),
                revision_chain=[
                    v.RevisionChainEntryV3(
                        schema_version="3.0",
                        revision_no=1,
                        disclosed_at=disclosed,
                        known_at=f.known_at,
                        summary_of_change="修订申报" if f.corrected else "原始申报",
                        previous_value=None,
                        corrected_value=f.value,
                    )
                ],
            )
        )
    return rows


def attach_finance(
    r: Runtime,
    rows: Sequence[v.EvidenceDrilldownV3],
    *,
    bars: Sequence[PriceBarV3] | None = None,
    facts: Sequence[Fact] | None = None,
) -> None:
    policy = r.request.source_policy
    if policy == "attachments_only":
        return
    cells: dict[tuple[str, str, str], list[Fact]] = defaultdict(list)
    for row in rows:
        ref = row.evidence_id
        if row.as_of > r.now or row.redacted or ref in r.evidence:
            continue
        if ref.startswith("web:"):
            if (
                r.narrow_focus
                or not r.permissions.allow_governed_web
                or not r.permissions.allow_external_model_export
                or "governed-web" not in r.permissions.enabled_plugin_ids
                or not row.excerpt
                or not (
                    policy == "authorized_all"
                    or (policy == "custom" and "governed-web" in r.sources)
                )
            ):
                continue
            r.evidence[ref] = row
            r.finance_context.append(
                {"kind": "governed_web", "id": ref, "title": row.excerpt[:512]}
            )
            continue
        if (
            not ref.startswith("sec:")
            or "filings-disclosures" not in r.permissions.enabled_plugin_ids
            or (
                policy == "custom"
                and not {"sec-edgar", "filings-disclosures"}.intersection(r.sources)
            )
            or len(row.section_path) < 4
            or not row.revision_chain
        ):
            continue
        subject, metric, period, unit = row.section_path[:4]
        raw = row.revision_chain[-1].corrected_value
        if subject not in r.subjects or raw is None or metric not in _LABELS:
            continue
        label = _LABELS[metric]
        if r.narrow_focus and not set(topics(label)).intersection(
            r.directive.active_requested_topics
        ):
            continue
        with localcontext(FINANCE_CONTEXT):
            value = raw / _MILLION if unit in _UNITS else raw
        r.evidence[ref] = row
        r.values[ref] = value
        r.units[ref] = _UNITS.get(unit, unit)
        r.labels[ref] = f"{subject} {label}"
        r.periods[ref] = period
        r.finance_context.append(
            {
                "kind": "official_filing",
                "metric_id": metric,
                "id": ref,
                "label": r.labels[ref],
                "period": period,
                "unit": r.units[ref],
                "value": format(value, "f"),
            }
        )
        start, _, end = period.rpartition("至")
        basis = row.section_path[5] if len(row.section_path) > 5 else "us-gaap"
        revision = row.revision_chain[-1]
        cells[subject, unit, basis].append(
            Fact(
                subject,
                metric,
                value,
                unit,
                date.fromisoformat(start) if start else None,
                date.fromisoformat(end),
                revision.known_at,
                ref,
                corrected=revision.summary_of_change == "修订申报",
                basis=basis,
                document_key="" if row.document_key == ref else row.document_key,
            )
        )
    if r.narrow_focus:
        _compact(r)
        return
    with localcontext(FINANCE_CONTEXT):
        for (subject, unit, _), items in cells.items():
            if unit != "shares":
                _history(r, subject, items)
        if (
            bars
            and r.subjects
            and r.subjects[0].startswith(("XNAS:", "XNYS:"))
            and "financials-market" in r.permissions.enabled_plugin_ids
            and (
                policy == "authorized_all"
                or (
                    policy == "custom"
                    and {"financials-market", "us-eod-market", "sec-edgar"}.intersection(r.sources)
                )
            )
        ):
            allowed = "filings-disclosures" in r.permissions.enabled_plugin_ids and (
                policy != "custom" or {"sec-edgar", "filings-disclosures"}.intersection(r.sources)
            )
            _market(r, r.subjects[0], bars, (facts or ()) if allowed else ())
    r.finance_context.sort(
        key=lambda x: (x.get("period", "").split("至")[-1], x.get("period", "")), reverse=True
    )
    _compact(r)


def _record(
    r: Runtime,
    subject: str,
    period: str,
    metric: str,
    name: str,
    op: Literal["ratio", "subtract", "percentage_point_change", "sum", "divide", "multiply"],
    refs: list[str],
    *,
    unit: str = "",
    expose: bool = True,
) -> str:
    ident = metric + ":" + key(subject, period, metric, *refs)[:16]
    title = f"{subject} {name}"
    if op == "multiply" or op == "divide":
        a, b = (Fraction(r.values[x]) for x in refs)
        exact = a * b if op == "multiply" else a / b
        r.traces[ident] = v.CalculationTraceV3(
            schema_version="3.0",
            calculation_id=ident,
            operator=op,
            operand_evidence_ids=refs,
            operands=[r.values[x] for x in refs],
            unit=unit,
            period=period,
            scope="consolidated",
            numerator=exact.numerator,
            denominator=exact.denominator,
        )
    else:
        r.compute(ident, refs, op, title)
    trace = r.traces[ident]
    if trace.numerator is None or not trace.denominator:
        raise ValueError("missing exact finance result")
    value = Decimal(trace.numerator) / Decimal(trace.denominator)
    r.values[ident] = value
    r.labels[ident] = title
    r.periods[ident] = period
    r.units[ident] = trace.unit
    if expose:
        r.finance_context.append(
            dict(
                kind="calculation",
                metric_id=metric,
                calculation_id=ident,
                label=title,
                period=period,
                unit=trace.unit,
                value=format(display(value), "f"),
                citations=",".join(resolve_leaves(r.traces, [ident], r.evidence.keys())),
            )
        )
    return ident


def _history(r: Runtime, subject: str, items: list[Fact]) -> None:
    balances: dict[date, _Group] = defaultdict(dict)
    annual: _Periods = {}
    for f in items:
        if not f.start:
            balances[f.end][f.metric_id] = f.evidence_id
        elif fiscal_span(f.start, f.end) == 4:
            annual.setdefault((f.start, f.end), {})[f.metric_id] = f.evidence_id
    for end, balance in balances.items():
        if "liabilities" in balance:
            continue
        for a, b in (("liabilities_current", "liabilities_noncurrent"), ("assets", "equity")):
            if a not in balance or b not in balance:
                continue
            refs = [balance[a], balance[b]]
            if (
                len({r.evidence[x].document_key for x in refs if x != r.evidence[x].document_key})
                > 1
            ):
                continue
            _record(
                r,
                subject,
                str(end),
                "liabilities",
                "负债总额",
                "subtract" if a == "assets" else "sum",
                refs,
            )
            break

    quarters: _Periods = {}
    source = _periods(items, WindowV3.QUARTER, set())
    for start, end in sorted(source, key=lambda k: k[1])[-16:]:
        period = f"{start}至{end}"
        group = quarters[start, end] = {}
        for name, value in sorted(source[start, end].items()):
            if name not in _LABELS or not value.leaves[0].start:
                continue
            refs = [x.evidence_id for x in value.leaves]
            if len(refs) == 1:
                group[name] = refs[0]
            elif len(refs) == 2 and all(x.metric_id == name for x in value.leaves):
                group[name] = _record(r, subject, period, name, _LABELS[name], "subtract", refs)

    for periods in (annual, quarters):
        for dates, group in sorted(periods.items()):
            if not group:
                continue
            previous = prior_period(periods, *dates)
            prior = periods.get(previous, {}) if previous else {}
            adjacent = next((g for (_, e), g in periods.items() if e + _DAY == dates[0]), {})
            _derive(
                r,
                subject,
                f"{dates[0]}至{dates[1]}",
                group,
                prior,
                adjacent if periods is quarters else {},
                balances,
            )
    if len(annual) > 1:
        first, last = min(annual), max(annual)
        _growth(
            r,
            subject,
            f"{first[0]}至{last[1]}",
            annual[last],
            annual[first],
            "cumulative",
            "累计增长",
        )

    # Use the same contiguous-quarter rule as the analysis pages. Each operand
    # references a reported or reconstructed quarter, never a cumulative balance.
    latest = sorted(quarters)[-4:]
    if (
        len(latest) == 4
        and fiscal_span(latest[0][0], latest[-1][1]) == 4
        and all(a[1] + _DAY == b[0] for a, b in pairwise(latest))
    ):
        period = f"TTM {latest[0][0]}至{latest[-1][1]}"
        group = {}
        for name in _LABELS:
            if all(name in quarters[d] for d in latest):
                group[name] = _record(
                    r,
                    subject,
                    period,
                    name,
                    _LABELS[name],
                    "sum",
                    [quarters[d][name] for d in latest],
                )
        _derive(r, subject, period, group, {}, {}, balances)


def _growth(
    r: Runtime, subject: str, period: str, group: _Group, prior: _Group, suffix: str, label: str
) -> None:
    for metric in ("revenue", "net_income"):
        if metric not in group or metric not in prior or r.values[prior[metric]] <= 0:
            continue
        delta = _record(
            r,
            subject,
            period,
            metric + "_" + suffix + "_change",
            _LABELS[metric] + label + "增量",
            "subtract",
            [group[metric], prior[metric]],
            expose=False,
        )
        _record(
            r,
            subject,
            period,
            metric + "_" + suffix,
            _LABELS[metric] + label,
            "ratio",
            [delta, prior[metric]],
        )


def _derive(
    r: Runtime,
    subject: str,
    period: str,
    group: _Group,
    prior: _Group,
    adjacent: _Group,
    balances: dict[date, _Group],
) -> None:
    if {"revenue", "cost_of_revenue"} <= group.keys() and "gross_profit" not in group:
        group["gross_profit"] = _record(
            r,
            subject,
            period,
            "gross_profit",
            "毛利",
            "subtract",
            [group["revenue"], group["cost_of_revenue"]],
        )
    if "cfo" in group and "capex" in group and r.values[group["capex"]] >= 0:
        _record(
            r, subject, period, "fcf", "简化自由现金流", "subtract", [group["cfo"], group["capex"]]
        )
    for metric, name, n, d in (
        ("gross_margin", "毛利率", "gross_profit", "revenue"),
        ("operating_margin", "营业利润率", "operating_income", "revenue"),
        ("net_margin", "净利率", "net_income", "revenue"),
        ("rd_ratio", "研发费用率", "rd", "revenue"),
        ("cash_conversion", "盈利现金转化率", "cfo", "net_income"),
    ):
        if n in group and d in group and r.values[group[d]] > 0:
            current = group[metric] = _record(
                r, subject, period, metric, name, "ratio", [group[n], group[d]]
            )
            if metric != "cash_conversion" and metric in prior:
                _record(
                    r,
                    subject,
                    period,
                    metric + "_delta_pp",
                    name + "同比变动",
                    "percentage_point_change",
                    [current, prior[metric]],
                )
    start, end = map(date.fromisoformat, period.removeprefix("TTM ").split("至"))
    opening = balances.get(start - _DAY, {}).get("equity")
    closing = balances.get(end, {}).get("equity")
    if (
        opening
        and closing
        and min(r.values[opening], r.values[closing]) > 0
        and "net_income" in group
    ):
        profit = _record(
            r,
            subject,
            period,
            "roe_profit",
            "两倍净利",
            "sum",
            [group["net_income"]] * 2,
            expose=False,
        )
        equity = _record(
            r,
            subject,
            period,
            "roe_equity",
            "期初期末权益和",
            "sum",
            [opening, closing],
            expose=False,
        )
        _record(r, subject, period, "roe", "净资产收益率", "ratio", [profit, equity])
    _growth(r, subject, period, group, prior, "yoy", "同比")
    _growth(r, subject, period, group, adjacent, "qoq", "环比")


def _bind(r: Runtime, f: Fact) -> str:
    """Valuation revisions may predate the selected narrative's sixteen quarters."""
    ref = f.evidence_id
    if ref in r.evidence:
        return ref
    if ref.startswith("bar:"):
        r.evidence[ref] = v.EvidenceDrilldownV3(
            schema_version="3.0",
            evidence_id=ref,
            document_key=f.subject_ref,
            document_version="us-eod-market.v1",
            section_path=[f.subject_ref, str(f.end)],
            as_of=r.now,
            redacted=False,
            excerpt=f"{f.subject_ref} {f.end} 收盘价 {f.value} USD",
            revision_chain=[
                v.RevisionChainEntryV3(
                    schema_version="3.0",
                    revision_no=1,
                    disclosed_at=f.known_at,
                    known_at=f.known_at,
                    summary_of_change="美股日线收盘",
                    previous_value=None,
                    corrected_value=f.value,
                )
            ],
        )
        r.labels[ref] = f"{f.subject_ref} 收盘价"
        r.units[ref] = "美元"
        r.values[ref] = f.value
        r.periods[ref] = str(f.end)
    else:
        (row,) = finance_evidence([f], r.now)
        r.evidence[ref] = row
        r.labels[ref] = f"{f.subject_ref} {_LABELS[f.metric_id]}"
        r.units[ref] = _UNITS[f.unit]
        r.values[ref] = f.value / _MILLION
        r.periods[ref] = row.section_path[2]
    return ref


def _projection(
    r: Runtime,
    subject: str,
    metric: str,
    period: str,
    refs: list[str],
    values: list[Decimal],
    unit: str,
    scope: str,
) -> str:
    """Sum a specified projection of the ordered frozen rows (e.g. rank weights)."""
    ident = metric + ":" + key(subject, metric, period, *refs)[:16]
    exact = sum(map(Fraction, values), Fraction())
    r.traces[ident] = v.CalculationTraceV3(
        schema_version="3.0",
        calculation_id=ident,
        operator="sum",
        operand_evidence_ids=refs,
        operands=values,
        unit=unit,
        period=period,
        scope=scope,
        numerator=exact.numerator,
        denominator=exact.denominator,
    )
    r.values[ident] = Decimal(exact.numerator) / Decimal(exact.denominator)
    r.labels[ident] = subject + " " + metric
    r.units[ident] = unit
    r.periods[ident] = period
    return ident


def _valuation(
    r: Runtime,
    subject: str,
    daily: list[PriceBarV3],
    facts: Sequence[Fact],
    splits: Sequence[SplitEvent] = (),
) -> None:
    series = valuation_values(
        subject,
        daily,
        [f for f in facts if f.evidence_id.startswith("sec:")],
        splits=splits,
    )
    for reason_code in ("adr_ratio_unverified", "split_basis_unverified"):
        if (
            any(val.reason == reason_code for items in series.values() for val in items)
            and reason_code not in r.gaps
        ):
            r.gaps.append(reason_code)
    last = str(daily[-1].day)
    cap = series["market_cap"][-1]
    if cap.amount is not None:
        close_ref, share_ref = (_bind(r, f) for f in cap.leaves)
        if cap.split_factor != 1:
            sf = cap.split_factor
            scaled = r.values[share_ref] * Decimal(sf.numerator) / Decimal(sf.denominator)
            share_ref = _projection(
                r,
                subject,
                "split_adjusted_shares",
                last,
                [share_ref],
                [scaled],
                "百万股",
                f"split_factor={sf.numerator}/{sf.denominator}",
            )
        cap_id = _record(
            r,
            subject,
            last,
            "market_cap",
            "总市值",
            "multiply",
            [close_ref, share_ref],
            unit="百万美元",
        )
        for metric, label in (("pe_ttm", "市盈率(PE-TTM)"), ("ps_ttm", "市销率(PS-TTM)")):
            latest = series[metric][-1]
            if latest.amount is None:
                continue
            flows = latest.leaves[2:]
            # For a YTD difference, the subtrahend always follows the minuend
            # with the same fiscal start and an earlier end.
            signed = [
                (
                    -f.value
                    if i and flows[i - 1].start == f.start and flows[i - 1].end > f.end
                    else f.value
                )
                / _MILLION
                for i, f in enumerate(flows)
            ]
            base = _projection(
                r,
                subject,
                metric + "_base",
                last,
                [_bind(r, f) for f in flows],
                signed,
                "百万美元",
                latest.formula,
            )
            _record(r, subject, last, metric, label, "divide", [cap_id, base], unit="倍")
    for prefix in ("pe", "ps"):
        stat = series[prefix + "_percentile_5y"][-1]
        if stat.amount is None:
            continue
        refs = [_bind(r, f) for f in stat.leaves]
        amounts = {
            x.leaves[0].evidence_id: x.amount
            for x in series[prefix + "_ttm"]
            if x.amount is not None and x.amount > 0
        }
        # SEC leaves carry the valuation regime. Only a close contributes a
        # sample observation, even if the regime has many underlying filings.
        sample = [x for ref in refs if (x := amounts.get(ref)) is not None]
        latest_value = sample[-1]
        sample.sort()
        count = [Decimal(int(ref in amounts)) for ref in refs]
        n = _projection(
            r, subject, prefix + "_n", last, refs, count, "个", "valid positive daily multiples"
        )
        weights = [
            Decimal(0)
            if ref not in amounts
            else Decimal("0.5")
            if amounts[ref] == latest_value
            else Decimal(int(amounts[ref] < latest_value))
            for ref in refs
        ]
        rank = _projection(r, subject, prefix + "_rank", last, refs, weights, "个", stat.formula)
        _record(
            r,
            subject,
            last,
            prefix + "_percentile_5y",
            prefix.upper() + "-TTM历史分位",
            "ratio",
            [rank, n],
        )
        ordered = sorted((ref for ref in refs if ref in amounts), key=amounts.__getitem__)
        centers = [ordered[(len(sample) - 1) // 2], ordered[len(sample) // 2]]
        unique_centers = list(dict.fromkeys(centers))
        middle = [amounts[ref] * centers.count(ref) for ref in unique_centers]
        total = _projection(
            r,
            subject,
            prefix + "_middle",
            last,
            unique_centers,
            middle,
            "倍",
            series[prefix + "_median_5y"][-1].formula,
        )
        divisor = _projection(
            r,
            subject,
            prefix + "_middle_n",
            last,
            unique_centers,
            [Decimal(centers.count(ref)) for ref in unique_centers],
            "个",
            "two central order statistics (odd: same observation twice)",
        )
        _record(
            r,
            subject,
            last,
            prefix + "_median_5y",
            prefix.upper() + "-TTM历史中位数",
            "divide",
            [total, divisor],
            unit="倍",
        )


def _market(r: Runtime, subject: str, bars: Sequence[PriceBarV3], facts: Sequence[Fact]) -> None:
    zone = ZoneInfo("America/New_York")
    effective_splits: Sequence[SplitEvent] = tuple(getattr(bars, "splits", ()))
    daily = sorted(
        (
            b
            for b in bars
            if b.evidence_ids[-1].startswith("bar:")
            and max(b.known_at, _close(b.day, zone)) <= r.now
        ),
        key=lambda b: b.day,
    )
    if not daily:
        return
    calendar = _sessions(subject, "America/New_York", daily)
    start_idx = 0
    for idx in range(1, len(daily)):
        if _discontinuous(daily[idx - 1].day, daily[idx].day, WindowV3.DAY, calendar):
            start_idx = idx
    contiguous = daily[start_idx:]

    def close(b: PriceBarV3) -> str:
        return _bind(
            r, Fact(subject, "close", b.close, "USD", None, b.day, b.known_at, b.evidence_ids[-1])
        )

    def change(metric: str, label: str, end: PriceBarV3, begin: PriceBarV3) -> None:
        period = f"{begin.day}至{end.day}"
        diff = _record(
            r,
            subject,
            period,
            metric + "_change",
            label + "差额",
            "subtract",
            [close(end), close(begin)],
            expose=False,
        )
        _record(r, subject, period, metric, label, "ratio", [diff, close(begin)])

    last = contiguous[-1]
    for months, horizon in ((3, "3m"), (12, "1y"), (36, "3y"), (60, "5y")):
        year, month = divmod(last.day.year * 12 + last.day.month - 1 - months, 12)
        cutoff = date(year, month + 1, 1)
        cutoff = cutoff.replace(day=min(last.day.day, monthrange(year, month + 1)[1]))
        start = next((b for b in reversed(contiguous) if b.day <= cutoff), None)
        if start and (cutoff - start.day).days <= 7:
            change("return_" + horizon, "近" + horizon + "涨跌幅", last, start)
    dd_peak = dd_high = dd_trough = contiguous[0]
    for day in contiguous:
        if day.close > dd_peak.close:
            dd_peak = day
        if day.close / dd_peak.close < dd_trough.close / dd_high.close:
            dd_high, dd_trough = dd_peak, day
    change("max_drawdown", "最大回撤", dd_trough, dd_high)
    change("drawdown", "当前回撤", last, dd_peak)
    sample = [b for b in contiguous if b.day >= cutoff] or contiguous
    for metric, label, b in (
        ("close", "最新收盘价", last),
        ("high_5y", "区间最高收盘价", max(sample, key=lambda b: b.close)),
        ("low_5y", "区间最低收盘价", min(sample, key=lambda b: b.close)),
    ):
        _record(r, subject, str(b.day), metric, label, "sum", [close(b)])
    if facts:
        _valuation(r, subject, contiguous, facts, splits=effective_splits)


def _compact(r: Runtime) -> None:
    """Keep the raw and computed ledger intact; bound only the model projection."""
    budget = 48 * 1024

    def size(x: object) -> int:
        return len(json.dumps(x, ensure_ascii=False).encode())

    for row in r.finance_context:
        if len(row.get("citations", "")) > 160:
            row["citations"] = "@" + row["calculation_id"]
    if size(r.finance_context) <= budget:
        return
    selected: list[dict[str, str]] = []
    history: dict[tuple[str, str, str], dict[str, str]] = {}
    remaining = budget - 2
    web_budget = 6 * 1024
    quadrants: dict[str, int] = defaultdict(int)

    def priority(row: dict[str, str]) -> int:
        if row["kind"] == "governed_web":
            return 1
        if "bar:" in row.get("citations", "") or row["metric_id"].startswith(
            ("pe_", "ps_", "market_cap")
        ):
            return 0
        period = row["period"]
        if "至" in period and not period.startswith("TTM"):
            start, end = map(date.fromisoformat, period.split("至"))
            if fiscal_span(start, end) in (2, 3):
                return 5
        if row["metric_id"] in _LABELS or row["metric_id"] == "fcf" or "TTM" in period:
            return 2
        if row["metric_id"].endswith("_delta_pp"):
            return 4
        return 3

    for row in sorted(r.finance_context, key=priority):
        if priority(row) <= 1:
            if row["kind"] == "governed_web":
                tag = row["title"].partition("】")[0].partition("]")[0]
                row = dict(row, title=row["title"][:200])
                cost = size(row) + 2
                if cost > web_budget or quadrants[tag] >= 2:
                    continue
                quadrants[tag] += 1
                web_budget -= cost
            cost = size(row) + 2
            if cost <= remaining:
                selected.append(row)
                remaining -= cost
            continue
        subject = row["label"].split()[0]
        unit = row["unit"] if row["unit"] not in ("百万美元", "%", "百分点", "百万股") else ""
        k = subject, row["period"], unit
        record = history.get(k)
        if record is None:
            record = dict(kind="history", label=subject, period=row["period"])
            if unit:
                record["unit"] = unit
        field = row["metric_id"]
        value = (
            row["value"]
            + "|"
            + (row.get("id") or row["calculation_id"] + "|@" + row["calculation_id"])
        )
        cost = size({field: value}) + (size(record) + 2 if k not in history else 0)
        if cost <= remaining and field not in record:
            record[field] = value
            history[k] = record
            remaining -= cost
    r.finance_context[:] = [*selected, *history.values()]
