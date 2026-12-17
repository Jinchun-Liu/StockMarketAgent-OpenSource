"""Shared capability boundary for native Responses calls and deterministic replay."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, model_validator

from stock_assistant.contracts import research_v3 as v
from stock_assistant.contracts.behavior import BehaviorPressureSnapshotV1_0
from stock_assistant.modules.research import v3_tools as tools
from stock_assistant.modules.research.v3_corpus import SyntheticDisclosureV3, load_disclosures
from stock_assistant.modules.research.v3_directive import project_preview, resolve_directive, topics
from stock_assistant.modules.research.v3_harness_methods import (
    CASH,
    PEER,
    READ,
    REVISION,
    Methods,
    canonical,
)
from stock_assistant.modules.research.v3_tools_materials import (
    MaterialCell,
    material_cells,
    select_period,
)

MarketReader = Callable[[str, datetime], Awaitable[BehaviorPressureSnapshotV1_0 | None]]
Before = Callable[[], Awaitable[v.V3PermissionSet]]
After = Callable[[str, dict[str, Any]], Awaitable[None]]
Materials = list[tuple[v.UserMaterialV3, str]]
DRIVERS = ("profit", "receivables", "inventory", "payables", "other")
GAP = "缺少应收账款账龄与应收票据结算拆分, 不能确定是否客户拖欠。"
STOCK_GAP = "缺少库存结构、库龄及订单证据, 无法判断库存积压或产品滞销。"


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Method(Strict):
    method_id: str


class Scope(Strict):
    subject: str


class PeriodMetric(Scope):
    metric: Literal["profit", "cash"]
    period: str
    window: Literal["cumulative", "single", "yoy", "qoq", "ttm"]


class Document(Scope):
    document_id: str


class Read(Document):
    table: Literal["cash_flow", "income", "bridge"]


class Call(Strict):
    name: str
    arguments: str
    call_id: str


class DraftClaim(Strict):
    def __init__(self, **data: object) -> None:
        # The fixed-flow evaluator still constructs the v3.0 text-only shape.
        super().__init__(**data)

    section: Literal[
        "thesis",
        "bull_drivers",
        "bear_risks",
        "financial_quality",
        "valuation_boundary",
        "catalysts",
    ]
    category: Literal["fact", "calculation", "inference", "hypothesis", "unknown"]
    plain_text: str
    professional_text: str
    direction: Literal["positive", "negative", "neutral", "mixed", "unknown"]
    alternative_explanation: str | None
    citations: list[str]
    calculation_id: str | None

    @model_validator(mode="before")
    @classmethod
    def legacy_claim(cls, data: object) -> object:
        if isinstance(data, dict) and "text" in data and "plain_text" not in data:
            fields = data.copy()
            value = fields.pop("text")
            return {
                "section": "financial_quality",
                "category": "calculation" if data.get("calculation_id") else "fact",
                "plain_text": value,
                "professional_text": value,
                "direction": "unknown",
                "alternative_explanation": None,
                **fields,
            }
        return data


class ReportDraft(Strict):
    headline: str = ""
    core_thesis: str = ""
    claims: list[DraftClaim]
    chart_intents: list[v.ChartKindV3]
    gaps: list[str]
    hypothesis_suggestions: list[str]


SCHEMAS: dict[str, type[Strict]] = {
    "load_method": Method,
    "get_period_metric": PeriodMetric,
    "get_market_snapshot": Scope,
    "search_disclosures": Scope,
    "read_evidence_table": Read,
    "get_revision_chain": Document,
    "read_material": Strict,
    "check_breakdown": Document,
    "calc_financial_metric": Strict,
    "compare_peers": Strict,
}
PLUGINS = {
    "get_period_metric": "financials-market",
    "get_market_snapshot": "financials-market",
    "search_disclosures": "filings-disclosures",
    "read_evidence_table": "filings-disclosures",
    "get_revision_chain": "filings-disclosures",
    "read_material": "material-reader",
    "check_breakdown": "filings-disclosures",
    "calc_financial_metric": "calc-visualization",
    "compare_peers": "calc-visualization",
}
METHODS = {
    "get_period_metric": CASH,
    "get_market_snapshot": CASH,
    "calc_financial_metric": CASH,
    "check_breakdown": CASH,
    "compare_peers": PEER,
    "get_revision_chain": REVISION,
}


DERIVED = {"calc_financial_metric", "compare_peers"}


class Runtime:
    def __init__(
        self,
        request: v.ResearchRequestCreateV3,
        permissions: v.V3PermissionSet,
        materials: Materials,
        before: Before | None,
        after: After | None,
        checkpoint: dict[str, Any] | None,
        lessons: tuple[str, ...],
        market_reader: MarketReader | None = None,
    ) -> None:
        self.finance_context: list[dict[str, str]] = []
        self.market_reader = market_reader
        self.market: BehaviorPressureSnapshotV1_0 | None = None
        self.period_focus: str | None = None
        self.request = request
        self.now = request.as_of or datetime.now(UTC)
        self.initial = self.permissions = permissions
        self.before = before
        self.after = after
        self.materials = materials
        self.methods = Methods(request.method_preferences)
        self.subjects = [s.ref for s in request.subjects]
        self.sources = request.allowed_sources or ["synthetic-disclosures"]
        self.external_only = (
            bool(self.subjects)
            and not request.material_refs
            and all(
                ref.startswith(("XNAS:", "XNYS:", "XSHG:", "XSHE:"))
                and tools.lookup_document(ref, self.now, allowed_sources=self.sources) is None
                for ref in self.subjects
            )
        )
        self.lessons = lessons
        self.breakdowns: dict[str, tuple[str, ...]] = {}
        self.evidence: dict[str, v.EvidenceDrilldownV3] = {}
        self.values: dict[str, Decimal] = {}
        self.labels: dict[str, str] = {}
        self.periods: dict[str, str] = {}
        self.units: dict[str, str] = {}
        self.docs: dict[str, SyntheticDisclosureV3] = {}
        self.history: set[str] = set()
        self.traces: dict[str, v.CalculationTraceV3] = {}
        self.gaps: list[str] = []
        self.calls: list[str] = []
        self.cache: dict[str, dict[str, Any]] = {}
        self.manifest: list[dict[str, Any]] = []
        self.peer_inputs: frozenset[str] = frozenset()
        self.scope_id = hashlib.sha256(request.model_dump_json().encode()).hexdigest()
        self.serial = asyncio.Lock()
        self.limit = {"quick": 16, "standard": 40, "deep": 80}[request.depth]
        self.supplement = bool(checkpoint and checkpoint.get("instruction") == request.question)
        self.directive = resolve_directive(request.question, supplement=self.supplement)
        self.q = self.directive.question
        self.inventory_only = bool(
            "inventory" in self.directive.metrics and re.search("国内(?:库存|存货)", self.q)
        )
        self.breakdown_only = "分开" in self.q and {"bills", "receivables"}.issubset(
            self.directive.active_requested_topics
        )
        self.narrow_focus = self.directive.restricted
        self.market_requested = bool(
            re.search("行情快照|市场结构|量价快照|行为压力|历史可比区间", self.q)
        )
        self.peers = len(self.subjects) > 1
        self.revision = bool(re.search("更正|修订|原版|从多少变到", self.q))
        self.focus = (
            "inventory"
            if self.inventory_only
            else (
                "receivables"
                if re.search("票据|应收|拖欠|逾期", self.q)
                else "inventory"
                if re.search("存货|库存|滞销", self.q)
                else "payables"
                if "应付" in self.q
                else "other"
                if "其他调整" in self.q
                else "profit"
                if "利润" in self.q and "现金" not in self.q
                else "cash"
            )
        )
        if self.narrow_focus:
            self.market_requested = "market" in self.directive.active_requested_topics
            self.focus = next(
                iter(self.directive.metrics or self.directive.active_requested_topics), ""
            )

    async def refresh(self) -> None:
        if self.before:
            p = await self.before()
            self.permissions = v.V3PermissionSet(
                schema_version="3.0",
                enabled_plugin_ids=[
                    x for x in self.initial.enabled_plugin_ids if x in p.enabled_plugin_ids
                ],
                allow_external_model_export=self.initial.allow_external_model_export
                and p.allow_external_model_export,
                allow_raw_disclosure_text=self.initial.allow_raw_disclosure_text
                and p.allow_raw_disclosure_text,
                allow_governed_web=self.initial.allow_governed_web and p.allow_governed_web,
            )

    def allowed(self, name: str) -> bool:
        if name == "load_method":
            return True
        if (
            self.finance_context or any(s.startswith(("XNAS:", "XNYS:")) for s in self.subjects)
        ) and name != "read_material":
            # The new sources are sealed before planning. Never backfill a real
            # issuer with facts from the demonstration corpus.
            return False
        if self.external_only and name in {
            "search_disclosures",
            "read_evidence_table",
            "get_period_metric",
            "check_breakdown",
            "calc_financial_metric",
            "compare_peers",
        }:
            return False
        plugin = PLUGINS[name]
        if plugin not in self.permissions.enabled_plugin_ids:
            return False
        if name == "get_period_metric" and not self.allowed("read_evidence_table"):
            return False
        if self.narrow_focus:
            if name in {"compare_peers", "calc_financial_metric"}:
                return False
            if name == "check_breakdown" and not self.breakdown_only:
                return False
            if name == "get_period_metric" and self.focus not in {"profit", "cash"}:
                return False
            if plugin == "filings-disclosures" and not self.directive.tables:
                return False
        if name == "get_market_snapshot" and (
            not self.market_requested
            or self.request.source_policy != "custom"
            or "behavior-pressure" not in self.sources
        ):
            return False
        if plugin == "filings-disclosures" and self.request.source_policy == "attachments_only":
            return False
        if name == "read_material" and (
            not self.request.material_refs
            or self.request.source_policy == "official_disclosures_only"
        ):
            return False
        if name in ("calc_financial_metric", "compare_peers") and not self.allowed(
            "read_evidence_table"
        ):
            return False
        if name == "compare_peers" and not self.peers:
            return False
        return name not in METHODS or METHODS[name] in self.methods.allowed

    async def export_gate(self) -> None:
        await self.refresh()
        if (
            not self.in_scope()
            or not self.permissions.allow_external_model_export
            or "behavior-pressure" in self.sources
            or (
                self.request.material_refs
                and "material-reader" not in self.permissions.enabled_plugin_ids
            )
            or any(not self.allowed(name) for name in self.calls)
        ):
            raise PermissionError("external export denied")

    def direct(self, subject: str) -> SyntheticDisclosureV3 | None:
        if subject not in self.subjects or not self.allowed("read_evidence_table"):
            return None
        return tools.lookup_document(subject, self.now, allowed_sources=self.sources)

    def granted_subject(self, subject: str) -> str:
        if subject in self.subjects:
            return subject
        # Exact aliases only, within the same source and time slice as discovery.
        docs = tools.search_disclosures(subject.strip(), self.now, allowed_sources=self.sources)
        if len({doc.company_id for doc in docs}) == 1:
            aliases = self.subject_aliases(docs[0])
            grants = {ref for ref in self.subjects if ref.casefold() in aliases}
            if len(grants) == 1:
                return grants.pop()
        raise PermissionError("subject outside grant")

    @staticmethod
    def subject_aliases(doc: SyntheticDisclosureV3) -> set[str]:
        return {
            name.casefold()
            for name in (
                doc.ticker,
                doc.ticker.split(":")[-1],
                doc.display_name,
                doc.company_id,
                *doc.aliases,
            )
        }

    def document(self, arg: Document) -> SyntheticDisclosureV3:
        doc = self.docs.get(arg.document_id) or self.direct(arg.subject)
        if (
            not doc
            or doc.document_id != arg.document_id
            or arg.subject.casefold() not in self.subject_aliases(doc)
        ):
            raise PermissionError("document outside subject or cutoff")
        return doc

    @property
    def verified_peers(self) -> bool:
        return (
            self.allowed("compare_peers")
            and bool(self.methods.results.get(PEER))
            and len(self.peer_inputs) >= 2
            and self.peer_inputs == self.peer_sources()
        )

    def peer_sources(self) -> frozenset[str]:
        return frozenset(
            doc.company_id
            for doc in self.read_docs
            if doc.document_id + ":" + self.focus in self.evidence
        )

    def in_scope(self) -> bool:
        for ref in self.evidence:
            if (
                ref.startswith("bar:")
                and "financials-market" not in self.permissions.enabled_plugin_ids
            ):
                return False
            if (
                ref.startswith("sec:")
                and "filings-disclosures" not in self.permissions.enabled_plugin_ids
            ):
                return False
            if ref.startswith("web:") and not (
                self.permissions.allow_governed_web
                and self.permissions.allow_external_model_export
                and "governed-web" in self.permissions.enabled_plugin_ids
            ):
                return False
        if self.market and not self.allowed("get_market_snapshot"):
            return False
        if self.narrow_focus:
            for ref in self.evidence:
                if ref.split(":")[0] in self.docs:
                    if not self.directive.allows_ref(ref):
                        return False
                elif not set(topics(self.labels[ref])).intersection(
                    self.directive.active_requested_topics
                ):
                    return False
            return not self.traces or "get_period_metric" in self.calls
        return True

    def state(self) -> dict[str, Any]:
        return {
            **({"instruction": self.request.question} if self.supplement else {}),
            "as_of": self.now.isoformat(),
            "calls": self.calls.copy(),
            "evidence_ids": list(self.evidence),
            "calculations": list(self.traces),
            "gaps": self.gaps.copy(),
            "tool_results": dict(self.cache),
            "scope_id": self.scope_id,
            "directive": self.directive.checkpoint(),
            "tool_manifest": self.manifest.copy(),
        }

    async def invoke(self, call: Call) -> dict[str, Any]:
        await self.refresh()
        if call.name not in SCHEMAS or not self.allowed(call.name):
            raise PermissionError("operation denied")
        arg = SCHEMAS[call.name].model_validate_json(call.arguments)
        if isinstance(arg, Scope):
            arg.subject = self.granted_subject(arg.subject)
        if self.narrow_focus:
            if isinstance(arg, Read) and arg.table not in self.directive.tables:
                raise PermissionError("table excluded by latest directive")
            if isinstance(arg, PeriodMetric) and arg.metric != self.focus:
                raise PermissionError("metric excluded by latest directive")
        body = arg.model_dump_json()
        key = call.name + ":" + body
        dependencies: dict[str, str] = {}
        if call.name in DERIVED:
            dependencies = {key: item.document_version for key, item in self.evidence.items()}
            inputs = sorted(
                (ref, e.document_version, str(self.values[ref]), self.units[ref], self.periods[ref])
                for ref, e in self.evidence.items()
            )
            digest = hashlib.sha256(json.dumps(inputs, ensure_ascii=False).encode()).hexdigest()
            key += "@" + digest
        if key in self.cache:
            return self.cache[key]
        if len(self.calls) >= self.limit:
            raise ValueError("tool budget exhausted")
        method = METHODS.get(call.name, READ)
        if call.name != "load_method" and method in self.methods.allowed:
            self.methods.load(method)
        result: dict[str, Any]
        if call.name == "get_market_snapshot" and isinstance(arg, Scope):
            data = await self.market_reader(arg.subject, self.now) if self.market_reader else None
            await self.refresh()
            if not self.allowed(call.name):
                raise PermissionError("market access revoked")
            result = self.record_market(arg.subject, data)
        elif call.name == "search_disclosures" and isinstance(arg, Scope):
            hits = await asyncio.to_thread(
                tools.search_disclosures,
                arg.subject,
                self.now,
                self.q,
                allowed_sources=self.sources,
            )
            await self.refresh()
            if not self.allowed(call.name):
                raise PermissionError("plugin revoked")
            self.docs.update({d.document_id: d for d in hits})
            result = {
                "documents": [
                    {
                        "id": d.document_id,
                        "period": d.period,
                        "scope": d.scope,
                        "tables": list(
                            dict.fromkeys(
                                p.table_id
                                for p in d.pages
                                if not self.narrow_focus or p.table_id in self.directive.tables
                            )
                        ),
                    }
                    for d in hits
                ]
            }
        else:
            result = self.dispatch(call.name, arg)
        async with self.serial:
            self.calls.append(call.name)
            self.cache[key] = result
            self.manifest.append(
                {
                    "seq": len(self.manifest) + 1,
                    "name": call.name,
                    "arguments": body,
                    "input_revisions": dependencies,
                }
            )
            if call.name == "compare_peers":
                self.peer_inputs = self.peer_sources()
            if call.name != "load_method" and method in self.methods.allowed:
                self.methods.results.setdefault(method, []).append(key[:256])
            if self.after:
                await self.after(call.name, self.state())
        return result

    def dispatch(self, name: str, arg: Strict) -> dict[str, Any]:
        if isinstance(arg, PeriodMetric):
            return self.period_metric(arg)
        if isinstance(arg, Method):
            return self.methods.load(canonical(arg.method_id)).model_dump(mode="json")
        if isinstance(arg, Read):
            return self.read(self.document(arg), arg.table)
        if isinstance(arg, Document):
            doc = self.document(arg)
            if name == "get_revision_chain":
                chain = tools.get_revision_chain(doc, self.now)
                versions = [
                    d
                    for d in load_disclosures()
                    if d.document_key == doc.document_key
                    and d.variant == doc.variant
                    and d.revision_no in {r.revision_no for r in chain}
                    and (d.source_id in self.sources or d.document_id in self.sources)
                ]
                self.docs.update({d.document_id: d for d in versions})
                self.history.update(
                    d.document_id for d in versions if d.revision_no < doc.revision_no
                )
                return {"revisions": [d.document_id for d in versions]}
            self.breakdowns[doc.document_id] = tuple(doc.missing_disclosures)
            if doc.missing_disclosures:
                self.gaps.append(GAP if "应收" in "".join(doc.missing_disclosures) else STOCK_GAP)
            return {"missing": list(doc.missing_disclosures)}
        if name == "read_material":
            return self.read_materials()
        if "filings-disclosures" not in self.permissions.enabled_plugin_ids:
            raise PermissionError("filings revoked")
        old = set(self.traces)
        self.calculate(name == "compare_peers")
        return {
            "results": {k: str(t.result) for k, t in self.traces.items() if k not in old},
            "gaps": self.gaps.copy(),
        }

    def read(self, doc: SyntheticDisclosureV3, table: str) -> dict[str, Any]:
        self.docs[doc.document_id] = doc
        ids = [c.evidence_id for p in doc.pages if p.table_id == table for c in p.cells]
        if not ids:
            return {"missing": table}
        if self.narrow_focus:
            ids = [ref for ref in ids if self.directive.allows_ref(ref)]
        if not ids:
            return {"missing": table}
        preview = tools.read_evidence_table(doc, ids[0])
        for item in preview.cells:
            ref = item.evidence_id
            if not ref or ref not in ids:
                continue
            cell = doc.cell(ref.split(":")[-1])
            evidence = tools.drilldown(
                ref, self.now, allow_raw=self.permissions.allow_raw_disclosure_text
            )
            if self.narrow_focus:
                project_preview(evidence, set(ids))
                # Revision notes can describe unrelated corrections in the same filing.
                for entry in evidence.revision_chain:
                    if entry.revision_no > 1:
                        entry.summary_of_change = "原表更正, 以所选科目的前后值为准。"
            if doc.source_id not in self.sources:
                permitted = {
                    d.revision_no
                    for d in load_disclosures()
                    if d.document_key == doc.document_key and d.document_id in self.sources
                }
                evidence.revision_chain = [
                    r.model_copy(update={"previous_value": None})
                    for r in evidence.revision_chain
                    if r.revision_no in permitted
                ]
            self.evidence[ref] = evidence
            self.values[ref] = cell.value
            self.periods[ref] = cell.period
            self.labels[ref] = cell.label
            self.units[ref] = preview.inherited_unit
        return {
            "unit": preview.inherited_unit,
            "cells": {r: str(self.values[r]) for r in ids if r in self.values},
        }

    def record_market(
        self, subject: str, data: BehaviorPressureSnapshotV1_0 | None
    ) -> dict[str, Any]:
        if (
            not data
            or data.score is None
            or data.instrument.instrument_id != subject
            or max(
                data.pit_lineage.assessment_revision_known_at,
                data.pit_lineage.max_input_revision_known_at,
                data.generated_at,
                data.as_of,
            )
            > self.now
        ):
            self.gaps.append("缺少该标的在研究时点可用的授权量价快照。")
            return {"available": False}
        self.market = data
        key = f"behavior:{data.assessment_id}"
        self.period_focus = key
        self.evidence[key] = v.EvidenceDrilldownV3(
            schema_version="3.0",
            evidence_id=key,
            document_key="behavior-pressure",
            document_version=str(data.assessment_id),
            section_path=[subject, "收盘后市场结构", data.formula_version],
            as_of=self.now,
            redacted=True,
            redaction_reason="仅提供已授权的派生指标和快照定位。",
            revision_chain=[],
        )
        self.values[key] = Decimal(data.score)
        self.labels[key] = "市场结构研究指数"
        self.periods[key] = f"{data.window_start.date()}至{data.window_end.date()}"
        self.units[key] = "分"
        analogs = data.historical_analogs
        n = analogs.sample_count if analogs else 0
        if n < 50:
            self.gaps.append("可比历史样本不足 50 个。暂不展示历史区间。")
        return {
            "score": data.score,
            "evidence_id": key,
            "sample_size": n,
            "ranges": [r.model_dump(mode="json") for r in analogs.ranges]
            if analogs and n >= 50
            else [],
        }

    def period_metric(self, arg: PeriodMetric) -> dict[str, Any]:
        """Read only PIT-authorized fiscal windows. Never substitute YTD for a missing quarter."""
        if arg.period != "latest" and not re.fullmatch(r"\d{4}(Q[1-4]|H1|FY)", arg.period):
            raise ValueError("invalid fiscal period")
        if (
            arg.window != "cumulative"
            and "calc-visualization" not in self.permissions.enabled_plugin_ids
        ):
            raise PermissionError("calculation permission required")
        doc = tools.lookup_document(
            arg.subject,
            self.now,
            None if arg.period == "latest" else arg.period,
            allowed_sources=self.sources,
        )
        if not doc:
            self.gaps.append(f"未取得已授权的 {arg.period} 期间报表。")
            return {"missing": arg.period}
        table = "income" if arg.metric == "profit" else "cash_flow"
        self.read(doc, table)
        key = doc.cell(arg.metric).evidence_id
        self.period_focus = key
        self.periods[key] = f"{doc.period_start}至{doc.period_end}累计"
        if arg.window == "cumulative":
            return {
                "value": str(self.values[key]),
                "unit": self.units[key],
                "window": self.periods[key],
                "evidence_id": key,
            }
        if doc.scope != "consolidated" or doc.fiscal_year_end != "12-31":
            self.gaps.append("财年或合并口径不符。仅列示原报表累计值。")
            return {"missing": arg.window}
        if arg.window == "yoy":
            prior = f"{doc.document_id}:prior_{arg.metric}"
            if prior not in self.values:
                self.gaps.append("缺少同口径上年同期累计值。")
                return {"missing": arg.window}
            result = f"{doc.document_id}:yoy_{arg.metric}"
            self.compute(result, [key, prior], "subtract", "同期累计金额同比变动")
            self.period_focus = result
            return {
                "change": str(self.values[result]),
                "window": self.periods[result],
                "unit": self.units[result],
                "calculation_id": result,
            }
        quarter = doc.period.replace("FY", "Q4").replace("H1", "Q2")
        values = {
            quarter: (
                key,
                tools.Operand(self.values[key], self.units[key], doc.currency, doc.scope),
            )
        }
        prior_periods = {"Q4": "Q3", "Q3": "H1", "Q2": "Q1"}
        if quarter[-2:] in prior_periods:
            previous = tools.lookup_document(
                arg.subject,
                self.now,
                quarter[:4] + prior_periods[quarter[-2:]],
                allowed_sources=self.sources,
            )
            if (
                previous
                and previous.scope == doc.scope
                and previous.fiscal_year_end == doc.fiscal_year_end
            ):
                self.read(previous, table)
                old = previous.cell(arg.metric).evidence_id
                values[previous.period.replace("H1", "Q2")] = (
                    old,
                    tools.Operand(
                        self.values[old], self.units[old], previous.currency, previous.scope
                    ),
                )
        try:
            window = tools.period_metric(values, quarter, arg.window)
        except ValueError:
            self.gaps.append(
                "缺少上半年累计经营现金流, 单季金额未知。"
                if quarter.endswith("Q3") and arg.window == "single" and arg.metric == "cash"
                else f"{quarter} 缺少所需的连续累计报表。无法复算单季、环比或滚动四季。"
            )
            return {"missing": arg.window}
        if len(window.evidence_ids) == 2:
            result = f"{doc.document_id}:single_{arg.metric}"
            self.compute(result, list(window.evidence_ids), "subtract", "单季金额")
            if Fraction(self.values[result]) != window.result:
                raise ValueError("quarter reconciliation mismatch")
            self.period_focus = result
            self.periods[result] = quarter + "单季"
        return {
            "value": str(window.result),
            "unit": window.unit,
            "window": list(window.quarters),
            "evidence_ids": list(window.evidence_ids),
        }

    def read_materials(self) -> dict[str, Any]:
        self.request.validate_materials([m for m, _ in self.materials])
        candidates: list[tuple[v.UserMaterialV3, int, MaterialCell]] = []
        for m, text in self.materials:
            if m.skipped_ranges or m.status == "partial":
                self.gaps.append("附件含未解析区域, 请核对所选页或工作表。")
            if any(not w.verified for w in m.low_confidence_cells):
                self.gaps.append("低置信度单元格未确认, 不能用于计算。")
            if m.kind == "public_url" and (
                not self.permissions.allow_governed_web
                or "governed-web" not in self.permissions.enabled_plugin_ids
                or m.expires_at - timedelta(days=7) > self.now
            ):
                self.gaps.append("网页访问已撤销或内容晚于研究截止时间。")
                continue
            if m.status == "failed" or m.expires_at <= datetime.now(UTC):
                self.gaps.append("附件已失效或损坏, 请重新上传。")
                continue
            for i, cell in enumerate(material_cells(text)):
                if any(
                    not w.verified and w.location in cell.location for w in m.low_confidence_cells
                ):
                    continue
                if self.narrow_focus:
                    matched = set(topics(cell.label))
                    if self.focus in matched and not matched.intersection(
                        self.directive.excluded_topics
                    ):
                        candidates.append((m, i, cell))
                    continue
                pattern = {
                    "profit": "净利润",
                    "cash": "经营.*现金",
                    "inventory": "存货",
                    "receivables": "应收",
                    "payables": "应付",
                    "other": "其他调整",
                }[self.focus]
                if re.search(pattern, cell.label):
                    candidates.append((m, i, cell))
        selected = select_period([c for _, _, c in candidates], self.q)
        if not selected and any(c.period for _, _, c in candidates):
            self.gaps.append("附件缺少所问期间的对应数值或表头, 请核对季度、累计区间和财年。")
            return {"evidence_ids": []}
        if len(selected) > 1 or (candidates and not selected):
            self.gaps.append(
                "附件期间或列存在歧义, 请补充本期与上期表头或指定报告期间、工作表及单元格。"
            )
            return {"evidence_ids": []}
        for m, i, cell in candidates:
            if not selected or cell != selected[0]:
                continue
            ref = f"{m.material_id}:{i}"
            self.values[ref] = cell.value
            self.labels[ref] = {
                "profit": "净利润",
                "cash": "经营现金流",
                "inventory": "存货",
                "receivables": "应收",
                "payables": "应付",
                "other": "其他调整",
                "revenue": "营业收入",
                "bills": "票据",
                "market": "市场结构",
                "overseas": "海外业务",
            }[self.focus]
            self.units[ref] = cell.unit
            self.periods[ref] = cell.period[:256] or "期间未标明"
            if cell.unit == "未标明":
                self.gaps.append("附件未标明单位, 请核对原表后再作计算。")
            coord = cell.location[:128]
            preview = v.MergedTablePreviewV3(
                schema_version="3.0",
                title=coord,
                inherited_header_rows=[list(cell.headers)] if cell.headers else [],
                inherited_unit=cell.unit,
                first_page=cell.page or 1,
                last_page=cell.page or 1,
                highlighted_row_idx=cell.row,
                highlighted_col_idx=cell.column,
                cells=[
                    v.MergedTableCellV3(
                        schema_version="3.0",
                        page=cell.page or 1,
                        row_idx=cell.row,
                        col_idx=cell.column,
                        text=str(cell.value),
                        evidence_id=ref,
                    )
                ],
            )
            self.evidence[ref] = v.EvidenceDrilldownV3(
                schema_version="3.0",
                evidence_id=ref,
                document_key=str(m.material_id),
                document_version=str(m.material_id),
                section_path=[coord, self.periods[ref]],
                page=cell.page,
                as_of=self.now,
                redacted=False,
                table_preview=preview,
                revision_chain=[],
            )
        if not self.evidence:
            self.gaps.append("仅凭所选附件无法回答, 请补充含所问科目的可核对原表。")
        return {"evidence_ids": list(self.evidence)}

    @property
    def read_docs(self) -> list[SyntheticDisclosureV3]:
        read = {r.split(":")[0] for r in self.values}
        return sorted(
            (d for d in self.docs.values() if d.document_id in read),
            key=lambda d: (d.period_end, d.revision_no, d.known_at),
            reverse=True,
        )

    def compute(
        self,
        key: str,
        refs: list[str],
        op: Literal["ratio", "subtract", "sum", "percentage_point_change"],
        label: str,
    ) -> None:
        if not all(r in self.values for r in refs):
            return
        nums = [self.values[r] for r in refs]
        prior = self.traces.get(key)
        if prior and prior.operand_evidence_ids == refs and prior.operands == nums:
            return
        if op == "ratio" and nums[1] <= 0:
            self.gaps.append("净利润非正, 仅报告绝对额, 暂缓比率解读。")
            return
        unit = {"ratio": "%", "percentage_point_change": "百分点"}.get(op, self.units[refs[0]])
        names = [f"x{i}" for i in range(len(nums))]
        expr = "x0/x1*100" if op == "ratio" else "+".join(names) if op == "sum" else "x0-x1"
        exact = tools.calc_financial_metric(expr, dict(zip(names, nums, strict=True)))
        number = Decimal(exact.numerator) / Decimal(exact.denominator)
        period = " / ".join(dict.fromkeys(self.periods[r] for r in refs))
        self.traces[key] = v.CalculationTraceV3(
            schema_version="3.0",
            calculation_id=key,
            operator=op,
            operand_evidence_ids=refs,
            operands=nums,
            unit=unit,
            period=period,
            scope="consolidated",
            result=number if Fraction(number) == exact else None,
            numerator=exact.numerator,
            denominator=exact.denominator,
        )
        if Fraction(number) == exact:
            self.values[key] = number
            self.labels[key] = label
            self.periods[key] = period
            self.units[key] = unit

    def calculate(self, peers: bool) -> None:
        docs = [
            d for d in self.read_docs if d.scope == "consolidated" and d.fiscal_year_end == "12-31"
        ]
        for d in docs:
            prefix = d.document_id + ":"
            if not peers:
                for key in (*DRIVERS, "cash"):
                    if prefix + key in self.values:
                        self.compute(
                            prefix + "delta_" + key,
                            [prefix + key, prefix + "prior_" + key],
                            "subtract",
                            self.labels[prefix + key] + "同比变动",
                        )
                if "高出" in self.q:
                    self.compute(
                        prefix + "gap",
                        [prefix + "profit", prefix + "cash"],
                        "subtract",
                        "利润减现金",
                    )
                else:
                    self.compute(
                        prefix + "gap",
                        [prefix + "cash", prefix + "profit"],
                        "subtract",
                        "现金减利润",
                    )
                self.compute(
                    prefix + "bridge", [prefix + k for k in DRIVERS], "sum", "调节后现金净流量"
                )
                self.compute(
                    prefix + "drag",
                    [prefix + "receivables", prefix + "inventory"],
                    "sum",
                    "应收及存货合计",
                )
                if "抵消" in self.q:
                    self.compute(
                        prefix + "offset",
                        [prefix + "delta_profit", prefix + "delta_payables"],
                        "sum",
                        "利润与经营应付合计抵消",
                    )
            if CASH not in self.methods.allowed:
                continue
            for part in ("", "prior_"):
                root = prefix + part
                self.compute(
                    root + "ratio", [root + "cash", root + "profit"], "ratio", "现金利润比"
                )
            self.compute(
                prefix + "ratio_pp",
                [prefix + "ratio", prefix + "prior_ratio"],
                "percentage_point_change",
                "现金利润比同比变化",
            )
        for i, a in enumerate(docs):
            for b in docs[i + 1 :]:
                if peers != (a.company_id != b.company_id):
                    continue
                if peers and (a.period_start, a.period_end) != (b.period_start, b.period_end):
                    continue
                if not peers and a.period != b.period and a.period[-2:] != b.period[-2:]:
                    continue
                for key in ("cash", "profit", "ratio", "receivables", "inventory"):
                    refs = [d.document_id + ":" + key for d in (a, b)]
                    if not all(r in self.values for r in refs):
                        continue
                    if peers:
                        refs.sort(
                            key=lambda r: self.values[r], reverse=key in ("cash", "profit", "ratio")
                        )
                    left, right = [self.docs[r.split(":")[0]] for r in refs]
                    title = (
                        left.display_name + "减" + right.display_name
                        if peers
                        else "更正变动"
                        if a.period == b.period
                        else "跨表同比变化"
                    )
                    self.compute(
                        "diff:" + ":".join(refs),
                        refs,
                        "percentage_point_change" if key == "ratio" else "subtract",
                        self.labels[refs[0]] + " · " + title,
                    )
