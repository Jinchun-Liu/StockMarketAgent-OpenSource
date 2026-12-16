"""Decimal arithmetic and ordered leaf traces shared by frozen finance views."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_EVEN, Context, Decimal
from hashlib import sha256
from uuid import UUID

from stock_assistant.contracts.research_v3 import ChartDataPointV3

FINANCE_CONTEXT = Context(prec=34, rounding=ROUND_HALF_EVEN)


@dataclass(frozen=True, slots=True)
class Fact:
    subject_ref: str
    metric_id: str
    value: Decimal
    unit: str
    start: date | None
    end: date
    known_at: datetime
    evidence_id: str
    corrected: bool = False
    basis: str = "us-gaap"
    chunk_id: UUID | None = None
    disclosed_at: datetime | None = None
    url: str | None = None
    locator: str = ""
    title: str = ""
    document_key: str = ""
    fetched_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class Trace:
    formula: str
    inputs: list[ChartDataPointV3]


type Traces = dict[str, Trace]


def key(*parts: object) -> str:
    """Hash length-delimited coordinates, including the ordered revisions."""
    digest = sha256()
    for part in parts:
        raw = str(part).encode("utf-8")
        digest.update(len(raw).to_bytes(8, "big"))
        digest.update(raw)
    return digest.hexdigest()[:32]


def display(value: Decimal) -> Decimal:
    if value.adjusted() >= FINANCE_CONTEXT.prec - 2:
        return value
    rounded = value.quantize(Decimal("0.01"))
    if not rounded and value:
        return value.quantize(Decimal(1).scaleb(value.adjusted() - 1))
    return rounded.copy_abs() if not rounded else rounded


def leaf(fact: Fact, index: int) -> ChartDataPointV3:
    ident = key(fact.evidence_id, fact.metric_id, fact.start, fact.end, fact.value, fact.unit)
    return ChartDataPointV3(
        schema_version="3.0",
        chart_point_id=f"input:{index}:{ident}",
        label=fact.metric_id,
        unit=fact.unit,
        period=f"{fact.start}/{fact.end}" if fact.start else fact.end.isoformat(),
        series=fact.subject_ref,
        value=fact.value,
        evidence_ids=[fact.evidence_id],
        calculation_id=f"identity.v1:{ident}",
        known_at=fact.known_at,
        is_missing=False,
        is_corrected=fact.corrected,
        incomparable_reason=None,
    )


def point(
    traces: Traces,
    *,
    subject: str,
    window: str,
    panel: str,
    metric: str,
    label: str,
    unit: str,
    period: str,
    value: Decimal | None,
    facts: Sequence[Fact],
    formula: str,
    role: str = "value",
    reason: str = "source_unavailable",
    group: str | None = None,
) -> ChartDataPointV3:
    ident = key(subject, window, panel, metric, role, period, group)
    calc_id = None
    if value is not None:
        if not facts:
            raise ValueError("unbound finance calculation")
        inputs = [leaf(fact, i) for i, fact in enumerate(facts)]
        calc_id = "calc:" + key(ident, formula, unit, *(i.chart_point_id for i in inputs))
        traces[calc_id] = Trace(
            f"{formula} | {subject} {window} {period} | HALF_EVEN(34) → {value} {unit}",
            inputs,
        )
    return ChartDataPointV3(
        schema_version="3.0",
        chart_point_id=f"point:{ident}",
        label=label,
        value=value,
        unit=unit,
        period=period,
        series=group or subject,
        known_at=max((f.known_at for f in facts), default=None),
        evidence_ids=list(dict.fromkeys(f.evidence_id for f in facts)),
        calculation_id=calc_id,
        is_missing=value is None,
        is_corrected=any(f.corrected for f in facts),
        incomparable_reason=reason if value is None else None,
    )
