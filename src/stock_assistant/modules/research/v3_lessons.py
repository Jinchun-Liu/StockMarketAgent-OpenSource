"""Versioned, local attribution guards. Candidate text never becomes a prompt or code."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel, TypeAdapter

from stock_assistant.common.runtime_resources import runtime_resource_path
from stock_assistant.contracts import research_v3 as v
from stock_assistant.modules.research.v3_evidence import source_ids

VERSION = "receivables-v1"
TRIGGER = "经营性应收项目拖累经营现金流"
RECOMMENDATION = "归因客户拖欠前，分别检查应收账款、票据和其他经营往来。"  # noqa: RUF001


def candidate_for_benchmark() -> v.LessonCandidateV3:
    return v.LessonCandidateV3(
        schema_version="3.0",
        lesson_id=uuid5(NAMESPACE_URL, VERSION),
        hypothesis_id=uuid5(NAMESPACE_URL, "holdout-attribution"),
        trigger_condition=TRIGGER,
        recommendation=RECOMMENDATION,
        version=VERSION,
    )


def recognized(item: v.LessonCandidateV3) -> bool:
    # Executable definitions are immutable. A changed or unknown version needs its own guard.
    return (item.version, item.trigger_condition, item.recommendation) == (
        VERSION,
        TRIGGER,
        RECOMMENDATION,
    )


def _guard(drag: Decimal, facts: Mapping[str, Decimal], draft: str) -> str:
    if drag <= 0 or draft != "delinquency":
        return draft
    components = ("receivables", "bills", "other")
    if any(k not in facts for k in components) or sum(facts[k] for k in components) != drag:
        return "unknown"
    for key in ("bills", "other"):
        if facts[key] * 2 > drag:
            return key
    overdue = facts.get("overdue")
    if overdue is not None and facts["receivables"] >= overdue and overdue * 2 > drag:
        return "delinquency"
    return "unknown"


class _AttributionCase(BaseModel):
    id: str
    question: str
    drag: Decimal
    facts: dict[str, Decimal]
    draft: str
    expected: str
    supported: list[str]


# These operations are local in the offline holdout. Count executions independently
# on each side so that a priced operation cannot silently pass the cost gate.
_OPERATION_UNITS = {"read_draft": Decimal(0), "attribution_guard": Decimal(0)}


@dataclass
class _Run:
    errors: int = 0
    refusals: int = 0
    supported: int = 0
    claims: int = 0
    operations: list[str] = field(default_factory=list)

    @property
    def support(self) -> Decimal:
        return Decimal(self.supported) / self.claims if self.claims else Decimal(0)

    @property
    def cost(self) -> Decimal:
        return sum((_OPERATION_UNITS[op] for op in self.operations), Decimal(0))

    def execute(self, case: _AttributionCase, lesson: v.LessonCandidateV3 | None) -> str:
        self.operations.append("read_draft")
        if lesson and recognized(lesson) and case.drag > 0 and case.draft == "delinquency":
            self.operations.append("attribution_guard")
            return _guard(case.drag, case.facts, case.draft)
        return case.draft

    def score(self, case: _AttributionCase, decision: str) -> None:
        # Withholding a cause while still giving the verified bridge is a qualified answer.
        assertions = (["drag"] if case.drag > 0 else []) + ([decision] if decision else [])
        self.errors += int(decision == "delinquency" and decision != case.expected)
        self.refusals += int(
            not assertions or (decision == "unknown" and case.expected != "unknown")
        )
        self.claims += len(assertions)
        self.supported += sum(a in case.supported for a in assertions)


def evaluate_attribution(item: v.LessonCandidateV3, now: datetime) -> v.LessonEvaluationReceiptV3:
    """Replay identical frozen draft attributions with and without the candidate guard.

    Charge the executed operations at offline rates.
    The independent labels never enter the guard.
    """
    raw = runtime_resource_path("research_v3/attribution-holdout.v1.json").read_bytes()
    cases = TypeAdapter(list[_AttributionCase]).validate_json(raw)
    if not cases or len({c.id for c in cases}) != len(cases):
        raise ValueError("attribution holdout must contain unique cases")
    baseline, treatment = _Run(), _Run()
    for case in cases:
        baseline.score(case, baseline.execute(case, None))
        treatment.score(case, treatment.execute(case, item))
    support = treatment.support - baseline.support
    refusal = Decimal(treatment.refusals - baseline.refusals) / len(cases)
    cost = treatment.cost - baseline.cost
    fingerprint = hashlib.sha256(
        raw
        + item.model_dump_json(include={"version", "recommendation", "trigger_condition"}).encode()
    ).hexdigest()
    return v.LessonEvaluationReceiptV3(
        schema_version="3.0",
        evaluated_at=now,
        holdout_id=f"attribution-v1:{fingerprint}",
        sample_size=len(cases),
        repeated_errors_before=baseline.errors,
        repeated_errors_after=treatment.errors,
        evidence_support_delta=support,
        refusal_rate_delta=refusal,
        cost_delta_units=cost,
        passed=(treatment.errors < baseline.errors and support >= 0 and refusal <= 0 and cost <= 0),
    )


@dataclass(frozen=True)
class LessonAvailability:
    disclosed_at: datetime
    known_at: datetime
    reviewed_at: datetime
    enabled_at: datetime

    def effective_known_at(self, evaluated_at: datetime) -> datetime:
        return max(
            self.disclosed_at, self.known_at, self.reviewed_at, evaluated_at, self.enabled_at
        )


def verified_evaluation(item: v.LessonCandidateV3, cutoff: datetime) -> bool:
    receipt = item.evaluation
    return bool(
        recognized(item)
        and receipt
        and receipt.passed
        and receipt.evaluated_at <= cutoff
        and receipt == evaluate_attribution(item, receipt.evaluated_at)
    )


def eligible(
    item: v.LessonCandidateV3, cutoff: datetime, availability: LessonAvailability | None = None
) -> bool:
    """An enabled lesson without a verifiable origin cannot enter historical research."""
    return bool(
        item.status == "enabled"
        and availability
        and item.evaluation
        and availability.effective_known_at(item.evaluation.evaluated_at) <= cutoff
        and verified_evaluation(item, cutoff)
    )


def apply_lessons(
    report: v.ReportVersionV3,
    versions: Collection[str],
    breakdowns: Mapping[str, tuple[str, ...]],
    question: str,
) -> None:
    """Run a scope-specific guard and bind its intervention to the published evidence."""
    if VERSION not in versions or not re.search(
        "归因|为什么|为何|原因|拖累|拖欠|逾期|回款|应收|背离|票据|主因|解释|冲抵|抵消", question
    ):
        return
    gap = next((i for i, g in enumerate(report.gaps) if "账龄" in g and "票据" in g), None)
    if gap is None:
        return
    links = []
    receipts = []
    for trace in report.calculations:
        if not trace.calculation_id.endswith(":delta_receivables") or trace.result is None:
            continue
        document = trace.calculation_id.removesuffix(":delta_receivables")
        missing = " ".join(breakdowns.get(document, ()))
        if not ("账龄" in missing and "票据" in missing):
            continue
        if _guard(-trace.result, {}, "delinquency") != "unknown":
            continue
        leaves = source_ids(report, [trace.calculation_id])
        claim_id = "guard:" + trace.calculation_id
        # Check all three categories before entertaining a customer-specific explanation.
        claim = v.ReportClaimItemV3(
            schema_version="3.0",
            claim_id=claim_id,
            category="unknown",
            text="经营性应收拖累不能直接归因于客户拖欠。还需分别核对应收账款账龄、票据结算和其他经营往来。",
            evidence_ids=leaves,
        )
        section = report.sections_full[0]
        section.plain_blocks.append(claim)
        if section.plain_blocks is not section.professional_blocks:
            section.professional_blocks.append(claim)
        links.append(claim_id)
        receipts.append("check_breakdown:" + document)
    if links:
        report.methods_ledger.append(
            v.MethodExecutionLedgerItemV3(
                schema_version="3.0",
                method_id="lesson:" + VERSION,
                version=VERSION,
                loaded=True,
                invoked=True,
                verified=True,
                tool_result_refs=[*receipts, "attribution_guard:" + VERSION],
                bound_refs=[*links, f"gap:{gap}"],
            )
        )
