# ruff: noqa: RUF001  # Localized Chinese punctuation.
"""V3 workbench orchestration. The HTTP layer only supplies authenticated calls."""

from __future__ import annotations

import asyncio
import base64
import hashlib
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4, uuid5

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncEngine

from stock_assistant.common.errors import ApplicationError, ErrorCode
from stock_assistant.common.time import utc_now
from stock_assistant.contracts import research_v3 as v
from stock_assistant.modules.research import v3_catalog, v3_workbench
from stock_assistant.modules.research.v3_evidence import source_ids
from stock_assistant.modules.research.v3_harness_methods import canonical
from stock_assistant.modules.research.v3_harness_runtime import PLUGINS
from stock_assistant.modules.research.v3_pdf import evidence_appendix, render_pdf
from stock_assistant.modules.research.v3_questions import match_report, selection_action
from stock_assistant.modules.research.v3_tools import resolve_input, resolve_scope
from stock_assistant.platform.db.v3_access import (
    change_permissions,
    current,
    missing,
    require,
    session_access,
)
from stock_assistant.platform.db.v3_finance import Finance, check_binding
from stock_assistant.platform.db.v3_history import History
from stock_assistant.platform.db.v3_inputs import Inputs, load_materials
from stock_assistant.platform.db.v3_transactions import (
    VISIBLE_HYPOTHESIS,
    fingerprint,
    one,
    rows,
    write,
)
from stock_assistant.platform.db.v3_worker import ResponsesSettings, configured_repository


def call[T: v.V3Contract](request: v.ResearchCallV3[Any], payload: T) -> v.ResearchCallV3[T]:
    return v.ResearchCallV3(
        schema_version="3.0",
        principal=request.principal,
        request_id=request.request_id,
        correlation_id=request.correlation_id,
        payload=payload,
    )


def subjects(question: str, body: v.ResearchRequestCreateV3) -> list[v.ResearchSubjectRefV3]:
    result = resolve_scope(question, body.as_of or utc_now())
    if result.needs_confirmation and result.candidates:
        raise ApplicationError(ErrorCode.CONFLICT, "CONFIRM_SUBJECTS")
    return [
        v.ResearchSubjectRefV3(
            schema_version="3.0", ref=x.ref, display_name=x.display_name, kind=x.kind
        )
        for x in result.candidates
    ]


def answer(report: v.ReportVersionV3, p: v.FollowUpQuestionRequestV3) -> v.FollowUpQuestionResultV3:
    selected = p.selection_ref
    summary = report.summary_30s
    statement = summary.core_answer
    refs = evidence_appendix(report)
    calculation_id = None
    claims = [c for s in report.sections_full for c in s.plain_blocks]
    if selected:
        options = {
            x.claim_id: (x.text, x.evidence_ids)
            for s in report.sections_full
            for x in s.plain_blocks + s.professional_blocks
        }
        metrics = {
            x.metric_id: (f"{x.label} {x.value} {x.unit}（{x.period}）", x.evidence_ids)
            for x in summary.metrics
        }
        points = {
            x.chart_point_id: (
                x.incomparable_reason or f"{x.label} {x.value} {x.unit}（{x.period}）",
                x.evidence_ids,
            )
            for ch in report.charts_3m
            for x in ch.points
        }
        hit = (
            options.get(selected.claim_id)
            if selected.claim_id
            else metrics.get(selected.metric_id)
            if selected.metric_id
            else points.get(selected.chart_point_id or "")
        )
        if not hit:
            raise missing()
        statement, refs = hit
        calculations = {c.claim_id: c.calculation_id for c in claims}
        calculations.update({m.metric_id: m.calculation_id for m in summary.metrics})
        calculations.update(
            {
                pt.chart_point_id: pt.calculation_id
                for chart in report.charts_3m
                for pt in chart.points
            }
        )
        calculation_id = calculations.get(
            selected.claim_id or selected.metric_id or selected.chart_point_id or ""
        )
    contextual = selection_action(p.question) if selected else None
    action = p.quick_action or contextual
    if action is None or (action == "explain" and not contextual):
        hit = match_report(report, p.question)
        if hit is None or (selected and not set(source_ids(report, refs)).intersection(hit[1])):
            return v.FollowUpQuestionResultV3(
                schema_version="3.0",
                mode=p.mode,
                report_version=report.version,
                answer="当前报告证据不足以回答该问题",
                evidence_ids=[],
                suggested_investigation="可继续调查并补充与问题相关的原始资料。",
            )
        statement, refs = hit
    refs = source_ids(report, refs)
    if action == "suggest_hypothesis":
        suggestion = next((c for c in claims if c.category == "hypothesis"), None)
        statement = suggestion.text if suggestion else "本版没有绑定证据的可核验判断。"
        refs = suggestion.evidence_ids if suggestion else []
    elif action == "recalculate":
        trace = next((t for t in report.calculations if t.calculation_id == calculation_id), None)
        if trace:
            value = (
                str(trace.result)
                if trace.result is not None
                else f"{trace.numerator}/{trace.denominator}"
            )
            operands = ", ".join(map(str, trace.operands))
            formula = (
                f"{trace.period} {trace.scope} {trace.operator}({operands}) = {value} {trace.unit}"
            )
            statement = formula if p.quick_action else f"{statement} 复算结果为 {formula}"
            refs = source_ids(report, trace.operand_evidence_ids)
        else:
            statement += "。所选内容没有单独的复算记录。"
    elif action == "view_evidence":
        statement = statement.rstrip("。") + "。本版引用 " + ("、".join(refs) or "无")
    elif action == "find_counter_evidence":
        statement = " ".join(
            c.alternative_explanation
            for c in claims
            if c.alternative_explanation and set(c.evidence_ids).intersection(refs)
        )
        if not statement:
            statement = "本版没有更多已核实的反证。"
    return v.FollowUpQuestionResultV3(
        schema_version="3.0",
        mode=p.mode,
        report_version=report.version,
        answer=statement,
        evidence_ids=source_ids(report, refs),
        suggested_investigation=summary.next_step,
    )


