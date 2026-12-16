"""Frozen v3 research workbench wire contracts, independent of the v2 skill catalogue."""

from __future__ import annotations

import base64
from decimal import Decimal
from fractions import Fraction
from ipaddress import ip_address
from math import prod
from typing import Annotated, Literal, Self, get_args
from uuid import UUID

from pydantic import (
    AwareDatetime,
    Field,
    HttpUrl,
    StrictBool,
    StrictInt,
    StringConstraints,
    model_validator,
)
from pydantic_core import PydanticCustomError

from stock_assistant.contracts.base import ContractModel, DecimalString
from stock_assistant.contracts.research_skills import ResearchSkillId

PositiveInt = Annotated[StrictInt, Field(gt=0)]
NonNegativeInt = Annotated[StrictInt, Field(ge=0)]
Text = Annotated[str, StringConstraints(min_length=1, pattern=r"\S")]
Ref = Annotated[Text, Field(max_length=256)]
Units = Annotated[DecimalString, Field(ge=0)]
Probability = Annotated[DecimalString, Field(ge=0, le=1)]
PluginIdV3 = Literal[
    "instrument-directory",
    "filings-disclosures",
    "financials-market",
    "material-reader",
    "governed-web",
    "calc-visualization",
    "history-hypotheses",
    "report-delivery",
]
PLUGIN_IDS: tuple[PluginIdV3, ...] = get_args(PluginIdV3)
SourcePolicyV3 = Literal[
    "official_disclosures_only", "attachments_only", "authorized_all", "custom"
]
ResearchDepthV3 = Literal["quick", "standard", "deep"]
OutputLayoutV3 = Literal["one_page", "full", "comparison_table"]
OutputStyleV3 = Literal["plain", "professional"]
ExecutionStatusV3 = Literal["queued", "running", "paused", "succeeded", "cancelled", "failed"]
CompletenessStatusV3 = Literal["pending", "full", "partial", "insufficient_evidence"]
ModelExecutionModeV3 = Literal["live_astra", "offline_deterministic"]
DataAuthenticityLabelV3 = Literal["licensed_real", "synthetic_demo", "dev_only_unverified"]


class V3Contract(ContractModel):
    schema_version: Literal["3.0"] = "3.0"


class V3PermissionSet(V3Contract):
    allow_raw_disclosure_text: StrictBool
    allow_external_model_export: StrictBool
    allow_governed_web: StrictBool
    enabled_plugin_ids: list[PluginIdV3]

    @model_validator(mode="after")
    def unique_plugins(self) -> Self:
        if len(set(self.enabled_plugin_ids)) != len(self.enabled_plugin_ids):
            raise ValueError("duplicate plugin grant")
        return self


class V3PersonaSummary(V3Contract):
    actor_id: Ref
    display_name: Text
    permissions: V3PermissionSet


class AuthStatusV3(V3Contract):
    auth_mode: Literal["local_workbench", "access_key", "oidc"]
    authenticated: StrictBool
    persona: V3PersonaSummary | None = None
    device_bound_until: AwareDatetime | None = None


class AuthLoginRequestV3(V3Contract):
    access_key: Ref = Field(repr=False)
    device_id: Ref
    device_name: Ref


DevicePolicyV3 = Literal["rebind_on_key", "strict_lock"]


class AdminKeyOperationRequestV3(V3Contract):
    action: Literal["list", "create", "revoke", "activate", "unbind_devices", "delete"]
    key_id: UUID | None = None
    label: Ref | None = None
    max_devices: StrictInt = Field(default=1, ge=1, le=10)
    device_policy: DevicePolicyV3 = "rebind_on_key"
    expires_in_days: PositiveInt | None = Field(default=None, le=36500)

    @model_validator(mode="after")
    def require_target(self) -> Self:
        if self.action == "create" and not self.label:
            raise ValueError("label is required for creation")
        if self.action not in ("create", "list") and self.key_id is None:
            raise ValueError("key_id is required for this operation")
        return self


class BoundDeviceV3(V3Contract):
    device_name: Text
    bound_at: AwareDatetime
    last_seen_at: AwareDatetime
    expires_at: AwareDatetime


class AccessKeySummaryV3(V3Contract):
    key_id: UUID
    key_prefix: Text
    label: Text
    actor_id: Ref
    status: Literal["active", "revoked"]
    max_devices: PositiveInt
    device_policy: DevicePolicyV3
    bound_device_count: NonNegativeInt
    bound_devices: list[BoundDeviceV3]
    created_at: AwareDatetime
    last_used_at: AwareDatetime | None
    expires_at: AwareDatetime | None


class AdminKeyOperationResultV3(V3Contract):
    keys: list[AccessKeySummaryV3]
    issued_plaintext_key: Text | None = Field(default=None, repr=False)


class V3PersonaSwitchRequest(V3Contract):
    actor_id: Ref


class V3PersonaSwitchResult(V3Contract):
    persona: V3PersonaSummary
    access_token: Text = Field(repr=False)
    expires_at: AwareDatetime


class V3PermissionPatchRequest(V3Contract):
    allow_raw_disclosure_text: StrictBool | None = None
    allow_external_model_export: StrictBool | None = None
    allow_governed_web: StrictBool | None = None
    enabled_plugin_ids: list[PluginIdV3] | None = None

    @model_validator(mode="after")
    def require_change(self) -> Self:
        fields = self.model_fields_set - {"schema_version"}
        if not fields or any(getattr(self, field) is None for field in fields):
            raise ValueError("supply at least one non-null permission change")
        ids = self.enabled_plugin_ids or []
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate plugin grant")
        return self


class InstrumentResolveCandidateV3(V3Contract):
    ref: Ref
    display_name: Text
    ticker: Ref | None = None
    kind: Literal["instrument", "industry", "macro"]
    matched_alias: Text
    data_authenticity: DataAuthenticityLabelV3


