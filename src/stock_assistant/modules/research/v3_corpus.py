"""Frozen, entirely synthetic evidence and independently labelled offline research cases."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from functools import cache
from typing import Literal, Self

from pydantic import AwareDatetime, ConfigDict, Field, TypeAdapter, model_validator

from stock_assistant.common.runtime_resources import runtime_resource_path
from stock_assistant.contracts.base import ContractModel, DecimalString


class _Fixture(ContractModel):
    model_config = ConfigDict(frozen=True, str_strip_whitespace=True, str_min_length=1)


class DisclosureCellV3(_Fixture):
    evidence_id: str
    label: str
    period: str
    row_idx: int = Field(ge=0)
    col_idx: int = Field(ge=1)
    value: DecimalString


class DisclosurePageV3(_Fixture):
    page_no: int = Field(ge=1)
    section: str
    table_id: str
    # Empty header and absent unit on page 15 are intentional raw extraction inputs.
    header: tuple[str, ...]
    unit: Literal["百万元"] | None
    cells: tuple[DisclosureCellV3, ...] = Field(min_length=1)


class SyntheticDisclosureV3(_Fixture):
    schema_version: Literal["3.0"]
    data_authenticity: Literal["synthetic_demo"]
    source_id: Literal["synthetic-disclosures"]
    document_id: str
    document_key: str
    title: str
    company_id: str
    ticker: str
    display_name: str
    aliases: tuple[str, ...]
    period: str
    period_start: date
    period_end: date
    fiscal_year_end: Literal["12-31", "03-31"]
    scope: Literal["consolidated", "parent_only"]
    currency: Literal["CNY"]
    disclosed_at: AwareDatetime
    known_at: AwareDatetime
    revision_no: int = Field(ge=1)
    supersedes: str | None = None
    revision_note: str | None = None
    variant: Literal["standard", "negative_profit"] = "standard"
    pages: tuple[DisclosurePageV3, ...] = Field(min_length=1)
    missing_disclosures: tuple[str, ...]

    def cell(self, key: str) -> DisclosureCellV3:
        """Look up a document-local evidence key, preserving the globally unique ID."""
        for page in self.pages:
            for cell in page.cells:
                if cell.evidence_id == f"{self.document_id}:{key}":
                    return cell
        raise KeyError(key)

    @property
    def net_profit(self) -> Decimal:
        return self.cell("profit").value

    @property
    def operating_cash_flow(self) -> Decimal:
        return self.cell("cash").value


class BenchmarkCalculationV3(_Fixture):
    operator: Literal["difference", "ratio_percent", "ratio_delta_pp", "sum"]
    operand_evidence_ids: tuple[str, ...] = Field(min_length=2)
    result: DecimalString
    unit: Literal["百万元", "%", "百分点"]


class AnnualReviewCaseV3(_Fixture):
    """Frozen answer key for the positive-profit precondition and inclusive threshold."""

    document_id: str
    established_at: AwareDatetime
    threshold: DecimalString
    prior_probability: DecimalString
    expected_ruling: Literal["satisfied", "not_applicable"]
    expected_brier_error: DecimalString | None
    still_unknown: str


ANNUAL_REVIEW_CASES: tuple[AnnualReviewCaseV3, ...] = (
    AnnualReviewCaseV3(
        document_id="yc26fy",
        established_at=datetime.fromisoformat("2026-10-29T07:00:00Z"),
        threshold=Decimal("0.90"),
        prior_probability=Decimal("0.65"),
        expected_ruling="satisfied",
        expected_brier_error=Decimal("0.1225"),
        still_unknown="全年比率达标不能证明前三季度客户拖欠或回款放缓。",
    ),
    AnnualReviewCaseV3(
        document_id="yc26loss",
        established_at=datetime.fromisoformat("2026-10-29T07:00:00Z"),
        threshold=Decimal("0.90"),
        prior_probability=Decimal("0.65"),
        expected_ruling="not_applicable",
        expected_brier_error=None,
        still_unknown="全年净利润非正。不能据此判断前三季度回款原因。",
    ),
)


class BenchmarkItemV3(_Fixture):
    schema_version: Literal["3.0"]
    data_authenticity: Literal["synthetic_demo"]
    item_id: str
    split: Literal["debug", "holdout"]
    category: Literal[
        "source_location",
        "cross_table_calc",
        "anomaly_attribution",
        "peer_comparison",
        "event_correction",
        "insufficient_data_or_rights",
    ]
    company_id: str
    question: str
    as_of: AwareDatetime
    allowed_sources: tuple[str, ...] = Field(min_length=1)
    answerable: bool
    required_atomic_facts: tuple[str, ...] = Field(min_length=1)
    required_evidence_ids: tuple[str, ...] = Field(min_length=1)
    required_calculations: tuple[BenchmarkCalculationV3, ...]
    acceptable_alternatives: tuple[str, ...]
    mandatory_unknowns: tuple[str, ...]

    @model_validator(mode="after")
    def check_bounds(self) -> Self:
        if not self.answerable and not self.mandatory_unknowns:
            raise ValueError("unanswerable cases must specify the missing information")
        for computation in self.required_calculations:
            if not set(computation.operand_evidence_ids).issubset(self.required_evidence_ids):
                raise ValueError("every required operand needs a citation")
        return self


@cache
def load_disclosures() -> tuple[SyntheticDisclosureV3, ...]:
    """Return all revisions and alternative outcomes for fixture inspection only."""
    path = runtime_resource_path("research_v3/disclosures.v3.json")
    return TypeAdapter(tuple[SyntheticDisclosureV3, ...]).validate_json(path.read_bytes())


def visible_disclosures(
    as_of: datetime, *, negative_profit: bool = False
) -> tuple[SyntheticDisclosureV3, ...]:
    """Select the current revision at the cutoff, never mixing annual scenarios."""
    if as_of.utcoffset() is None:
        raise ValueError("as_of must include a timezone")
    current: dict[str, SyntheticDisclosureV3] = {}
    for doc in load_disclosures():
        if doc.disclosed_at > as_of or doc.known_at > as_of:
            continue
        if doc.company_id == "demo-yuanchuan" and doc.period == "2026FY":
            if (doc.variant == "negative_profit") != negative_profit:
                continue
        prior = current.get(doc.document_key)
        if prior is None or prior.revision_no < doc.revision_no:
            current[doc.document_key] = doc
    return tuple(current.values())


@cache
def load_benchmark() -> tuple[BenchmarkItemV3, ...]:
    """Load labels separately so ordinary evidence retrieval never imports answers."""
    path = runtime_resource_path("research_v3/benchmark.v3.json")
    return TypeAdapter(tuple[BenchmarkItemV3, ...]).validate_json(path.read_bytes())


def annual_disclosure(
    company: str, period: str, as_of: datetime, *, negative_profit: bool = False
) -> SyntheticDisclosureV3 | None:
    """Choose the scenario before selecting the latest revision visible at the cutoff."""
    return next(
        (
            doc
            for doc in visible_disclosures(as_of, negative_profit=negative_profit)
            if doc.company_id == company and doc.period == period and doc.scope == "consolidated"
        ),
        None,
    )
