"""Stateless policy checks and the durable event names used by v3 outbox publishers."""

from stock_assistant.common.errors import ApplicationError, ErrorCode
from stock_assistant.contracts import research_v3 as v

RUN_EVENT = "com.stockassistant.research_v3.run_event.v3"
REPORT_PUBLISHED = "com.stockassistant.research_v3.report_published.v3"
HYPOTHESIS_REVIEWED = "com.stockassistant.research_v3.hypothesis_reviewed.v3"


def event_name(payload: v.RunEventV3 | v.ReportVersionV3 | v.HypothesisReviewRecordV3) -> str:
    """Resolve the registered outbox name from its validated payload."""
    if isinstance(payload, v.RunEventV3):
        return RUN_EVENT
    if isinstance(payload, v.ReportVersionV3):
        return REPORT_PUBLISHED
    return HYPOTHESIS_REVIEWED


def preflight(body: v.ResearchRequestCreateV3) -> v.ResearchPreflightResultV3:
    """Surface explicit contradictions before a task can be charged or enqueued."""
    question = "".join(body.question.split())
    conflicts = body.source_policy != "attachments_only" and any(
        phrase in question for phrase in ("只看附件", "仅看附件", "仅附件", "只用附件", "仅用附件")
    )
    if conflicts and body.conflict_resolution is None:
        return v.ResearchPreflightResultV3(
            schema_version="3.0",
            requires_confirmation=True,
            reason="问题要求仅查看附件。手选范围还包含其他资料。",
            options=[
                v.InputConflictOptionV3(
                    schema_version="3.0",
                    resolution="use_attachments",
                    label="只看附件",
                    source_policy="attachments_only",
                ),
                v.InputConflictOptionV3(
                    schema_version="3.0",
                    resolution="use_manual",
                    label="使用手选范围",
                    source_policy=body.source_policy,
                ),
            ],
        )
    if conflicts and body.conflict_resolution not in {"use_attachments", "use_manual"}:
        raise ApplicationError(ErrorCode.UNPROCESSABLE, "INVALID_SOURCE_RESOLUTION")
    return v.ResearchPreflightResultV3(
        schema_version="3.0", requires_confirmation=False, options=[]
    )


def resolved_request(body: v.ResearchRequestCreateV3) -> v.ResearchRequestCreateV3:
    if preflight(body).requires_confirmation:
        raise ApplicationError(ErrorCode.CONFLICT, "SOURCE_POLICY_CONFIRMATION_REQUIRED")
    if body.conflict_resolution == "use_attachments":
        return body.model_copy(update={"source_policy": "attachments_only", "allowed_sources": []})
    return body