class PeriodAndUnitHintV3(V3Contract):
    original_text: Text
    resolved_period: Ref | None = None
    unit: Ref | None = None
    multiplier: Annotated[DecimalString, Field(gt=0)] | None = None

    @model_validator(mode="after")
    def resolved(self) -> Self:
        if not (self.unit or self.resolved_period) or (self.multiplier and not self.unit):
            raise ValueError("a resolved period or unit is required")
        return self


class InputResolutionResultV3(V3Contract):
    as_of: AwareDatetime
    candidates: list[InstrumentResolveCandidateV3]
    hints: list[PeriodAndUnitHintV3]
    needs_confirmation: StrictBool


class MethodDetailSpecV3(V3Contract):
    applicable_when: list[Text] = Field(min_length=1)
    prohibited_when: list[Text] = Field(min_length=1)
    minimum_evidence: list[Text] = Field(min_length=1)
    allowed_tools: list[Ref]
    output_requirements: list[Text] = Field(min_length=1)
    stop_conditions: list[Text] = Field(min_length=1)
    positive_example: Text
    negative_example: Text


class MethodCatalogItemV3(V3Contract):
    method_id: Ref
    display_name: Text
    purpose: Text
    version: Ref
    legacy_skill_ids: list[ResearchSkillId]
    tool_status: Literal["available", "unavailable", "blocked"]
    detail: MethodDetailSpecV3


class MethodCatalogV3(V3Contract):
    items: list[MethodCatalogItemV3]
    output_preferences: list[ResearchSkillId] = Field(default_factory=list)

    @model_validator(mode="after")
    def complete_mapping(self) -> Self:
        mapped = [skill for item in self.items for skill in item.legacy_skill_ids]
        mapped.extend(self.output_preferences)
        if set(mapped) != set(ResearchSkillId) or len(mapped) != len(set(mapped)):
            raise ValueError("each legacy skill needs exactly one mapping")
        if len({item.method_id for item in self.items}) != len(self.items):
            raise ValueError("duplicate method")
        return self


class MethodExecutionLedgerItemV3(V3Contract):
    method_id: Ref
    version: Ref
    loaded: StrictBool
    invoked: StrictBool
    verified: StrictBool
    tool_result_refs: list[Ref] = Field(default_factory=list)
    bound_refs: list[Ref] = Field(default_factory=list)
    skipped_reason: Text | None = None
    failed_reason: Text | None = None

    @model_validator(mode="after")
    def execution_order(self) -> Self:
        if self.invoked and (not self.loaded or self.skipped_reason):
            raise ValueError("only loaded, non-skipped methods may be invoked")
        if self.verified and not (
            self.invoked and self.tool_result_refs and self.bound_refs and not self.failed_reason
        ):
            raise ValueError("verification requires successful tool results and report bindings")
        return self


class MethodPreferencesV3(V3Contract):
    required: list[Ref] = Field(default_factory=list)
    auto_enabled: StrictBool = True
    excluded: list[Ref] = Field(default_factory=list)

    @model_validator(mode="after")
    def disjoint(self) -> Self:
        ids = self.required + self.excluded
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate or excluded required method")
        return self


class OutputPreferenceV3(V3Contract):
    layout: OutputLayoutV3 = "one_page"
    style: OutputStyleV3 = "plain"
    language: Literal["zh-CN"] = "zh-CN"


class PresetDefinitionV3(V3Contract):
    preset_id: Ref
    name: Text
    default_question: Text
    suggested_methods: list[Text] = Field(min_length=1)
    preferred_result: Text
    output: OutputPreferenceV3


class ResearchTemplateUpsertV3(V3Contract):
    """Only reusable options cross this boundary. No body, grants or attachment IDs."""

    name: Annotated[Text, Field(max_length=100)]
    preset_id: Ref | None = None
    source_policy: SourcePolicyV3
    allowed_sources: list[Ref] = Field(default_factory=list)
    method_preferences: MethodPreferencesV3
    depth: ResearchDepthV3
    output: OutputPreferenceV3


class ResearchTemplateV3(ResearchTemplateUpsertV3):
    template_id: UUID
    updated_at: AwareDatetime
    invalid_reasons: list[Text] = Field(default_factory=list)


class ResearchTemplatePageV3(V3Contract):
    items: list[ResearchTemplateV3]
    next_cursor: Ref | None = None


class PluginStatusV3(V3Contract):
    plugin_id: PluginIdV3
    purpose: Text
    required_data: list[Text]
    reference_cost_units: Units
    last_call_status: Literal["never", "succeeded", "failed", "blocked"]
    failure_reason: Text | None = None
    enabled: StrictBool


class PluginPatchRequestV3(V3Contract):
    enabled: StrictBool


class PluginCatalogV3(V3Contract):
    items: list[PluginStatusV3] = Field(min_length=8, max_length=8)

    @model_validator(mode="after")
    def complete(self) -> Self:
        if {item.plugin_id for item in self.items} != set(PLUGIN_IDS):
            raise ValueError("all eight P0 plugins are required")
        return self


class BudgetTierCapsV3(V3Contract):
    per_task_limit: Units
    daily_limit: Units
    monthly_limit: Units
    tracking_limit: Units


class BudgetUsageSummaryV3(V3Contract):
    caps: BudgetTierCapsV3
    limit_units: Units
    settled_units: Units
    reserved_units: Units
    ambiguous_hold_units: Units
    utilization_ratio: Units
    warning_80pct: StrictBool

    @model_validator(mode="after")
    def reconcile(self) -> Self:
        used = self.settled_units + self.reserved_units + self.ambiguous_hold_units
        ratio = used / self.limit_units if self.limit_units else Decimal(1)
        if ratio != self.utilization_ratio or self.warning_80pct != (ratio >= Decimal("0.8")):
            raise ValueError("budget usage must include reservations and ambiguous charges")
        return self


