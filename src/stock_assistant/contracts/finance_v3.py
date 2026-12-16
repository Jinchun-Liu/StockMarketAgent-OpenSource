"""Frozen analysis and material contracts for the finance workbench."""

from datetime import UTC, date, datetime
from enum import StrEnum
from ipaddress import ip_address
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AwareDatetime, Field, StrictBool, field_validator, model_validator

from stock_assistant.contracts.base import ContractModel, DecimalString
from stock_assistant.contracts.research_v3 import (
    ChartDataPointV3,
    DataAuthenticityLabelV3,
    PositiveInt,
    Ref,
)


class AnalysisViewV3(StrEnum):
    OVERVIEW = "overview"
    MEMO = "memo"
    FUNDAMENTALS = "fundamentals"
    MARKET = "market"
    PEERS = "peers"
    LAB = "lab"
    TRACE = "trace"
    CALIBRATION = "calibration"


class WindowV3(StrEnum):
    FY = "fy"
    QUARTER = "quarter"
    YTD = "ytd"
    TTM = "ttm"
    DAY = "day"
    WEEK = "week"
    SAMPLE = "sample"


PlotV3 = Literal[
    "spark",
    "line",
    "bar",
    "waterfall",
    "donut",
    "treemap",
    "scatter",
    "radar",
    "heatmap",
    "histogram",
    "boxplot",
    "area",
    "ma",
    "table",
]
CursorV3 = Annotated[str, Field(min_length=1, max_length=512, pattern=r"^[A-Za-z0-9_-]+$")]
FormText = Annotated[str, Field(min_length=1, max_length=512, pattern=r"\S")]
Refs = Annotated[list[Ref], Field(min_length=1, max_length=64)]


class FinanceV31(ContractModel):
    schema_version: Literal["3.1"]

    @field_validator("known_at", "as_of", "disclosed_at", "retrieved_at", check_fields=False)
    @classmethod
    def utc(cls, value: datetime | None) -> datetime | None:
        return value.astimezone(UTC) if value else None


class MetricSeriesV3(FinanceV31):
    panel_id: Ref
    subject_ref: Ref
    metric_id: Ref
    label: Ref
    unit: Ref
    window: WindowV3
    plot: PlotV3
    role: Ref
    points: list[ChartDataPointV3] = Field(min_length=1, max_length=256)


class PriceBarV3(FinanceV31):
    day: date
    open: DecimalString
    high: DecimalString
    low: DecimalString
    close: DecimalString
    volume: DecimalString
    known_at: AwareDatetime
    calculation_id: Ref
    evidence_ids: Refs
    event_ids: list[Ref] = Field(max_length=16)
    incomplete: StrictBool

    @model_validator(mode="after")
    def envelope(self) -> Self:
        if (
            not 0
            < self.low
            <= min(self.open, self.close)
            <= max(self.open, self.close)
            <= self.high
            or self.volume < 0
            or self.volume != self.volume.to_integral_value()
        ):
            raise ValueError("invalid OHLCV envelope or share count")
        return self


class MarketSeriesV3(FinanceV31):
    subject_ref: Ref
    source_id: Ref
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
    timezone: Ref
    interval: Literal["day", "week"]
    adjustment: Literal["raw", "split"]
    adjustment_version: Ref
    bars: list[PriceBarV3] = Field(min_length=1, max_length=256)

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if any(a.day >= b.day for a, b in zip(self.bars, self.bars[1:], strict=False)):
            raise ValueError("trading days must increase")
        return self


STAT_KEYS = ("n", "missing", "mean", "median", "sample_std", "minimum", "maximum", "yoy")


class StatSummaryV3(FinanceV31):
    column_id: Ref
    items: list[ChartDataPointV3] = Field(min_length=8, max_length=8)

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if tuple(p.series for p in self.items) != STAT_KEYS or any(
            not str(p.value).isdigit() for p in self.items[:2]
        ):
            raise ValueError("invalid statistic order or sample counts")
        return self


class AnalysisSourceV3(FinanceV31):
    evidence_id: Ref
    source_id: Ref
    kind: Literal[
        "official_filing",
        "governed_web",
        "user_material",
        "synthetic_demo",
        "market_data",
        "hypothesis_review",
    ]
    title: FormText
    url: Annotated[str, Field(max_length=2048, pattern=r"^https://")] | None
    locator: FormText
    disclosed_at: AwareDatetime | None
    retrieved_at: AwareDatetime
    known_at: AwareDatetime

    @model_validator(mode="after")
    def safe_source(self) -> Self:
        if self.url:
            parts = urlsplit(self.url)
            host = (parts.hostname or "").rstrip(".")
            if (
                not host
                or "." not in host
                or parts.username is not None
                or parts.password is not None
                or parts.query
                or parts.port not in (None, 443)
                or host.endswith((".local", ".localhost", ".internal"))
                or "\\" in self.url
            ):
                raise ValueError("unsafe source URL")
            try:
                address = ip_address(host)
            except ValueError:
                if host.replace(".", "").isdigit():
                    raise ValueError("unsafe host") from None
            else:
                if not address.is_global:
                    raise ValueError("private address")
        return self


class LabColumnV3(FinanceV31):
    column_id: Ref
    label: Ref
    role: Literal["ignore", "date", "category", "value", "open", "high", "low", "close", "volume"]
    unit: Ref | None
    multiplier: DecimalString

    @model_validator(mode="after")
    def positive(self) -> Self:
        if self.multiplier <= 0 or self.multiplier.adjusted() not in range(-34, 35):
            raise ValueError("invalid multiplier")
        return self