class Workbench(History, Inputs, Finance):
    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine
        self.repo = configured_repository(engine)
        self.get_budget = self.repo.get_budget
        self.set_budget = self.repo.set_budget
        self.storage = self.repo.storage
        self.get_session = self.repo.load_session
        self.operate_session = self.repo.operate_session
        self.deletion_preview = self.repo.deletion_preview
        self.delete_session = self.repo.tombstone

    async def bootstrap(self, request: v.ResearchCallV3[v.V3Contract]) -> v.WorkbenchBootstrapV3:
        actor = await current(self.engine, request.principal)
        result = v3_catalog.bootstrap(actor)
        result.budget = await self.repo.budget(actor.actor_id)
        if ResponsesSettings().prices() and actor.permissions.allow_external_model_export:
            result.mode = "live_astra"
        if "history-hypotheses" in actor.permissions.enabled_plugin_ids:
            page = await self.repo.list_sessions(call(request, v.PageQueryV3(schema_version="3.0")))
            result.recent_unfinished = [
                x
                for x in page.items
                if x.execution_status in {"queued", "running", "paused", "failed"}
            ][:5]
            async with self.engine.connect() as db:
                data = await one(
                    db,
                    f"""
                        SELECT count(*) AS n FROM v3_hypotheses h
                        WHERE owner_actor_id=:o AND {VISIBLE_HYPOTHESIS} AND
                        status IN ('pending','needs_supplement') AND next_review_at<=now()
                        """,  # noqa: S608 - fixed visibility predicate
                    o=actor.actor_id,
                )
                result.due_hypothesis_count = data["n"]
        return result

    async def resolve(
        self, request: v.ResearchCallV3[v.ResolveQueryV3]
    ) -> v.InputResolutionResultV3:
        require(request.principal.permissions, "instrument-directory")
        from stock_assistant.platform.sources.sec_edgar import SecEdgar

        extra = await SecEdgar(self.engine).directory(request.payload.as_of)
        result = v3_catalog.resolve(request.payload, extra)
        if any(c.ref.startswith(("XNAS:", "XNYS:")) for c in result.candidates):
            return result
        return resolve_input(request.payload.q, request.payload.as_of)

    async def methods(self, request: v.ResearchCallV3[v.V3Contract]) -> v.MethodCatalogV3:
        return v3_catalog.methods()

    async def plugins(self, request: v.ResearchCallV3[v.V3Contract]) -> v.PluginCatalogV3:
        catalog = v3_catalog.plugins(await current(self.engine, request.principal))
        async with self.engine.connect() as c:
            data = await rows(
                c,
                """
                SELECT DISTINCT tool FROM v3_run_records r
                JOIN v3_research_sessions s USING(owner_actor_id,session_id)
                CROSS JOIN LATERAL jsonb_array_elements_text(r.checkpoint_json->'calls') tool
                WHERE r.owner_actor_id=:o AND s.deleted_at IS NULL AND s.expires_at>now()
            """,
                o=request.principal.actor_id,
            )
            published = await rows(
                c,
                """
                SELECT 1 FROM v3_research_sessions WHERE owner_actor_id=:o
                AND execution_status='succeeded' AND deleted_at IS NULL AND expires_at>now()
                LIMIT 1
            """,
                o=request.principal.actor_id,
            )
        called = {PLUGINS.get(r["tool"]) for r in data}
        if published:
            called.add("report-delivery")
        for item in catalog.items:
            if not item.enabled:
                item.last_call_status = "blocked"
                item.failure_reason = "当前授权或插件设置不允许调用。"
            elif item.plugin_id in called:
                item.last_call_status = "succeeded"
        return catalog

    async def list_sessions(
        self, request: v.ResearchCallV3[v.PageQueryV3]
    ) -> v.ResearchSessionPageV3:
        require(request.principal.permissions, "history-hypotheses")
        return await self.repo.list_sessions(request)

    async def patch_plugin(self, request: v.ResearchCallV3[v.PluginChangeV3]) -> v.PluginStatusV3:
        perms = await change_permissions(
            self.engine,
            request.principal,
            request.principal.permissions,
            request.payload,
            request.idempotency_key or "",
        )
        catalog = v3_catalog.plugins(request.principal.model_copy(update={"permissions": perms}))
        return next(x for x in catalog.items if x.plugin_id == request.payload.plugin_id)

    async def _resolve_template(
        self, owner: str, body: v.ResearchRequestCreateV3
    ) -> v.ResearchRequestCreateV3:
        if body.template_id is None:
            return body.model_copy(deep=True)
        template = await self.template(owner, body.template_id)
        merged = template.model_dump(
            include={"preset_id", "source_policy", "allowed_sources", "depth", "output"}
        )
        explicit = body.model_dump(exclude_unset=True)
        if "output" in explicit:
            explicit["output"] = merged["output"] | explicit["output"]
        if (
            "source_policy" in explicit
            and body.source_policy != template.source_policy
            and "allowed_sources" not in explicit
        ):
            merged["allowed_sources"] = []
        merged.update(explicit)
        a, b = body.method_preferences, template.method_preferences
        excluded = {canonical(k) for k in a.excluded + b.excluded}
        selected = a.required if "method_preferences" in explicit else b.required
        merged["method_preferences"] = {
            "schema_version": "3.0",
            "excluded": sorted(excluded),
            "required": sorted({canonical(k) for k in selected} - excluded),
            "auto_enabled": a.auto_enabled
            if "auto_enabled" in a.model_fields_set
            else b.auto_enabled,
        }
        try:
            return v.ResearchRequestCreateV3.model_validate(merged)
        except ValidationError as exc:
            raise ApplicationError(ErrorCode.UNPROCESSABLE, "INVALID_TEMPLATE_SCOPE") from exc

    async def preflight(
        self, request: v.ResearchCallV3[v.ResearchRequestCreateV3]
    ) -> v.ResearchPreflightResultV3:
        body = await self._resolve_template(request.principal.actor_id, request.payload)
        if request.lab_binding_id:
            actor = await current(self.engine, request.principal)
            require(actor.permissions, "material-reader")
            async with self.engine.connect() as db:
                await check_binding(db, actor.actor_id, request.lab_binding_id, body)
        return v3_workbench.preflight(body)

    async def create_session(
        self, request: v.ResearchCallV3[v.ResearchRequestCreateV3]
    ) -> v.ResearchSessionAcceptedV3:
        actor = await current(self.engine, request.principal)
        body = await self._resolve_template(actor.actor_id, request.payload)
        body = v3_workbench.resolved_request(body)
        if body.source_policy == "attachments_only":
            body.allowed_sources = []
        if body.source_policy == "custom" and not body.allowed_sources:
            raise ApplicationError(ErrorCode.UNPROCESSABLE, "CUSTOM_SOURCES_REQUIRED")
        if body.material_refs:
            require(actor.permissions, "material-reader")
            materials = await load_materials(self.engine, actor.actor_id, body.material_refs)
            if any(m.kind == "public_url" for m, _ in materials):
                require(actor.permissions, "governed-web")
                if not actor.permissions.allow_governed_web:
                    raise ApplicationError(ErrorCode.RIGHTS_BLOCKED, "WEB_DENIED")
        if (
            not body.subjects
            and body.source_policy != "attachments_only"
            and "instrument-directory" in actor.permissions.enabled_plugin_ids
        ):
            resolution = await self.resolve(
                call(
                    request,
                    v.ResolveQueryV3(
                        schema_version="3.0", q=body.question, as_of=body.as_of or utc_now()
                    ),
                )
            )
            resolution = v3_catalog.without_background(resolution)
            if resolution.needs_confirmation and resolution.candidates:
                raise ApplicationError(ErrorCode.CONFLICT, "CONFIRM_SUBJECTS")
            body.subjects = [
                v.ResearchSubjectRefV3(
                    schema_version="3.0", ref=c.ref, display_name=c.display_name, kind=c.kind
                )
                for c in resolution.candidates
            ]
        return await self.repo.enqueue(
            request.model_copy(update={"principal": actor, "payload": body})
        )

    async def events(self, request: v.ResearchCallV3[v.SessionEventsQueryV3]) -> v.RunEventPageV3:
        return await self.repo.read_events(request)

    async def _report(
        self, actor: v.V3PersonaSummary, sid: UUID, version: int | str
    ) -> v.ReportVersionV3:
        grants = await session_access(self.engine, actor, sid)
        require(grants, "report-delivery")
        async with self.engine.connect() as db:
            row = await one(
                db,
                """
                    SELECT report_json FROM v3_report_versions WHERE owner_actor_id=:o AND
                    session_id=:sid AND (cast(:v as integer) IS NULL OR version=:v) ORDER BY
                    version DESC LIMIT 1
                    """,
                o=actor.actor_id,
                sid=sid,
                v=None if version == "latest" else version,
            )
        report = v.ReportVersionV3.model_validate(row["report_json"])
        if report.calculations:
            require(grants, "calc-visualization")
        if any(
            ref.startswith(("get_period_metric:", "get_market_snapshot:"))
            for method in report.methods_ledger
            for ref in method.tool_result_refs
        ):
            require(grants, "financials-market")
        return report

    async def report(self, request: v.ResearchCallV3[v.ReportQueryV3]) -> v.ReportVersionV3:
        return await self._report(
            request.principal, request.payload.session_id, request.payload.version
        )

    async def evidence(self, request: v.ResearchCallV3[v.EvidenceQueryV3]) -> v.EvidenceDrilldownV3:
        return await self.repo.read_evidence(request)

    async def follow_up(
        self, request: v.ResearchCallV3[v.ResourceChangeV3[v.FollowUpQuestionRequestV3]]
    ) -> v.FollowUpQuestionResultV3:
        sid, p = request.payload.resource_id, request.payload.body
        report = await self._report(request.principal, sid, p.report_version)
        if p.mode == "grounded_qa":
            return answer(report, p)
        session = await self.get_session(
            call(request, v.SessionQueryV3(schema_version="3.0", session_id=sid))
        )
        update = session.request.model_copy(deep=True)
        grants = await session_access(self.engine, request.principal, sid)
        if p.additional_sources:
            permitted = set(update.allowed_sources or ["synthetic-disclosures"])
            if (
                update.source_policy == "attachments_only"
                or not set(p.additional_sources) <= permitted
            ):
                raise ApplicationError(ErrorCode.RIGHTS_BLOCKED, "SOURCE_EXPANSION_REQUIRES_FORK")
        update.question = p.question
        additions = (
            subjects(p.question, update)
            if update.source_policy != "attachments_only"
            and "instrument-directory" in grants.enabled_plugin_ids
            else []
        )
        combined = {s.ref: s for s in update.subjects + additions}
        if len(combined) > 3:
            raise ApplicationError(ErrorCode.UNPROCESSABLE, "TOO_MANY_COMPANIES")
        update.subjects = list(combined.values())
        names = "、".join(f"{s.display_name}（{s.ref}）" for s in update.subjects)
        inherited = list(update.allowed_sources)
        if not inherited and update.source_policy != "attachments_only":
            inherited.append("正式披露（synthetic-disclosures）")
        if update.material_refs:
            inherited.append(f"本会话的 {len(update.material_refs)} 份附件")
        scope = [
            p.question,
            "研究对象：" + (names or "仅限本会话资料"),
            "资料范围：继承"
            + ("、".join(inherited) or "附件范围")
            + "；追加核查"
            + ("、".join(p.additional_sources) or "无新增来源"),
            "信息截点：" + session.as_of.isoformat(),
        ]
        estimate = (
            Decimal(0)
            if session.model_mode == "offline_deterministic"
            else session.budget.limit_units
        )
        result = v.FollowUpQuestionResultV3(
            schema_version="3.0",
            mode=p.mode,
            report_version=p.report_version,
            answer="确认调查范围和费用后开始。",
            evidence_ids=[],
            additional_scope=scope,
            estimated_budget_units=estimate,
        )
        # The frozen wire contract has no preview token. Bind the resolved scope, grants,
        # version and cost to an owner/session-scoped digest. Never enqueue a preview.
        digest = hashlib.sha256(
            "|".join(
                (
                    str(sid),
                    str(session.directive_version),
                    fingerprint(update),
                    fingerprint(p.model_copy(update={"confirmed_budget_units": None})),
                    fingerprint(grants),
                    fingerprint(result),
                )
            ).encode()
        ).hexdigest()
        if p.confirmed_budget_units is None:
            if (
                session.latest_report_version != p.report_version
                or session.execution_status != "succeeded"
            ):
                raise ApplicationError(
                    ErrorCode.VERSION_CONFLICT, "PREVIEW_REQUIRES_LATEST_VERSION"
                )
            async with self.engine.begin() as db:
                await write(
                    db,
                    """INSERT INTO v3_outbox_messages
                    (message_id,owner_actor_id,session_id,task_name,idempotency_key,payload_json,dispatched_at)
                    VALUES(:id,:owner,:sid,'investigation.preview',:digest,'{}',now())
                    ON CONFLICT(owner_actor_id,task_name,idempotency_key) DO NOTHING""",
                    id=uuid4(),
                    owner=request.principal.actor_id,
                    sid=sid,
                    digest=digest,
                )
        else:
            if p.confirmed_budget_units < estimate:
                raise ApplicationError(ErrorCode.BUDGET_EXHAUSTED, "CONFIRMED_LIMIT_TOO_LOW")
            result.accepted = await self.repo.continue_session(
                request, update, preview=(digest, session.directive_version)
            )
            result.answer = "已启动后续调查。"
        return result

    async def compare(
        self, request: v.ResearchCallV3[v.ComparisonQueryV3]
    ) -> v.ReportVersionComparisonV3:
        from stock_assistant.modules.research.v3_comparison import compare_versions

        p = request.payload
        grants = await session_access(self.engine, request.principal, p.session_id)
        require(grants, "history-hypotheses")
        base = await self._report(request.principal, p.session_id, p.base)
        target = await self._report(request.principal, p.session_id, p.target)
        return compare_versions(base, target)

    async def export_report(
        self, request: v.ResearchCallV3[v.ResourceChangeV3[v.ExportRequestV3]]
    ) -> v.ExportResultV3:
        sid, p = request.payload.resource_id, request.payload.body
        report = await self._report(request.principal, sid, p.report_version)
        _, pages = await asyncio.to_thread(render_pdf, report, p.export_kind)
        await self._report(request.principal, sid, p.report_version)
        key = None if p.preview_only else uuid5(sid, f"{p.report_version}:{p.export_kind}")
        return v.ExportResultV3(
            **p.model_dump(),
            as_of=report.as_of,
            scope=report.scope,
            estimated_pages=pages,
            evidence_appendix=evidence_appendix(report),
            export_id=key,
            download_url=f"/api/v3/research-sessions/{sid}/exports/{key}/download" if key else None,
        )

    async def download(self, request: v.ResearchCallV3[v.DownloadQueryV3]) -> v.PdfDocumentV3:
        p = request.payload
        async with self.engine.connect() as db:
            versions = await rows(
                db,
                "SELECT version FROM v3_report_versions WHERE owner_actor_id=:o AND session_id=:s",
                o=request.principal.actor_id,
                s=p.session_id,
            )
        kinds: tuple[v.ExportKindV3, ...] = ("one_page_pdf", "full_report_pdf")
        for row in versions:
            for kind in kinds:
                if uuid5(p.session_id, f"{row['version']}:{kind}") == p.export_id:
                    report = await self._report(request.principal, p.session_id, row["version"])
                    pdf, _ = await asyncio.to_thread(render_pdf, report, kind)
                    await self._report(request.principal, p.session_id, row["version"])
                    return v.PdfDocumentV3(
                        schema_version="3.0", content_base64=base64.b64encode(pdf).decode()
                    )
        raise missing()