class StorageDeduplicationLedgerV3(V3Contract):
    canonical_disclosure_revisions: NonNegativeInt
    duplicate_canonical_copies: NonNegativeInt
    canonical_vectors: NonNegativeInt
    duplicate_same_encoder_vectors: NonNegativeInt
    active_session_bindings: NonNegativeInt
    pending_purge_items: NonNegativeInt
    logical_bytes: NonNegativeInt
    deduplication_ratio: Probability | None = None


MaterialKindV3 = Literal["pdf", "xlsx", "csv", "png", "jpeg", "public_url"]
MAX_FILE_BYTES = 20 * 1024**2
MAX_TOTAL_BYTES = 50 * 1024**2


class MaterialSelectionScopeV3(V3Contract):
    selected_pages: list[PositiveInt] = Field(default_factory=list)
    selected_sheets: list[Ref] = Field(default_factory=list)

    @model_validator(mode="after")
    def valid_selection(self) -> Self:
        if self.selected_pages and self.selected_sheets:
            raise ValueError("select pages or sheets, not both")
        if len(set(self.selected_pages)) != len(self.selected_pages) or len(
            set(self.selected_sheets)
        ) != len(self.selected_sheets):
            raise ValueError("duplicate selection")
        return self


class LowConfidenceExtractWarningV3(V3Contract):
    location: Text
    extracted_text: Text
    confidence: Probability
    verified: StrictBool = False


