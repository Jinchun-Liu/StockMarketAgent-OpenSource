"""Project sealed official facts and attributed web leads into the shared runtime."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal, localcontext
from typing import Literal

from stock_assistant.contracts import research_v3 as v
from stock_assistant.modules.research.finance_math import FINANCE_CONTEXT, Fact, key
from stock_assistant.modules.research.finance_metrics import fiscal_span, prior_period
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
}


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
        current = periods[0]
        prior = prior_period(periods, *current)
        latest: dict[tuple[str, date | None, date], Fact] = {}
        conflicts = set()
        for f in sorted(group, key=lambda x: (x.known_at, x.evidence_id)):
            if (f.start or f.end, f.end) not in (current, prior):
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


def attach_finance(r: Runtime, rows: list[v.EvidenceDrilldownV3]) -> None:
    policy = r.request.source_policy
    if policy == "attachments_only":
        return
    cells: dict[tuple[str, str, str], dict[tuple[date, date], dict[str, str]]] = defaultdict(dict)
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
            value = raw / Decimal(1_000_000) if unit == "USD" else raw
        r.evidence[ref] = row
        r.values[ref] = value
        r.units[ref] = "百万美元" if unit == "USD" else unit
        r.labels[ref] = f"{subject} {label}"
        r.periods[ref] = period
        r.finance_context.append(
            {
                "kind": "official_filing",
                "id": ref,
                "label": r.labels[ref],
                "period": period,
                "unit": r.units[ref],
                "value": format(value, "f"),
            }
        )
        if "至" in period:
            start, end = period.split("至")
            basis = row.section_path[5] if len(row.section_path) > 5 else "us-gaap"
            cells[subject, unit, basis].setdefault(
                (date.fromisoformat(start), date.fromisoformat(end)), {}
            )[metric] = ref
    if r.narrow_focus:
        return
    with localcontext(FINANCE_CONTEXT):
        for (subject, _, _), periods in cells.items():
            for dates, group in sorted(periods.items()):
                previous = prior_period(periods, *dates)
                prior = periods[previous] if previous else {}
                _derive(r, subject, group, prior)
    r.finance_context.sort(
        key=lambda x: (x.get("period", "").split("至")[-1], x.get("period", "")), reverse=True
    )


def _derive(r: Runtime, subject: str, group: dict[str, str], prior: dict[str, str]) -> None:
    period = r.periods[next(iter(group.values()))]

    def calc(
        metric: str,
        label: str,
        op: Literal["ratio", "subtract", "percentage_point_change"],
        a: str,
        b: str,
    ) -> str:
        refs = [a, b]
        ident = ("ratio" if op == "ratio" else metric) + ":" + key(subject, period, metric, *refs)
        title = f"{subject} {label}"
        r.compute(ident, refs, op, title)
        trace = r.traces[ident]
        if trace.numerator is None or not trace.denominator:
            raise ValueError("missing exact finance result")
        value = Decimal(trace.numerator) / Decimal(trace.denominator)
        r.values[ident] = value
        r.labels[ident] = title
        r.periods[ident] = period
        r.units[ident] = trace.unit
        r.finance_context.append(
            dict(
                kind="calculation",
                metric_id=metric,
                calculation_id=ident,
                label=title,
                period=period,
                unit=trace.unit,
                value=format(value, "f"),
                citations=",".join(resolve_leaves(r.traces, [ident], r.evidence.keys())),
            )
        )
        group[metric] = ident
        return ident

    if "cfo" in group and "capex" in group and r.values[group["capex"]] >= 0:
        calc("fcf", "简化自由现金流", "subtract", group["cfo"], group["capex"])
    for metric, name, n, d in (
        ("gross_margin", "毛利率", "gross_profit", "revenue"),
        ("net_margin", "净利率", "net_income", "revenue"),
        ("cash_conversion", "盈利现金转化率", "cfo", "net_income"),
    ):
        if n in group and d in group and r.values[group[d]] > 0:
            current = calc(metric, name, "ratio", group[n], group[d])
            if metric != "cash_conversion" and metric in prior:
                calc(
                    metric + "_delta_pp",
                    name + "同比变动",
                    "percentage_point_change",
                    current,
                    prior[metric],
                )
    for metric in ("revenue", "net_income"):
        if metric in group and metric in prior and r.values[prior[metric]] > 0:
            delta = calc(
                metric + "_change",
                _LABELS[metric] + "同比增量",
                "subtract",
                group[metric],
                prior[metric],
            )
            calc(metric + "_yoy", _LABELS[metric] + "同比", "ratio", delta, prior[metric])
