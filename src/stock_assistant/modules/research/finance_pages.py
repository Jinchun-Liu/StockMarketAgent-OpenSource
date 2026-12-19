"""Shared constructors for frozen pages and aggregate-only calibration."""

from collections import deque
from collections.abc import Iterable, Iterator, Mapping
from datetime import datetime
from decimal import Decimal, localcontext
from typing import Any
from uuid import UUID

from stock_assistant.contracts import finance_v3 as f
from stock_assistant.contracts import research_v3 as v
from stock_assistant.modules.research.finance_math import FINANCE_CONTEXT, key

_MAX_SOURCES = 512


def overview(metrics: list[f.MetricSeriesV3]) -> list[f.MetricSeriesV3]:
    """Keep spark identities separate while reusing the original calculation traces."""
    charts = []
    sparks = []
    for series in metrics:
        name, role = series.metric_id, series.role
        if series.panel_id in {"income", "cashflow"} and (
            (role == "value" and name in {"revenue", "net_income", "cfo", "fcf"})
            or (role == "yoy" and name in {"revenue", "net_income"})
        ):
            panel = "overview_scale"
        elif (
            series.panel_id == "profitability"
            and name in {"gross_margin", "net_margin", "cash_conversion"}
            and role in {"value", "delta_pp"}
        ):
            panel = "overview_profitability"
        else:
            continue
        charts.append(series.model_copy(update={"panel_id": panel}))
        if role == "value" and name != "cash_conversion":
            sparks.append(
                series.model_copy(
                    update={
                        "plot": "spark",
                        "panel_id": "overview_spark",
                        "points": [
                            p.model_copy(update={"chart_point_id": "spark:" + p.chart_point_id})
                            for p in series.points
                        ],
                    }
                )
            )
    return sparks + charts


def page(
    view: str,
    at: datetime,
    authenticity: str,
    *,
    sid: UUID | None = None,
    version: int | None = None,
    **fields: Any,
) -> f.AnalysisPageV3:
    data: dict[str, Any] = dict(
        schema_version="3.1",
        view=view,
        session_id=sid,
        version=version,
        material_id=None,
        lab_binding_id=None,
        as_of=at,
        data_authenticity=authenticity,
        status="ready",
        series=[],
        market=None,
        stats=[],
        sources=[],
        tables=[],
        columns=[],
        calculation_id=None,
        formula=None,
        gaps=[],
        has_more=False,
        next_cursor=None,
    )
    return f.AnalysisPageV3.model_validate(data | fields)


def batches(
    series: list[f.MetricSeriesV3],
    sources: dict[str, f.AnalysisSourceV3],
    refs: list[str],
    *,
    overhead: int = 0,
    stat_count: int = 0,
    optional_refs: Iterable[str] = (),
    source_limit: int = _MAX_SOURCES,
    point_limit: int = 1024,
    source_costs: Mapping[str, int] | None = None,
) -> Iterator[tuple[list[f.MetricSeriesV3], list[f.AnalysisSourceV3]]]:
    """Pack whole series when possible, reserving space for metadata and a cursor."""
    pending = deque(series)
    data: list[f.MetricSeriesV3] = []
    ids: dict[str, None] = {}
    periods: set[str] = set()
    coords = set()
    size = overhead + 2048
    count = stat_count

    def cost(ref: str) -> int:
        if source_costs is not None and ref in source_costs:
            return source_costs[ref]
        return len(sources[ref].model_dump_json().encode()) + 1

    for ref in dict.fromkeys(refs):
        if len(ids) >= source_limit or size + cost(ref) >= 1_000_000:
            yield [], [sources[k] for k in ids]
            ids = {}
            size = overhead + 2048
        ids[ref] = None
        size += cost(ref)
    while pending:
        s = pending.popleft()
        coord = (s.panel_id, s.subject_ref, s.metric_id, s.window, s.role)
        new = dict.fromkeys(e for p in s.points for e in p.evidence_ids if e not in ids)
        times = {p.period for p in s.points}
        extra = len(s.model_dump_json().encode()) + 1 + sum(cost(k) for k in new)
        if (
            len(data) < 48
            and coord not in coords
            and len(periods | times) <= 256
            and count + len(s.points) <= point_limit
            and len(ids) + len(new) <= source_limit
            and size + extra < 1_000_000
        ):
            data.append(s)
            coords.add(coord)
            periods.update(times)
            count += len(s.points)
            ids.update(new)
            size += extra
        elif data or ids:
            yield data, [sources[k] for k in ids]
            data, ids, periods, coords = [], {}, set(), set()
            size, count = overhead + 2048, stat_count
            pending.appendleft(s)
        else:
            mid = len(s.points) // 2
            if not mid:
                raise ValueError("single analysis point exceeds page budget")
            for part in (s.points[mid:], s.points[:mid]):
                pending.appendleft(s.model_copy(update={"points": part}))
    # Optional sources may fill remaining space, never force another page.
    for ref in optional_refs:
        if len(ids) >= source_limit:
            break
        if ref in ids:
            continue
        size += cost(ref)
        if size >= 1_000_000:
            break
        ids[ref] = None
    yield data, [sources[k] for k in ids]