class LabPreviewV3(FinanceV31):
    mode: Literal["inspect", "confirm"]
    table_id: Ref | None
    columns: list[LabColumnV3] = Field(max_length=64)
    subject_ref: Ref | None
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")] | None
    timezone: Ref | None
    date_format: Literal["iso", "ymd", "mdy", "dmy", "excel"] | None
    adjustment: Literal["raw", "split"] | None

    @model_validator(mode="after")
    def mapping(self) -> Self:
        if self.mode == "inspect":
            if self.columns:
                raise ValueError("inspect cannot bind columns")
            return self
        roles: list[str] = [col.role for col in self.columns]
        price = {"open", "high", "low", "close", "volume"}
        if (
            not self.table_id
            or len({col.column_id for col in self.columns}) != len(roles)
            or any(roles.count(r) > 1 for r in price | {"date", "category"})
        ):
            raise ValueError("a table and distinct column mappings are required")
        if any(col.unit is None for col in self.columns if col.role in price | {"value"}):
            raise ValueError("numeric columns require units")
        if "date" in roles and not self.date_format:
            raise ValueError("date format required")
        if price.intersection(roles):
            if not (price | {"date"}).issubset(roles) or not (
                self.subject_ref and self.currency and self.timezone and self.adjustment
            ):
                raise ValueError("incomplete OHLCV mapping")
            try:
                ZoneInfo(self.timezone)
            except ZoneInfoNotFoundError as exc:
                raise ValueError("unknown timezone") from exc
        elif "value" not in roles:
            raise ValueError("at least one value required")
        return self


class AnalysisPageV3(FinanceV31):
    view: AnalysisViewV3
    session_id: UUID | None
    version: PositiveInt | None
    material_id: UUID | None
    lab_binding_id: UUID | None
    as_of: AwareDatetime
    data_authenticity: DataAuthenticityLabelV3
    status: Literal["ready", "partial", "unavailable"]
    series: list[MetricSeriesV3] = Field(max_length=48)
    market: MarketSeriesV3 | None
    stats: list[StatSummaryV3] = Field(max_length=16)
    sources: list[AnalysisSourceV3] = Field(max_length=512)
    tables: list[Ref] = Field(max_length=64)
    columns: list[LabColumnV3] = Field(max_length=64)
    calculation_id: Ref | None
    formula: FormText | None
    gaps: list[FormText] = Field(max_length=32)
    has_more: StrictBool
    next_cursor: CursorV3 | None

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if (self.session_id is None) != (self.version is None) or self.has_more != (
            self.next_cursor is not None
        ):
            raise ValueError("invalid version or cursor")
        if self.view == AnalysisViewV3.CALIBRATION:
            if self.session_id or self.material_id or self.lab_binding_id:
                raise ValueError("calibration has no resource identity")
        elif not self.session_id and not (self.view == AnalysisViewV3.LAB and self.material_id):
            raise ValueError("unbound analysis")
        if self.lab_binding_id and not self.material_id:
            raise ValueError("binding requires material")
        if any(
            (x is not None) != (self.view == AnalysisViewV3.TRACE)
            for x in (self.calculation_id, self.formula)
        ):
            raise ValueError("trace requires calculation and formula")
        if self.status != "ready" and not self.gaps:
            raise ValueError("missing reason")
        ids = {s.evidence_id for s in self.sources}
        if len(ids) != len(self.sources) or any(
            max(s.known_at, s.retrieved_at, s.disclosed_at or s.known_at) > self.as_of
            for s in self.sources
        ):
            raise ValueError("duplicate or future source")
        if self.market and (
            self.view not in (AnalysisViewV3.MARKET, AnalysisViewV3.LAB)
            or any(
                b.known_at > self.as_of or not ids.issuperset(b.evidence_ids + b.event_ids)
                for b in self.market.bars
            )
        ):
            raise ValueError("invalid market binding")
        points = [p for s in self.series for p in s.points] + [
            p for stat in self.stats for p in stat.items
        ]
        if len(points) > 1024 or len({p.chart_point_id for p in points}) != len(points):
            raise ValueError("duplicate or excessive points")
        if len(
            {(s.panel_id, s.subject_ref, s.metric_id, s.window, s.role) for s in self.series}
        ) != len(self.series):
            raise ValueError("duplicate series")
        if not {stat.column_id for stat in self.stats}.issubset(
            {col.column_id for col in self.columns}
        ):
            raise ValueError("unknown statistics column")
        for p in points:
            if (p.known_at and p.known_at > self.as_of) or not ids.issuperset(p.evidence_ids):
                raise ValueError("future or unresolved point")
            if (
                p.value is not None and not (p.calculation_id and p.known_at and p.evidence_ids)
            ) or (p.value is None and not p.incomparable_reason):
                raise ValueError("missing point provenance or reason")
        return self


class AnalysisQueryV3(FinanceV31):
    session_id: UUID
    version: PositiveInt
    view: AnalysisViewV3
    window: WindowV3 | None = None
    ref: Ref | None = None
    cursor: CursorV3 | None = None

    def normalized_window(self) -> str:
        if self.view == AnalysisViewV3.CALIBRATION or (self.view == AnalysisViewV3.TRACE) != bool(
            self.ref
        ):
            raise ValueError("invalid analysis view or reference")
        windows = {
            AnalysisViewV3.MARKET: ("day", "week"),
            AnalysisViewV3.PEERS: ("fy", "quarter", "ytd", "ttm"),
            AnalysisViewV3.FUNDAMENTALS: ("fy", "quarter", "ytd", "ttm"),
        }.get(self.view, ("",))
        if self.window and self.window not in windows:
            raise ValueError("invalid analysis window")
        return self.window or windows[0]


class PreviewQueryV3(FinanceV31):
    material_id: UUID
    body: LabPreviewV3
    parser_version: Literal["lab.v1"] = "lab.v1"
