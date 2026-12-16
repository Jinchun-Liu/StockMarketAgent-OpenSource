"""Project sealed official facts and attributed web leads into the shared runtime."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal, localcontext

from stock_assistant.contracts import research_v3 as v
from stock_assistant.modules.research.finance_math import FINANCE_CONTEXT, Fact, key
from stock_assistant.modules.research.v3_directive import topics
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
    seen: dict[tuple[str, str], set[str]] = {}
    for f in sorted(facts, key=lambda x: (x.end, x.known_at), reverse=True):
        disclosed = f.disclosed_at or f.known_at
        if (
            max(disclosed, f.known_at) > as_of
            or f.end > as_of.date()
            or not f.evidence_id.startswith("sec:")
            or f.metric_id not in _LABELS
        ):
            continue
        period = f"{f.start}至{f.end}" if f.start else str(f.end)
        periods = seen.setdefault((f.subject_ref, f.metric_id), set())
        if period in periods or len(periods) >= 2:
            continue
        periods.add(period)
        rows.append(
            v.EvidenceDrilldownV3(
                schema_version="3.0",
                evidence_id=f.evidence_id,
                document_key=f.document_key or f.evidence_id,
                document_version=str(f.chunk_id or f.evidence_id),
                section_path=[f.subject_ref, f.metric_id, period, f.unit, f.locator or f.metric_id],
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
    cells: dict[tuple[str, str, str], dict[str, str]] = {}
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
        cells.setdefault((subject, period, unit), {})[metric] = ref
    if r.narrow_focus:
        return
    for (subject, period, unit), group in cells.items():
        for name, numerator, denominator in (
            ("毛利率", "gross_profit", "revenue"),
            ("净利率", "net_income", "revenue"),
            ("盈利现金转化率", "cfo", "net_income"),
        ):
            if (
                numerator not in group
                or denominator not in group
                or r.values[group[denominator]] <= 0
            ):
                continue
            refs = [group[numerator], group[denominator]]
            calc = "ratio:" + key(subject, period, unit, *refs)
            r.compute(calc, refs, "ratio", f"{subject} {name}")
            trace = r.traces.get(calc)
            if trace and trace.denominator and trace.numerator is not None:
                with localcontext(FINANCE_CONTEXT):
                    shown = Decimal(trace.numerator) / Decimal(trace.denominator)
                if calc not in r.values:
                    r.values[calc] = shown
                    r.labels[calc] = f"{subject} {name}"
                    r.periods[calc] = period
                    r.units[calc] = "%"
                r.finance_context.append(
                    {
                        "kind": "calculation",
                        "calculation_id": calc,
                        "label": f"{subject} {name}",
                        "period": period,
                        "unit": "%",
                        "value": format(shown, "f"),
                        "citations": ",".join(refs),
                    }
                )