class MaterialUploadRequestV3(V3Contract):
    kind: MaterialKindV3
    filename: Ref | None = None
    content_base64: str | None = Field(default=None, repr=False)
    public_url: HttpUrl | None = None
    selection: MaterialSelectionScopeV3 | None = None

    @model_validator(mode="after")
    def valid_source(self) -> Self:
        if self.kind == "public_url":
            if (
                not self.public_url
                or self.public_url.username
                or self.public_url.password
                or self.content_base64 is not None
            ):
                raise ValueError("expected a public URL without credentials or file bytes")
            host = (self.public_url.host or "").strip("[]").rstrip(".")
            try:
                address = ip_address(host)
            except ValueError:
                if "." not in host or host.endswith((".localhost", ".local", ".internal")):
                    raise ValueError("a public host is required") from None
            else:
                if not address.is_global or address.is_multicast:
                    raise ValueError("a public address is required")
        elif self.public_url or not self.filename or not self.content_base64:
            raise ValueError("file uploads require a filename and base64 content")
        elif (
            len(self.content_base64) > 4 * ((MAX_FILE_BYTES + 2) // 3)
            or len(base64.b64decode(self.content_base64, validate=True)) > MAX_FILE_BYTES
        ):
            raise PydanticCustomError("payload_too_large", "file exceeds 20 MiB")
        if self.selection:
            if self.selection.selected_pages and self.kind != "pdf":
                raise ValueError("page selection requires a PDF")
            if self.selection.selected_sheets and self.kind != "xlsx":
                raise ValueError("worksheet selection requires XLSX")
        return self


class UserMaterialV3(V3Contract):
    material_id: UUID
    kind: MaterialKindV3
    display_name: Text
    size_bytes: NonNegativeInt = Field(le=MAX_FILE_BYTES)
    trust: Literal["UNTRUSTED_USER_MATERIAL"] = "UNTRUSTED_USER_MATERIAL"
    status: Literal["pending", "ready", "partial", "failed"]
    selection: MaterialSelectionScopeV3 | None = None
    skipped_ranges: list[Text]
    low_confidence_cells: list[LowConfidenceExtractWarningV3]
    error: Text | None = None
    expires_at: AwareDatetime


class MaterialListV3(V3Contract):
    items: list[UserMaterialV3]
    next_cursor: Ref | None = None


class TranscriptionRequestV3(V3Contract):
    duration_seconds: Annotated[DecimalString, Field(gt=0, le=300)]
    audio_base64: Text | None = Field(default=None, repr=False)
    test_frame: Text | None = Field(default=None, repr=False)

    @model_validator(mode="after")
    def single_input(self) -> Self:
        if bool(self.audio_base64) == bool(self.test_frame):
            raise ValueError("provide one recording or deterministic test frame")
        if self.audio_base64:
            base64.b64decode(self.audio_base64, validate=True)
        return self


class TranscriptionHighlightV3(V3Contract):
    kind: Literal["entity", "ticker", "period", "unit"]
    start: NonNegativeInt
    end: PositiveInt
    text: Text
    alternatives: list[Text] = Field(default_factory=list)


class TranscriptionResultV3(V3Contract):
    text: Text
    elapsed_ms: NonNegativeInt
    highlights: list[TranscriptionHighlightV3]

    @model_validator(mode="after")
    def aligned(self) -> Self:
        for h in self.highlights:
            if h.end > len(self.text) or self.text[h.start : h.end] != h.text:
                raise ValueError("highlight offsets do not match transcript")
        return self


class ResearchSubjectRefV3(V3Contract):
    kind: Literal["instrument", "industry", "macro"]
    ref: Ref
    display_name: Text


class ResearchRequestCreateV3(V3Contract):
    question: Text
    subjects: list[ResearchSubjectRefV3] = Field(default_factory=list, max_length=3)
    preset_id: Ref | None = None
    template_id: UUID | None = None
    source_policy: SourcePolicyV3 = "official_disclosures_only"
    allowed_sources: list[Ref] = Field(default_factory=list)
    method_preferences: MethodPreferencesV3 = Field(
        default_factory=lambda: MethodPreferencesV3(schema_version="3.0")
    )
    depth: ResearchDepthV3 = "standard"
    output: OutputPreferenceV3 = Field(
        default_factory=lambda: OutputPreferenceV3(schema_version="3.0")
    )
    material_refs: list[UUID] = Field(default_factory=list, max_length=5)
    as_of: AwareDatetime | None = None
    budget_limit_units: Units | None = None
    conflict_resolution: Ref | None = None
    execution_mode_preference: Literal["auto", "offline_deterministic", "live_astra"] = "auto"

    @model_validator(mode="after")
    def unique_scope(self) -> Self:
        if len({s.ref for s in self.subjects}) != len(self.subjects) or len(
            set(self.material_refs)
        ) != len(self.material_refs):
            raise ValueError("duplicate subject or material")
        if self.source_policy == "custom" and not self.allowed_sources:
            raise ValueError("custom policy requires allowed sources")
        if self.source_policy == "attachments_only" and self.allowed_sources:
            raise ValueError("attachment-only requests cannot enable external sources")
        return self

    def validate_materials(self, materials: list[UserMaterialV3]) -> None:
        """Apply after resolving references under the authenticated owner."""
        if len(materials) != len(self.material_refs) or {m.material_id for m in materials} != set(
            self.material_refs
        ):
            raise ValueError("unresolved material references")
        if sum(m.size_bytes for m in materials) > MAX_TOTAL_BYTES:
            raise ValueError("combined materials exceed 50 MiB")


class InputConflictOptionV3(V3Contract):
    resolution: Ref
    label: Text
    source_policy: SourcePolicyV3


class ResearchPreflightResultV3(V3Contract):
    requires_confirmation: StrictBool
    options: list[InputConflictOptionV3]
    reason: Text | None = None

    @model_validator(mode="after")
    def check_choices(self) -> Self:
        if self.requires_confirmation:
            if not self.reason or len({o.resolution for o in self.options}) < 2:
                raise ValueError("a conflict needs an explanation and distinct choices")
        elif self.options:
            raise ValueError("unexpected conflict options")
        return self


class ResearchSessionAcceptedV3(V3Contract):
    session_id: UUID
    run_id: UUID
    job_id: UUID
    status_url: Text
    events_url: Text


class PartialFindingPreviewV3(V3Contract):
    summary: Text
    evidence_ids: list[Ref] = Field(min_length=1)
    open_questions: list[Text]


class ResearchSessionViewV3(V3Contract):
    session_id: UUID
    run_id: UUID
    job_id: UUID
    request: ResearchRequestCreateV3
    as_of: AwareDatetime
    created_at: AwareDatetime
    expires_at: AwareDatetime
    execution_status: ExecutionStatusV3
    completeness_status: CompletenessStatusV3
    hypothesis_count: NonNegativeInt
    directive_version: PositiveInt
    lease_epoch: NonNegativeInt
    last_seq: NonNegativeInt
    in_flight_count: NonNegativeInt
    budget: BudgetUsageSummaryV3
    model_mode: ModelExecutionModeV3
    data_authenticity: DataAuthenticityLabelV3
    partial_findings: list[PartialFindingPreviewV3]
    latest_report_version: PositiveInt | None = None
    parent_session_id: UUID | None = None
    parent_report_version: PositiveInt | None = None


class ResearchSessionPageV3(V3Contract):
    items: list[ResearchSessionViewV3]
    next_cursor: Ref | None = None


class WorkbenchBootstrapV3(V3Contract):
    actor_id: Ref
    display_name: Text
    permissions: V3PermissionSet
    mode: Literal["offline_deterministic", "live_astra", "hybrid_synthetic"]
    presets: list[PresetDefinitionV3] = Field(min_length=7, max_length=7)
    recent_unfinished: list[ResearchSessionViewV3]
    due_hypothesis_count: NonNegativeInt
    budget: BudgetUsageSummaryV3

    @model_validator(mode="after")
    def distinct_presets(self) -> Self:
        if len({p.preset_id for p in self.presets}) != 7:
            raise ValueError("seven unique presets are required")
        return self


RunEventKindV3 = Literal[
    "queued",
    "status_changed",
    "directive_changed",
    "tool_started",
    "tool_completed",
    "tool_failed",
    "finding_verified",
    "budget_warning",
    "report_published",
    "completed",
    "failed",
    "cancelled",
]


class RunEventV3(V3Contract):
    session_id: UUID
    run_id: UUID
    seq: PositiveInt
    kind: RunEventKindV3
    occurred_at: AwareDatetime
    summary: Annotated[Text, Field(max_length=1000)]
    tool_result_refs: list[Ref] = Field(default_factory=list)
    evidence_ids: list[Ref] = Field(default_factory=list)
    execution_status: ExecutionStatusV3 | None = None


class RunEventPageV3(V3Contract):
    items: list[RunEventV3]
    last_seq: NonNegativeInt
    has_more: StrictBool

    @model_validator(mode="after")
    def ordered(self) -> Self:
        seqs = [item.seq for item in self.items]
        if (
            (self.has_more and not seqs)
            or seqs != sorted(set(seqs))
            or (seqs and seqs[-1] != self.last_seq)
            or len({e.session_id for e in self.items}) > 1
        ):
            raise ValueError("events must advance one session cursor monotonically")
        return self


SessionOperationKindV3 = Literal[
    "supplement", "pause", "resume", "finish_with_current", "cancel", "retry", "fork_scope"
]


class SessionOperationRequestV3(V3Contract):
    operation: SessionOperationKindV3
    expected_directive_version: PositiveInt
    instruction: Text | None = None
    subjects: list[ResearchSubjectRefV3] | None = Field(default=None, max_length=3)
    as_of: AwareDatetime | None = None

    @model_validator(mode="after")
    def operation_scope(self) -> Self:
        if (self.operation == "fork_scope") != (
            self.as_of is not None or self.subjects is not None
        ):
            raise ValueError("scope changes require a fork")
        if (self.operation == "supplement") != (self.instruction is not None):
            raise ValueError("only supplement takes a new instruction")
        return self


class SessionOperationResultV3(V3Contract):
    operation: SessionOperationKindV3
    session: ResearchSessionViewV3
    fork: ResearchSessionAcceptedV3 | None = None


StatementCategoryV3 = Literal["fact", "calculation", "inference", "hypothesis", "unknown"]
ChartKindV3 = Literal[
    "waterfall", "line_bar", "horizontal_peer", "stacked_bar", "event_timeline", "calibration"
]


class BoundValueV3(V3Contract):
    label: Text
    value: DecimalString | None
    unit: Ref
    period: Ref
    evidence_ids: list[Ref] = Field(default_factory=list)
    calculation_id: Ref | None = None

    @model_validator(mode="after")
    def bound(self) -> Self:
        if self.value is not None and not (self.evidence_ids or self.calculation_id):
            raise ValueError("numeric values require evidence or a calculation")
        return self


class HeadlineMetricCardV3(BoundValueV3):
    metric_id: Ref
    direction: Literal["up", "down", "flat", "unknown"]
    value: DecimalString


class Summary30sV3(V3Contract):
    headline: Text
    core_answer: Text
    metrics: list[HeadlineMetricCardV3] = Field(max_length=3)
    counter_evidence_or_gap: Text
    next_step: Text


class ChartDataPointV3(BoundValueV3):
    chart_point_id: Ref
    is_missing: StrictBool = False
    is_corrected: StrictBool = False
    incomparable_reason: Text | None = None
    series: Ref | None = None
    known_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def missing(self) -> Self:
        if self.value is None and not (self.is_missing or self.incomparable_reason):
            raise ValueError("missing points must be null and marked as missing")
        if self.is_missing and self.value is not None:
            raise ValueError("missing points cannot carry numbers")
        return self


class AccessibleTableColumnV3(V3Contract):
    key: Ref
    label: Text
    unit: Ref | None = None


class AccessibleTableRowV3(V3Contract):
    """The value column contains the exact plotted decimal string or null."""

    chart_point_id: Ref
    cells: dict[Ref, str | None] = Field(min_length=1)


class ControlledChartSpecV3(V3Contract):
    chart_id: Ref
    kind: ChartKindV3
    takeaway: Text
    unit: Ref
    source: Text
    points: list[ChartDataPointV3] = Field(min_length=1)
    columns: list[AccessibleTableColumnV3] = Field(min_length=1)
    rows: list[AccessibleTableRowV3] = Field(min_length=1)
    support: Text
    alternative_explanation: Text
    residual_delta: DecimalString | None = None
    sample_size: NonNegativeInt | None = None
    suppress_historical_band: StrictBool = False
    market_structure: StrictBool = False

    @model_validator(mode="after")
    def display_integrity(self) -> Self:
        ids = [p.chart_point_id for p in self.points]
        keys = {column.key for column in self.columns}
        if (
            len(keys) != len(self.columns)
            or len(set(ids)) != len(ids)
            or ids != [row.chart_point_id for row in self.rows]
        ):
            raise ValueError("accessible rows must correspond to unique chart points")
        if any(set(row.cells) != keys for row in self.rows):
            raise ValueError("accessible row columns do not match")
        if "value" not in keys or any(
            row.cells["value"] != (str(point.value) if point.value is not None else None)
            for row, point in zip(self.rows, self.points, strict=True)
        ):
            raise ValueError("accessible value cells must reproduce the plotted values")
        if self.kind == "waterfall":
            values = [Fraction(point.value) for point in self.points if point.value is not None]
            if (
                len(values) < 2
                or len(values) != len(ids)
                or self.residual_delta is None
                or sum(values[:-1]) + Fraction(self.residual_delta) != values[-1]
            ):
                raise ValueError(
                    "waterfall start, contributions and explicit residual must reconcile to end"
                )
        if (self.kind == "calibration" or self.market_structure) and self.sample_size is None:
            raise ValueError("market and calibration charts require a sample size")
        if (
            self.sample_size is not None
            and self.sample_size < 50
            and not self.suppress_historical_band
        ):
            raise ValueError("historical bands require at least 50 observations")
        return self


class ReportClaimItemV3(V3Contract):
    claim_id: Ref
    category: StatementCategoryV3
    text: Text
    evidence_ids: list[Ref] = Field(default_factory=list)
    calculation_id: Ref | None = None
    bound_numbers: list[DecimalString] = Field(default_factory=list)
    direction: Literal["up", "down", "flat", "unknown"] = "unknown"
    alternative_explanation: Text | None = None
    known_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def grounded(self) -> Self:
        if self.category == "fact" and not (self.evidence_ids and self.known_at):
            raise ValueError("facts require timestamped evidence")
        if self.category == "calculation" and not self.calculation_id:
            raise ValueError("calculations require a trace")
        if self.category == "inference" and not (
            self.evidence_ids and self.alternative_explanation
        ):
            raise ValueError("inferences require evidence and an alternative")
        return self


class CalculationTraceV3(V3Contract):
    calculation_id: Ref
    operator: Literal[
        "add",
        "subtract",
        "multiply",
        "divide",
        "ratio",
        "percentage_point_change",
        "sum",
        "brier",
        "convert",
    ]
    operand_evidence_ids: list[Ref] = Field(min_length=1)
    operands: list[DecimalString] = Field(min_length=1)
    unit: Ref
    period: Ref
    scope: Ref
    result: DecimalString | None = None
    numerator: StrictInt | None = None
    denominator: PositiveInt | None = None

    @model_validator(mode="after")
    def exact_result(self) -> Self:
        if len(self.operands) != len(self.operand_evidence_ids):
            raise ValueError("bind each operand to evidence")
        if (self.numerator is None) != (self.denominator is None) or (
            self.result is None and self.numerator is None
        ):
            raise ValueError("supply a decimal or a complete rational")
        if (
            self.numerator is not None
            and self.denominator is not None
            and self.result is not None
            and Fraction(self.numerator, self.denominator) != Fraction(self.result)
        ):
            raise ValueError("decimal and rational results disagree")
        if self.operator in {"divide", "ratio"} and (
            len(self.operands) != 2 or self.operands[1] == 0
        ):
            raise ValueError("invalid divisor")
        values = [Fraction(v) for v in self.operands]
        if self.operator not in {"sum", "multiply", "add"} and len(values) != 2:
            raise ValueError("binary operator requires two operands")
        if self.operator in {"divide", "ratio"}:
            expected = values[0] / values[1]
            if self.operator == "ratio" and self.unit == "%":
                expected *= 100
        elif self.operator in {"sum", "add"}:
            expected = sum(values, Fraction())
        elif self.operator in {"multiply", "convert"}:
            expected = prod(values, start=Fraction(1))
        elif self.operator == "brier":
            expected = (values[0] - values[1]) ** 2
        else:
            expected = values[0] - values[1]
        if self.result is not None and Fraction(self.result) != expected:
            raise ValueError("decimal result does not match operands")
        if (
            self.numerator is not None
            and self.denominator is not None
            and Fraction(self.numerator, self.denominator) != expected
        ):
            raise ValueError("rational result does not match operands")
        return self


class QualityDimensionScoreV3(V3Contract):
    dimension: Ref
    required: StrictBool = True
    score: DecimalString | None
    unscored_reason: Text | None = None

    @model_validator(mode="after")
    def unscored(self) -> Self:
        if (self.score is None) != bool(self.unscored_reason):
            raise ValueError("only unscored dimensions require a reason")
        return self


class ReportSectionV3(V3Contract):
    anchor: Ref
    title: Text
    plain_blocks: list[ReportClaimItemV3] = Field(min_length=1)
    professional_blocks: list[ReportClaimItemV3] = Field(min_length=1)

    @model_validator(mode="after")
    def same_bindings(self) -> Self:
        if [b.model_dump(exclude={"text"}) for b in self.plain_blocks] != [
            b.model_dump(exclude={"text"}) for b in self.professional_blocks
        ]:
            raise ValueError(
                "both styles must use identical claims, numbers, direction and citations"
            )
        return self


class ReportVersionV3(V3Contract):
    session_id: UUID
    version: PositiveInt
    parent_report_version: PositiveInt | None = None
    title: Text
    subjects: list[ResearchSubjectRefV3] = Field(max_length=3)
    scope: Text
    as_of: AwareDatetime
    model_mode: ModelExecutionModeV3
    model_id: Ref
    data_authenticity: DataAuthenticityLabelV3
    completeness_status: Literal["full", "partial", "insufficient_evidence"]
    summary_30s: Summary30sV3
    charts_3m: list[ControlledChartSpecV3] = Field(min_length=1, max_length=3)
    sections_full: list[ReportSectionV3] = Field(min_length=1)
    methods_ledger: list[MethodExecutionLedgerItemV3]
    calculations: list[CalculationTraceV3]
    quality_dimensions: list[QualityDimensionScoreV3] = Field(default_factory=list)
    total_score: DecimalString | None = None
    gaps: list[Text] = Field(default_factory=list)

    @model_validator(mode="after")
    def publishable(self) -> Self:
        if self.parent_report_version is not None and self.parent_report_version >= self.version:
            raise ValueError("parent version must precede this version")
        if len({c.chart_id for c in self.charts_3m}) != len(self.charts_3m):
            raise ValueError("duplicate chart")
        if len({d.dimension for d in self.quality_dimensions}) != len(self.quality_dimensions):
            raise ValueError("duplicate quality dimension")
        if self.total_score is not None and (
            not self.quality_dimensions
            or any(d.required and d.score is None for d in self.quality_dimensions)
        ):
            raise ValueError("required dimensions must be scored before publishing a total")
        if len({s.anchor for s in self.sections_full}) != len(self.sections_full):
            raise ValueError("section anchors must be unique")
        calculations = {c.calculation_id for c in self.calculations}
        if len(calculations) != len(self.calculations):
            raise ValueError("duplicate calculation")
        points = [p for chart in self.charts_3m for p in chart.points]
        claims = [b for section in self.sections_full for b in section.plain_blocks]
        timed: list[ChartDataPointV3 | ReportClaimItemV3] = [*points, *claims]
        bound: list[BoundValueV3 | ReportClaimItemV3] = [*timed, *self.summary_30s.metrics]
        if any(x.known_at and x.known_at > self.as_of for x in timed):
            raise ValueError("future evidence is not visible")
        if any(x.calculation_id and x.calculation_id not in calculations for x in bound):
            raise ValueError("unresolved calculation")
        return self


class MergedTableCellV3(V3Contract):
    row_idx: NonNegativeInt
    col_idx: NonNegativeInt
    page: PositiveInt
    text: str
    evidence_id: Ref | None = None


class MergedTablePreviewV3(V3Contract):
    title: Text
    inherited_header_rows: list[list[Text]]
    inherited_unit: Ref
    first_page: PositiveInt
    last_page: PositiveInt
    cells: list[MergedTableCellV3] = Field(min_length=1)
    highlighted_row_idx: NonNegativeInt
    highlighted_col_idx: NonNegativeInt

    @model_validator(mode="after")
    def valid_span(self) -> Self:
        coords = {(c.row_idx, c.col_idx) for c in self.cells}
        if (
            len(coords) != len(self.cells)
            or (self.highlighted_row_idx, self.highlighted_col_idx) not in coords
            or any(not self.first_page <= c.page <= self.last_page for c in self.cells)
        ):
            raise ValueError("invalid page span or highlighted cell")
        return self


class RevisionChainEntryV3(V3Contract):
    revision_no: PositiveInt
    disclosed_at: AwareDatetime
    known_at: AwareDatetime
    summary_of_change: Text
    previous_value: DecimalString | None
    corrected_value: DecimalString | None


class EvidenceDrilldownV3(V3Contract):
    evidence_id: Ref
    document_key: Ref
    document_version: Ref
    section_path: list[Text]
    page: PositiveInt | None = None
    as_of: AwareDatetime
    redacted: StrictBool
    redaction_reason: Text | None = None
    excerpt: Text | None = None
    table_preview: MergedTablePreviewV3 | None = None
    revision_chain: list[RevisionChainEntryV3]
    calculation_trace: CalculationTraceV3 | None = None

    @model_validator(mode="after")
    def visibility(self) -> Self:
        if self.redacted and (not self.redaction_reason or self.excerpt or self.table_preview):
            raise ValueError("redacted evidence must omit source content and explain why")
        revisions = [r.revision_no for r in self.revision_chain]
        if revisions != sorted(set(revisions)) or any(
            max(r.known_at, r.disclosed_at) > self.as_of for r in self.revision_chain
        ):
            raise ValueError("revision chain must be ordered and visible at cutoff")
        return self


FollowUpModeV3 = Literal["grounded_qa", "continue_investigation"]
QuickActionKindV3 = Literal[
    "explain", "view_evidence", "recalculate", "find_counter_evidence", "suggest_hypothesis"
]


class SelectionRefV3(V3Contract):
    claim_id: Ref | None = None
    metric_id: Ref | None = None
    chart_point_id: Ref | None = None

    @model_validator(mode="after")
    def one_selection(self) -> Self:
        if sum(bool(v) for v in (self.claim_id, self.metric_id, self.chart_point_id)) != 1:
            raise ValueError("select exactly one target")
        return self


class FollowUpQuestionRequestV3(V3Contract):
    mode: FollowUpModeV3
    report_version: PositiveInt
    question: Text
    selection_ref: SelectionRefV3 | None = None
    quick_action: QuickActionKindV3 | None = None
    additional_sources: list[Ref] = Field(default_factory=list)
    confirmed_budget_units: Units | None = None

    @model_validator(mode="after")
    def stay_grounded(self) -> Self:
        if self.mode == "grounded_qa" and (
            self.additional_sources or self.confirmed_budget_units is not None
        ):
            raise ValueError("grounded questions cannot authorize new tools")
        return self


class FollowUpQuestionResultV3(V3Contract):
    mode: FollowUpModeV3
    report_version: PositiveInt
    answer: Text
    evidence_ids: list[Ref]
    suggested_investigation: Text | None = None
    additional_scope: list[Text] = Field(default_factory=list)
    estimated_budget_units: Units | None = None
    accepted: ResearchSessionAcceptedV3 | None = None

    @model_validator(mode="after")
    def no_grounded_execution(self) -> Self:
        if self.mode == "grounded_qa" and (
            self.accepted or self.additional_scope or self.estimated_budget_units is not None
        ):
            raise ValueError("grounded answers cannot launch or budget an investigation")
        return self


class VersionDiffItemV3(V3Contract):
    kind: Literal[
        "added_evidence", "corrected_evidence", "metric", "judgment", "unresolved", "incomparable"
    ]
    description: Text
    before: str | None = None
    after: str | None = None
    evidence_ids: list[Ref]
    incomparable_reason: Text | None = None

    @model_validator(mode="after")
    def explain_incomparability(self) -> Self:
        if self.kind == "incomparable" and not self.incomparable_reason:
            raise ValueError("incomparable values require a reason")
        return self


class ReportVersionComparisonV3(V3Contract):
    base: PositiveInt
    target: PositiveInt
    items: list[VersionDiffItemV3]


ExportKindV3 = Literal["one_page_pdf", "full_report_pdf"]


class ExportRequestV3(V3Contract):
    report_version: PositiveInt
    export_kind: ExportKindV3
    preview_only: StrictBool


class ExportResultV3(ExportRequestV3):
    as_of: AwareDatetime
    scope: Text
    estimated_pages: PositiveInt
    evidence_appendix: list[Ref]
    export_id: UUID | None = None
    download_url: Text | None = None

    @model_validator(mode="after")
    def preview(self) -> Self:
        if self.preview_only != (self.export_id is None) or self.preview_only != (
            self.download_url is None
        ):
            raise ValueError("only completed exports have downloads")
        return self


HypothesisViewStatusV3 = Literal["pending", "needs_supplement", "verified", "stopped"]
HypothesisRulingV3 = Literal["satisfied", "unsatisfied", "needs_supplement", "not_applicable"]
ErrorAttributionCategoryV3 = Literal[
    "data_omission",
    "scope_misread",
    "logic_flaw",
    "regime_change",
    "calibration_drift",
    "unattributable",
]


class HypothesisCreateRequestV3(V3Contract):
    source_session_id: UUID
    source_report_version: PositiveInt
    previous_hypothesis_id: UUID | None = None
    proposition: Text
    metric_expression: Text
    comparison_operator: Literal[">=", "<=", ">", "<", "=="]
    threshold_value: DecimalString
    applicability_condition: Text
    trigger_kind: Literal["disclosure_event", "scheduled_date", "manual"]
    scheduled_at: AwareDatetime | None = None
    target_period: Ref
    ruling_sources: list[Ref] = Field(min_length=1)
    prior_probability: Probability | None = None
    evidence_ids: list[Ref] = Field(min_length=1)

    @model_validator(mode="after")
    def trigger_time(self) -> Self:
        if (self.trigger_kind == "scheduled_date") != (self.scheduled_at is not None):
            raise ValueError("only scheduled triggers require a date")
        return self


class PostMortemFourColumnV3(V3Contract):
    prior_basis: Text
    new_disclosures: Text
    what_changed: Text
    still_unknown: Text


class HypothesisReviewRecordV3(V3Contract):
    review_id: UUID
    hypothesis_id: UUID
    rule_version: PositiveInt
    source_revision_hash: Ref
    reviewed_at: AwareDatetime
    ruling: HypothesisRulingV3
    post_mortem: PostMortemFourColumnV3
    brier_error: Probability | None = None
    error_attribution: ErrorAttributionCategoryV3 | None = None
    evidence_ids: list[Ref]
    change_reason: Text | None = None

    @model_validator(mode="after")
    def binary_only(self) -> Self:
        if self.ruling in {"needs_supplement", "not_applicable"} and self.brier_error is not None:
            raise ValueError("Brier error requires a resolved binary outcome")
        return self


class HypothesisReviewTriggerRequestV3(V3Contract):
    review_id: UUID | None = None
    error_attribution: ErrorAttributionCategoryV3 | None = None

    @model_validator(mode="after")
    def attribution_target(self) -> Self:
        if (self.review_id is None) != (self.error_attribution is None):
            raise ValueError("an attribution update requires a review and a category")
        return self


class HypothesisCardV3(HypothesisCreateRequestV3):
    hypothesis_id: UUID
    established_at: AwareDatetime
    rule_version: PositiveInt
    status: HypothesisViewStatusV3
    reviews: list[HypothesisReviewRecordV3]

    @model_validator(mode="after")
    def review_history(self) -> Self:
        seen: set[tuple[int, str]] = set()
        for review in self.reviews:
            key = (review.rule_version, review.source_revision_hash)
            if (
                key in seen
                or review.hypothesis_id != self.hypothesis_id
                or review.reviewed_at < self.established_at
            ):
                raise ValueError("duplicate or unrelated review")
            seen.add(key)
            if review.brier_error is not None:
                outcome = int(review.ruling == "satisfied")
                if (
                    self.prior_probability is None
                    or (self.prior_probability - outcome) ** 2 != review.brier_error
                ):
                    raise ValueError("Brier error disagrees with the frozen prior")
        return self


class HypothesisPageV3(V3Contract):
    items: list[HypothesisCardV3]
    next_cursor: Ref | None = None
    grouped_brier_error: Probability | None = None


LessonStatusV3 = Literal["candidate", "verified_disabled", "enabled", "revoked"]


class LessonEvaluationReceiptV3(V3Contract):
    evaluated_at: AwareDatetime
    holdout_id: Ref
    sample_size: PositiveInt
    repeated_errors_before: NonNegativeInt
    repeated_errors_after: NonNegativeInt
    evidence_support_delta: DecimalString
    refusal_rate_delta: DecimalString
    cost_delta_units: DecimalString
    passed: StrictBool

    @model_validator(mode="after")
    def evaluation(self) -> Self:
        improved = (
            self.repeated_errors_after < self.repeated_errors_before
            and self.evidence_support_delta >= 0
            and self.refusal_rate_delta <= 0
            and self.cost_delta_units <= 0
        )
        if self.passed != improved:
            raise ValueError("holdout improvement and non-regression required")
        return self


class LessonCandidateV3(V3Contract):
    lesson_id: UUID
    hypothesis_id: UUID
    trigger_condition: Text
    recommendation: Text
    version: Ref
    status: LessonStatusV3 = "candidate"
    evaluation: LessonEvaluationReceiptV3 | None = None

    @model_validator(mode="after")
    def eligible(self) -> Self:
        if self.status in {"enabled", "verified_disabled"} and not (
            self.evaluation and self.evaluation.passed
        ):
            raise ValueError("independent verification required")
        return self


class LessonToggleRequestV3(V3Contract):
    enabled: StrictBool


class LessonPageV3(V3Contract):
    items: list[LessonCandidateV3]
    next_cursor: Ref | None = None


class SessionDeletionPreviewV3(V3Contract):
    session_id: UUID
    linked_hypotheses: list[HypothesisCardV3]
    choices: list[Literal["session_only", "session_and_hypotheses"]] = Field(
        default=["session_only", "session_and_hypotheses"],
        min_length=2,
        max_length=2,
    )

    @model_validator(mode="after")
    def both_choices(self) -> Self:
        if len(set(self.choices)) != 2 or any(
            h.source_session_id != self.session_id for h in self.linked_hypotheses
        ):
            raise ValueError("show both options and only linked hypotheses")
        return self


class SessionDeleteResultV3(V3Contract):
    session_id: UUID
    deleted_at: AwareDatetime
    deleted_hypothesis_ids: list[UUID]
    retained_hypothesis_ids: list[UUID]
    pending_purge_items: NonNegativeInt


class DeletedResourceV3(V3Contract):
    resource_id: UUID
    deleted_at: AwareDatetime


class ResearchJobV3(V3Contract):
    job_id: UUID
    correlation_id: UUID
    enqueued_at: AwareDatetime
    idempotency_key: Ref
    attempt: PositiveInt = 1
    run_id: UUID | None = None
    lease_epoch: NonNegativeInt | None = None
    as_of: AwareDatetime


class ResearchJobResultV3(V3Contract):
    job_id: UUID
    processed_count: NonNegativeInt
    completed_at: AwareDatetime


class ResearchCallV3[Payload](V3Contract):
    """Trusted transport context supplied by the adapter, never the incoming body."""

    principal: V3PersonaSummary
    request_id: UUID
    correlation_id: UUID
    idempotency_key: Ref | None = None
    payload: Payload
    lab_binding_id: UUID | None = None


class PageQueryV3(V3Contract):
    cursor: Ref | None = None
    limit: PositiveInt = Field(default=25, le=100)


class ResolveQueryV3(V3Contract):
    q: Text
    as_of: AwareDatetime


class ResourceQueryV3(V3Contract):
    resource_id: UUID


class SessionQueryV3(V3Contract):
    session_id: UUID


class SessionEventsQueryV3(SessionQueryV3):
    after: NonNegativeInt


class ReportQueryV3(SessionQueryV3):
    version: PositiveInt | Literal["latest"]


class EvidenceQueryV3(SessionQueryV3):
    version: PositiveInt | None = None
    evidence_id: Ref


class ComparisonQueryV3(SessionQueryV3):
    base: PositiveInt
    target: PositiveInt


class DownloadQueryV3(SessionQueryV3):
    export_id: UUID


class SessionDeleteQueryV3(SessionQueryV3):
    delete_hypotheses: StrictBool


class HypothesisQueryV3(PageQueryV3):
    cohort: DataAuthenticityLabelV3 = "synthetic_demo"
    view: HypothesisViewStatusV3 | None = None


class ResourceChangeV3[Body](ResourceQueryV3):
    body: Body


class PluginChangeV3(V3Contract):
    plugin_id: PluginIdV3
    body: PluginPatchRequestV3


class PdfDocumentV3(V3Contract):
    content_base64: Text = Field(repr=False)
