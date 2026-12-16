"""Shared constructors for frozen pages and aggregate-only calibration."""

from datetime import datetime
from decimal import Decimal, localcontext
from typing import Any
from uuid import UUID

from stock_assistant.contracts import finance_v3 as f
from stock_assistant.contracts import research_v3 as v
from stock_assistant.modules.research.finance_math import FINANCE_CONTEXT, key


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
