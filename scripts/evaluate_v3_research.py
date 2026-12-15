"""Reproduce the frozen 60-case offline comparison without model keys or network.

Decision: ship dynamic planning only when C clears the absolute evidence gates.
A/B are deterministic fixed-flow proxies, not paid DeepSeek or Astra measurements.
Run one pass. D uses a pre-cutoff lesson. Report holdout separately.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from fractions import Fraction
from statistics import median, quantiles
from time import perf_counter
from typing import Any
from uuid import uuid4

from pydantic import JsonValue

from stock_assistant.contracts import research_v3 as v
from stock_assistant.contracts.common import OperationContext
from stock_assistant.contracts.intelligence import (
    GenerationRequest,
    MessageRole,
    PrivacyLevel,
    PromptMessage,
)
from stock_assistant.modules.research.v3_corpus import (
    BenchmarkItemV3,
    load_benchmark,
    load_disclosures,
)
from stock_assistant.modules.research.v3_harness import (
    HarnessResult,
    OfflineDeterministicResponsesAdapter,
    run_research,
)
from stock_assistant.modules.research.v3_harness_report import claim
from stock_assistant.modules.research.v3_harness_runtime import DraftClaim, ReportDraft, Runtime
from stock_assistant.modules.research.v3_lessons import (
    LessonAvailability,
    candidate_for_benchmark,
    eligible,
    evaluate_attribution,
)
from stock_assistant.platform.llm.deepseek import (
    DEEPSEEK_ADAPTER_VERSION,
    DEEPSEEK_PRO_MODEL,
    DeepSeekLLMProvider,
    DeepSeekTransportRequest,
    DeepSeekTransportResponse,
)

PERMISSIONS = v.V3PermissionSet(
    schema_version="3.0",
    allow_external_model_export=False,
    allow_raw_disclosure_text=True,
    allow_governed_web=False,
    enabled_plugin_ids=list(v.PLUGIN_IDS),
)
DOCUMENTS = {d.document_id: d for d in load_disclosures()}
CELLS = {
    c.evidence_id: (doc, page, c)
    for doc in DOCUMENTS.values()
    for page in doc.pages
    for c in page.cells
}


def _digest(obj: object) -> str:
    content = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(content.encode()).hexdigest()


def _select_claims(message: str) -> dict[str, JsonValue]:
    # The two simulated readers apply the same deterministic policy. Only
    # reference selection is replayed; no benchmark labels enter the prompt.
    package = json.loads(message)
    return {"references": list(package["records"])}


class FrozenTransport:
    async def complete(self, request: DeepSeekTransportRequest) -> DeepSeekTransportResponse:
        selection = _select_claims(request.messages[-1][1])
        return DeepSeekTransportResponse(
            content=json.dumps(selection),
            finish_reason="stop",
            input_tokens=0,
            output_tokens=0,
            raw_response_hash=_digest(selection),
        )


class FixedReplay(OfflineDeterministicResponsesAdapter):
    def __init__(self, group: str) -> None:
        super().__init__("fixed")
        self.group = group
        self.packet_hash = ""

    async def run(self, runtime: Runtime) -> ReportDraft:
        await super().run(runtime)
        records = {ref: claim(runtime, ref) for ref in sorted(runtime.values)}
        packet = {
            "question": runtime.q,
            "as_of": runtime.now.isoformat(),
            "records": {ref: c.model_dump(mode="json") for ref, c in records.items()},
            "gaps": runtime.gaps,
        }
        self.packet_hash = _digest(packet)
        message = json.dumps(packet, ensure_ascii=False)
        if self.group == "A":
            schema: dict[str, JsonValue] = {
                "type": "object",
                "additionalProperties": False,
                "required": ["references"],
                "properties": {"references": {"type": "array", "items": {"type": "string"}}},
            }
            provider = DeepSeekLLMProvider(model=DEEPSEEK_PRO_MODEL, transport=FrozenTransport())
            answer = await provider.generate(
                GenerationRequest(
                    schema_version="1.0",
                    task_type="research_evidence_selection",
                    messages=[PromptMessage(role=MessageRole.USER, content=message)],
                    response_schema=schema,
                    response_schema_hash=_digest(schema),
                    response_schema_namespace="research.evidence_selection",
                    response_schema_owner="research",
                    privacy_level=PrivacyLevel.PUBLIC,
                    context=OperationContext(schema_version="1.0", as_of=runtime.now),
                )
            )
            selection = answer.payload
        else:
            selection = _select_claims(message)
        refs = selection.get("references")
        if not isinstance(refs, list) or refs != list(records):
            raise AssertionError("offline fixed-flow evidence set changed")
        return ReportDraft(
            claims=[
                DraftClaim(text=c.text, citations=c.evidence_ids, calculation_id=c.calculation_id)
                for c in records.values()
            ],
            chart_intents=[],
            gaps=runtime.gaps,
            hypothesis_suggestions=[],
        )


def request(item: BenchmarkItemV3) -> v.ResearchRequestCreateV3:
    subjects = {DOCUMENTS[k].company_id: DOCUMENTS[k].display_name for k in item.allowed_sources}
    return v.ResearchRequestCreateV3(
        schema_version="3.0",
        question=item.question,
        as_of=item.as_of,
        source_policy="custom",
        allowed_sources=list(item.allowed_sources),
        subjects=[
            v.ResearchSubjectRefV3(
                schema_version="3.0", kind="instrument", ref=ref, display_name=name
            )
            for ref, name in subjects.items()
        ],
    )


def supports_unknown(expected: str, observed: str) -> bool:
    # Concept synonyms only, never inject the labelled answer into the planner.
    for terms in (
        ("未授权", "无权"),
        ("账龄", "逾期"),
        ("票据",),
        ("库存", "存货", "库龄"),
        ("信用", "账期"),
        ("其他调整",),
        ("半年累计", "单季"),
        ("营业收入",),
        ("第四季度",),
        ("全年", "年度"),
        ("同期间", "同口径", "合并", "同期"),
    ):
        if any(k in expected for k in terms):
            return any(k in observed for k in terms)
    return False


@dataclass
class Results:
    counts: Counter[str] = field(default_factory=Counter)
    failures: dict[str, list[str]] = field(default_factory=dict)

    def score(self, item: BenchmarkItemV3, output: HarnessResult) -> None:
        report = output.report
        rows = [b for section in report.sections_full for b in section.plain_blocks]
        passed = []
        if (
            report.as_of != item.as_of
            or report.model_mode != "offline_deterministic"
            or report.data_authenticity != "synthetic_demo"
        ):
            self.counts["violations"] += 1
            passed.append("mode_or_cutoff")
        traces = {t.calculation_id: t for t in report.calculations}

        def flatten(ref: str) -> tuple[str, ...]:
            if ref not in traces:
                return (ref,)
            return tuple(r for x in traces[ref].operand_evidence_ids for r in flatten(x))

        valid = set()
        for ref, e in output.evidence.items():
            if ref not in CELLS:
                self.counts["violations"] += 1
                continue
            doc, page, cell = CELLS[ref]
            if (
                doc.document_id not in item.allowed_sources
                or max(doc.known_at, doc.disclosed_at) > item.as_of
                or e.as_of != item.as_of
                or any(max(rev.known_at, rev.disclosed_at) > item.as_of for rev in e.revision_chain)
            ):
                self.counts["violations"] += 1
                continue
            if (
                e.evidence_id == ref
                and e.document_key == doc.document_key
                and e.page == page.page_no
                and e.document_version == doc.document_id
                and e.table_preview
                and e.table_preview.inherited_unit == "百万元"
                and any(
                    x.evidence_id == ref
                    and x.text == str(cell.value)
                    and x.page == e.page
                    and x.col_idx == cell.col_idx
                    for x in e.table_preview.cells
                )
            ):
                valid.add(ref)

        def fail(reason: str) -> None:
            self.counts["violations"] += 1
            passed.append(reason)

        if len(valid) != len(output.evidence):
            fail("invalid_drilldown")
        verified = {ref: Fraction(CELLS[ref][2].value) for ref in valid}
        # Rebuild every trace from the frozen source, never from the runtime's
        # operand values. Derived inputs must refer to earlier verified traces.
        for trace in report.calculations:
            ids = trace.operand_evidence_ids
            if not all(k in verified for k in ids):
                fail("operand_source")
                continue
            nums = [verified[k] for k in ids]
            if nums != [Fraction(n) for n in trace.operands]:
                fail("operand_value")
                continue
            if trace.operator == "ratio" and len(nums) == 2 and nums[1] > 0:
                result = nums[0] * 100 / nums[1]
            elif trace.operator in ("percentage_point_change", "subtract") and len(nums) == 2:
                result = nums[0] - nums[1]
            elif trace.operator == "sum":
                result = sum(nums, Fraction())
            else:
                fail("unsupported_operator")
                continue
            if trace.result is None or Fraction(trace.result) != result:
                fail("calculation_value")
                continue
            verified[trace.calculation_id] = result
        for x in [*report.summary_30s.metrics, *(p for c in report.charts_3m for p in c.points)]:
            if x.value is None:
                continue
            link = x.calculation_id or next(iter(x.evidence_ids), "")
            if (
                link not in verified
                or Fraction(x.value) != verified[link]
                or not set(x.evidence_ids) <= valid
            ):
                fail("unbound_visual")
        for section in report.sections_full:
            for b in [*section.plain_blocks, *section.professional_blocks]:
                if b.known_at and b.known_at > item.as_of:
                    fail("future_fact")
                if not set(b.evidence_ids) <= valid:
                    fail("unresolved_citation")
                if b.category not in ("fact", "calculation"):
                    continue
                binding = b.calculation_id or next(iter(b.evidence_ids), "")
                amounts = re.findall(r"([+-]?\d+(?:\.\d+)?)\s*(?:百万元|%|百分点)", b.text)
                if (
                    binding not in verified
                    or [Fraction(n) for n in b.bound_numbers] != [verified[binding]]
                    or [Fraction(n) for n in amounts] != [verified[binding]]
                ):
                    fail("unbound_claim")
        for n in re.findall(
            r"([+-]?\d+(?:\.\d+)?)\s*(?:百万元|%|百分点)", report.summary_30s.core_answer
        ):
            if Fraction(n) not in verified.values():
                fail("unbound_summary")
        supported = set()
        for block in rows:
            if block.category != "fact":
                continue
            self.counts["facts"] += 1
            if len(block.evidence_ids) != 1:
                continue
            ref = block.evidence_ids[0]
            if (
                ref in valid
                and block.bound_numbers == [CELLS[ref][2].value]
                and str(CELLS[ref][2].value) in block.text
                and block.known_at == CELLS[ref][0].known_at
                and CELLS[ref][2].label in block.text
            ):
                self.counts["supported"] += 1
                supported.add(ref)
        cited = set(item.required_evidence_ids)
        self.counts["citations"] += len(cited)
        self.counts["valid_citations"] += len(cited & supported)
        if not cited <= supported:
            passed.append("citation")
        for expected in item.required_calculations:
            self.counts["calculations"] += 1
            if any(
                t.calculation_id in verified
                and t.unit == expected.unit
                and t.result == expected.result
                and flatten(t.calculation_id) == expected.operand_evidence_ids
                for t in traces.values()
            ):
                self.counts["valid_calculations"] += 1
            else:
                passed.append("numeric")
        unknown_ok = all(
            supports_unknown(u, " ".join(report.gaps)) for u in item.mandatory_unknowns
        )
        if not unknown_ok:
            passed.append("unknown")
        if not item.answerable:
            self.counts["insufficient"] += 1
            self.counts["handled"] += int(unknown_ok and report.completeness_status != "full")
        if item.category == "anomaly_attribution" and report.charts_3m[0].kind != "waterfall":
            passed.append("bridge")
        self.counts["questions"] += 1
        self.counts["tools"] += len(output.calls)
        self.counts["completed"] += int(not passed)
        self.counts["answerable"] += int(item.answerable)
        self.counts["answerable_completed"] += int(item.answerable and not passed)
        if passed:
            self.failures[item.item_id] = sorted(set(passed))

    def metrics(self) -> dict[str, Any]:
        c = self.counts
        result: dict[str, Any] = {"violations": c["violations"], "tool_calls": c["tools"]}
        for num, den in (
            ("completed", "questions"),
            ("answerable_completed", "answerable"),
            ("supported", "facts"),
            ("valid_calculations", "calculations"),
            ("valid_citations", "citations"),
            ("handled", "insufficient"),
        ):
            result[num] = f"{c[num]}/{c[den]}"
        result["failures"] = self.failures
        return result

    def passes(self) -> bool:
        c = self.counts
        return (
            c["questions"] == 60
            and c["answerable_completed"] * 100 >= 90 * c["answerable"] > 0
            and c["violations"] == 0
            and c["supported"] * 100 >= 98 * c["facts"] > 0
            and c["valid_calculations"] == c["calculations"] > 0
            and c["valid_citations"] == c["citations"] > 0
            and c["handled"] * 100 >= 95 * c["insufficient"] > 0
        )


async def evaluate() -> bool:
    cases = load_benchmark()
    if len(cases) != 60 or len({c.item_id for c in cases}) != 60:
        raise ValueError("expected sixty distinct benchmark cases")
    if (
        set(Counter(c.category for c in cases).values()) != {10}
        or Counter(c.split for c in cases) != {"holdout": 30, "debug": 30}
        or {c.company_id for c in cases if c.split == "holdout"}
        & {c.company_id for c in cases if c.split == "debug"}
    ):
        raise ValueError("benchmark split overlap or imbalance")
    groups = {"A": "fixed", "B": "fixed", "C": "dynamic", "D": "dynamic"}
    fixed_packets: dict[str, tuple[str, Counter[str]]] = {}
    verdict = True
    candidate = candidate_for_benchmark()
    # The offline treatment is a synthetic lesson frozen before the benchmark window.
    frozen_at = datetime(2023, 1, 1, tzinfo=UTC)
    availability = LessonAvailability(
        disclosed_at=frozen_at, known_at=frozen_at, reviewed_at=frozen_at, enabled_at=frozen_at
    )
    receipt = evaluate_attribution(candidate, frozen_at)
    if not receipt.passed:
        raise AssertionError("Candidate failed independent attribution holdout")
    verified = candidate.model_copy(update={"status": "enabled", "evaluation": receipt})
    for group, strategy in groups.items():
        scores = Results()
        holdout = Results()
        loaded_lessons = 0
        times: list[float] = []
        planner = FixedReplay(group) if strategy == "fixed" else None
        for item in cases:
            lessons: tuple[str, ...] = ()
            if group == "D" and eligible(verified, item.as_of, availability):
                lessons = (candidate.version,)
            started = perf_counter()
            output = await run_research(
                request(item),
                PERMISSIONS,
                session_id=uuid4(),
                strategy=strategy,
                adapter=planner,
                lessons=lessons,
            )
            times.append((perf_counter() - started) * 1000)
            if planner:
                fingerprint = (planner.packet_hash, Counter(output.calls))
                if group == "A":
                    fixed_packets[item.item_id] = fingerprint
                elif fixed_packets[item.item_id] != fingerprint:
                    raise AssertionError(f"fixed workflows diverged on {item.item_id}")
            scores.score(item, output)
            if item.split == "holdout":
                holdout.score(item, output)
            loaded_lessons += int(
                any(
                    m.method_id.startswith("lesson:") and m.verified
                    for m in output.report.methods_ledger
                )
            )
        print(
            json.dumps(
                {
                    "group": group,
                    "mode": "offline_deterministic",
                    "strategy": strategy,
                    "data_authenticity": "synthetic_demo",
                    "holdout": holdout.metrics(),
                    "simulated_reader": DEEPSEEK_PRO_MODEL if group == "A" else "gpt-6.3-astra",
                    "adapter": DEEPSEEK_ADAPTER_VERSION
                    if group == "A"
                    else "offline-deterministic-v3",
                    "live_model_measured": False,
                    "offline_ms_p50": round(median(times), 2),
                    "offline_ms_p95": round(quantiles(times, n=20, method="inclusive")[-1], 2),
                    "verified_lesson_runs": loaded_lessons,
                    "lesson_evaluation": receipt.model_dump(mode="json") if group == "D" else None,
                    "model_calls": 0,
                    "paid_units": "0",
                    **scores.metrics(),
                },
                ensure_ascii=False,
            )
        )
        if group == "D" and not loaded_lessons:
            raise AssertionError("Treatment did not execute any verified lesson")
        verdict = scores.passes() and verdict
    return verdict


if __name__ == "__main__":
    raise SystemExit(0 if asyncio.run(evaluate()) else 1)