def calibration(
    at: datetime, cohort: str, samples: list[tuple[Decimal | None, int | None, str]]
) -> f.AnalysisPageV3:
    buckets = ["all", "0_20", "20_40", "40_60", "60_80", "80_100"]
    groups: list[list[tuple[Decimal | None, int | None, str]]] = [samples, [], [], [], [], []]
    for sample in samples:
        if sample[0] is not None:
            groups[min(4, int(sample[0] * 5)) + 1].append(sample)
    series: dict[str, list[v.ChartDataPointV3]] = {}
    sources = []
    with localcontext(FINANCE_CONTEXT):
        for label, group in zip(buckets, groups, strict=True):
            valid = [(p, Decimal(y)) for p, y, _ in group if p is not None and y is not None]
            n = len(valid)
            ref = "review:" + key(cohort, label, *(s[2] for s in group))
            sources.append(
                f.AnalysisSourceV3(
                    schema_version="3.1",
                    evidence_id=ref,
                    source_id="hypothesis-review",
                    kind="hypothesis_review",
                    title="假设复盘",
                    url=None,
                    locator=f"{cohort}/{label} "
                    + (",".join(s[2] for s in group) if len(group) <= 5 else f"n={len(group)}"),
                    known_at=at,
                    retrieved_at=at,
                    disclosed_at=None,
                )
            )
            values = {
                "total_n": Decimal(len(group)),
                "mature_n": Decimal(n),
                "coverage": Decimal(n) / len(group) if group else None,
                "mean_p": sum((p for p, _ in valid), Decimal(0)) / n if n else None,
                "observed_rate": sum((y for _, y in valid), Decimal(0)) / n if n else None,
                "brier": sum(((p - y) ** 2 for p, y in valid), Decimal(0)) / n if n else None,
            }
            for metric, value in values.items():
                ident = key(ref, metric)
                series.setdefault(metric, []).append(
                    v.ChartDataPointV3(
                        schema_version="3.0",
                        chart_point_id="point:" + ident,
                        label=label,
                        period=label,
                        series=label,
                        unit="count" if metric.endswith("_n") else "ratio",
                        value=value,
                        known_at=at,
                        calculation_id="calibration.v1:" + ident if value is not None else None,
                        evidence_ids=[ref],
                        is_missing=value is None,
                        incomparable_reason="insufficient_samples" if value is None else None,
                    )
                )
    return page(
        "calibration",
        at,
        cohort,
        sources=sources,
        series=[
            f.MetricSeriesV3(
                schema_version="3.1",
                subject_ref=cohort,
                panel_id="calibration",
                label=name,
                metric_id=name,
                unit=points[0].unit,
                window=f.WindowV3.SAMPLE,
                plot="table",
                role="value",
                points=points,
            )
            for name, points in series.items()
        ],
    )
