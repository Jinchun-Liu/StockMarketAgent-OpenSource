"""Resolve calculation DAGs to session-bound source cells, preserving operand order."""

from collections.abc import Collection, Iterable, Mapping

from stock_assistant.contracts import research_v3 as v


def resolve_leaves(
    traces: Mapping[str, v.CalculationTraceV3],
    references: Iterable[str],
    bound: Collection[str] | None = None,
) -> list[str]:
    leaves: dict[str, None] = {}
    active: set[str] = set()
    expanded: set[str] = set()

    def visit(key: str) -> None:
        if key in active:
            raise ValueError("circular calculation reference")
        if key in expanded:
            return
        trace = traces.get(key)
        if trace is None:
            if bound is not None and key not in bound:
                raise ValueError("unbound source evidence")
            leaves[key] = None
            return
        if not trace.operand_evidence_ids:
            raise ValueError("calculation without source operands")
        active.add(key)
        for operand in trace.operand_evidence_ids:
            visit(operand)
        active.remove(key)
        expanded.add(key)

    for ref in references:
        visit(ref)
    return list(leaves)


def source_ids(report: v.ReportVersionV3, refs: Iterable[str]) -> list[str]:
    return resolve_leaves({t.calculation_id: t for t in report.calculations}, refs)


def published_items(report: v.ReportVersionV3) -> Iterable[v.BoundValueV3 | v.ReportClaimItemV3]:
    yield from report.summary_30s.metrics
    for chart in report.charts_3m:
        yield from chart.points
    for section in report.sections_full:
        yield from section.plain_blocks
        yield from section.professional_blocks


def validate_bindings(report: v.ReportVersionV3, bound: Collection[str]) -> None:
    traces = {t.calculation_id: t for t in report.calculations}
    if len(traces) != len(report.calculations) or traces.keys() & set(bound):
        raise ValueError("ambiguous calculation identity")
    resolve_leaves(traces, traces, bound)
    for item in published_items(report):
        if not set(item.evidence_ids).issubset(bound):
            raise ValueError("published reference is not a bound leaf")
        if item.calculation_id:
            if item.calculation_id not in traces:
                raise ValueError("unknown published calculation")
            sources = resolve_leaves(traces, [item.calculation_id], bound)
            if not set(sources).issubset(item.evidence_ids):
                raise ValueError("missing operand citation")
