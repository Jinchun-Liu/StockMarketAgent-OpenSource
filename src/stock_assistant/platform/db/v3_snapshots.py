"""Build all views once and persist the version, evidence closure and pages atomically."""

import json
import secrets
from collections import defaultdict
from collections.abc import Iterable, Iterator
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from stock_assistant.common.errors import ApplicationError, ErrorCode
from stock_assistant.contracts import finance_v3 as f
from stock_assistant.contracts import research_v3 as v
from stock_assistant.modules.research import finance_lab, finance_market, finance_metrics
from stock_assistant.modules.research.finance_math import SplitEvent, Trace, Traces, key
from stock_assistant.modules.research.finance_pages import batches, overview, page
from stock_assistant.modules.research.v3_corpus import visible_disclosures
from stock_assistant.modules.research.v3_directive import resolve_directive
from stock_assistant.modules.research.v3_evidence import resolve_leaves, validate_bindings
from stock_assistant.modules.research.v3_pdf import evidence_appendix
from stock_assistant.modules.research.v3_tools import drilldown
from stock_assistant.platform.db import v3_eod, v3_market_bars
from stock_assistant.platform.db.v3_acquisition import sealed
from stock_assistant.platform.db.v3_transactions import Lease, rows, write
from stock_assistant.platform.sources import us_eod_market as eod
from stock_assistant.platform.sources.sec_edgar import SecPolicy

type Pages = Iterable[tuple[str, f.AnalysisPageV3]]


class SnapshotPages:
    """Materialize non-trace pages and stream trace pages on demand to bound heap."""

    def __init__(
        self,
        pages: list[tuple[str, f.AnalysisPageV3]],
        traces: Traces,
        sources: dict[str, f.AnalysisSourceV3],
        *,
        calculations: list[v.CalculationTraceV3] = (),  # type: ignore[assignment]
        subject: str,
        as_of: datetime,
        authenticity: str,
        sid: UUID,
        version: int,
    ) -> None:
        self._pages = pages
        self._traces = traces
        self._sources = sources
        self._calculations = list(calculations)
        self._subject = subject
        self._as_of = as_of
        self._authenticity = authenticity
        self._sid = sid
        self._version = version
        self._source_costs: dict[str, int] = {}

    @property
    def has_traces(self) -> bool:
        return bool(self._traces or self._calculations)

    @property
    def evidence_refs(self) -> set[str]:
        refs = {src.evidence_id for _, p in self._pages for src in p.sources}
        for trace in self._traces.values():
            refs.update(trace.evidence_ids())
        if self._calculations:
            registered = {c.calculation_id: c for c in self._calculations}
            refs.update(resolve_leaves(registered, registered))
        return refs

    def catalog_sources(self, refs: Iterable[str]) -> list[dict[str, Any]]:
        return [
            json.loads(self._sources[eid].model_dump_json()) for eid in refs if eid in self._sources
        ]

    def catalog_meta(self) -> dict[str, Any]:
        if not self._pages:
            return {}
        return dict(
            json.loads(
                self._pages[0][1].model_dump_json(
                    include={"session_id", "version", "as_of", "data_authenticity"}
                )
            )
        )

    def _iter_calculation_traces(self, emitted: set[str]) -> Iterator[tuple[str, Trace]]:
        if not self._calculations:
            return
        registered = {c.calculation_id: c for c in self._calculations}
        for calc in self._calculations:
            inputs = []
            for n, (ref, amount) in enumerate(
                zip(calc.operand_evidence_ids, calc.operands, strict=True)
            ):
                leaves = resolve_leaves(registered, [ref])
                projection = calc.operator == "sum" and calc.scope != "consolidated"
                operation = "projection.v1" if projection else "identity.v1"
                identity = ref
                if ref not in registered:
                    if projection:
                        identity = (
                            operation + ":" + key(ref, amount, calc.unit, calc.period, calc.scope)
                        )
                    else:
                        identity = operation + ":" + key(ref, amount, calc.unit, calc.period)
                pt = v.ChartDataPointV3(
                    schema_version="3.0",
                    chart_point_id=f"input:{n}:{key(ref)}",
                    label="统计贡献值 " + ref if projection else ref,
                    unit=calc.unit,
                    period=calc.period,
                    value=amount,
                    evidence_ids=leaves if len(leaves) <= 128 else [leaves[0], leaves[-1]],
                    calculation_id=identity,
                    known_at=max(self._sources[e].known_at for e in leaves),
                )
                inputs.append(pt)
                if (
                    ref not in registered
                    and identity not in emitted
                    and identity not in self._traces
                ):
                    emitted.add(identity)
                    rule = f" {calc.scope}" if projection else ""
                    yield identity, Trace(f"{operation}{rule} {ref} → {amount}", [pt])
            if calc.calculation_id not in self._traces:
                emitted.add(calc.calculation_id)
                yield (
                    calc.calculation_id,
                    Trace(
                        f"{calc.operator}@3.0 {calc.scope} {calc.period}"
                        f" → {calc.result} {calc.unit}",
                        inputs,
                    ),
                )

    def _build_trace_pages(self, ref: str, trace: Trace) -> Iterator[tuple[str, f.AnalysisPageV3]]:
        inputs_all = trace.inputs
        overhead = len(trace.formula.encode())
        for pos in range(0, len(inputs_all), 256):
            inputs = inputs_all[pos : pos + 256]
            for pt in inputs:
                for eid in pt.evidence_ids:
                    if eid not in self._source_costs:
                        self._source_costs[eid] = (
                            len(self._sources[eid].model_dump_json().encode()) + 1
                        )
            series = [
                f.MetricSeriesV3(
                    schema_version="3.1",
                    panel_id="trace",
                    subject_ref=inputs[0].series or self._subject or "report",
                    metric_id="inputs",
                    label="计算输入",
                    unit="source",
                    window=f.WindowV3.SAMPLE,
                    plot="table",
                    role="value",
                    points=inputs,
                )
            ]
            for data, linked in batches(
                series,
                self._sources,
                [],
                overhead=overhead,
                source_costs=self._source_costs,
            ):
                available = bool(linked or any(not p.is_missing for s in data for p in s.points))
                reasons = [] if available else ["source_unavailable"]
                yield (
                    "",
                    page(
                        "trace",
                        self._as_of,
                        self._authenticity,
                        sid=self._sid,
                        version=self._version,
                        series=data,
                        sources=linked,
                        gaps=reasons,
                        status="unavailable"
                        if not available
                        else "partial"
                        if reasons
                        else "ready",
                        calculation_id=ref,
                        formula=trace.formula,
                    ),
                )

    def __iter__(self) -> Iterator[tuple[str, f.AnalysisPageV3]]:
        yield from self._pages
        emitted: set[str] = set()
        for ref, trace in self._iter_calculation_traces(emitted):
            yield from self._build_trace_pages(ref, trace)
        for ref, trace in self._traces.items():
            if ref not in emitted:
                yield from self._build_trace_pages(ref, trace)


def _source(item: v.EvidenceDrilldownV3) -> f.AnalysisSourceV3:
    if item.evidence_id.startswith("web:"):
        retrieved = datetime.fromisoformat(item.section_path[1])
        return f.AnalysisSourceV3(
            schema_version="3.1",
            evidence_id=item.evidence_id,
            source_id="governed-web",
            kind="governed_web",
            title=item.excerpt or "网页引用",
            locator=item.evidence_id,
            url=item.section_path[0],
            disclosed_at=None,
            retrieved_at=retrieved,
            known_at=retrieved,
        )
    market = item.document_key == "behavior-pressure"
    demo = (
        not market and not item.evidence_id.startswith("sec:") and not _material(item.document_key)
    )
    stamp = item.revision_chain[-1] if item.revision_chain else None
    return f.AnalysisSourceV3.model_validate(
        dict(
            schema_version="3.1",
            evidence_id=item.evidence_id,
            source_id="behavior-pressure"
            if market
            else "synthetic-disclosures"
            if demo
            else "user-material",
            kind="market_data" if market else "synthetic_demo" if demo else "user_material",
            title=item.document_key,
            locator=("/".join(item.section_path) or item.document_version)[:512],
            url=None,
            disclosed_at=stamp.disclosed_at if stamp else None,
            known_at=stamp.known_at if stamp else item.as_of,
            retrieved_at=stamp.known_at if stamp else item.as_of,
        )
    )


def _material(ref: str) -> bool:
    try:
        UUID(ref)
    except ValueError:
        return False
    return True


async def _lab(db: AsyncConnection, lease: Lease, traces: Traces) -> list[f.AnalysisPageV3]:
    data = await rows(
        db,
        """SELECT b.binding_id,b.mapping_json,m.parse_result_json,b.created_at
        FROM v3_finance_runs r JOIN v3_lab_bindings b ON b.owner_actor_id=r.owner_actor_id
        AND b.binding_id=r.lab_binding_id JOIN v3_user_materials m ON
        m.owner_actor_id=b.owner_actor_id
        AND m.material_id=b.material_id WHERE r.owner_actor_id=:o AND r.session_id=:s
        AND m.deleted_at IS NULL AND b.expires_at>now() AND m.expires_at>now() FOR SHARE""",
        o=lease.principal.actor_id,
        s=lease.session.session_id,
    )
    if not data:
        return []
    row = data[0]
    parsed = row["parse_result_json"]
    return finance_lab.analyze(
        v.UserMaterialV3.model_validate(parsed["material"]),
        parsed["text"],
        f.LabPreviewV3.model_validate(row["mapping_json"]),
        row["created_at"],
        row["binding_id"],
        traces,
        preview=False,
    )


async def prepare(
    db: AsyncConnection,
    lease: Lease,
    report: v.ReportVersionV3,
    evidence: list[v.EvidenceDrilldownV3],
) -> Pages:
    sid, at = report.session_id, report.as_of
    owner = lease.principal.actor_id
    subjects = [s.ref for s in report.subjects]
    traces: Traces = {}
    bound = {e.evidence_id: e for e in evidence}
    validate_bindings(report, bound.keys())
    sources = {ref: _source(item) for ref, item in bound.items()}
    subject = subjects[0] if subjects else ""
    lab = await _lab(db, lease, traces)
    template = next((p.market for p in lab if p.market and p.market.subject_ref == subject), None)
    candles = [
        b for p in lab if p.market and p.market.subject_ref == subject for b in p.market.bars
    ]
    eod_splits: tuple[SplitEvent, ...] = ()
    eod_reason = ""
    if not template:
        candles = await v3_eod.sealed(db, lease, at)
        eod_splits = tuple(getattr(candles, "splits", ()))
        eod_reason = str(getattr(candles, "gap_reason", ""))
        if candles:
            template = f.MarketSeriesV3(
                schema_version="3.1",
                source_id=eod.SOURCE_ID,
                subject_ref=subject,
                currency="USD",
                timezone="America/New_York",
                interval="day",
                adjustment="split",
                adjustment_version=eod.PARSER,
                bars=candles[:1],
            )
            await _bind_bars(db, lease, subject, candles, sources, eod.SOURCE_ID, eod.PARSER)
    # EOD locators are bound in bulk from the sealed bars, never as user files.
    market_refs = {bar.evidence_ids[0] for bar in candles}
    if any(ref.startswith("bar:") and ref not in market_refs for ref in bound):
        raise ApplicationError(ErrorCode.RIGHTS_BLOCKED, "Unsealed market evidence")
    facts = await sealed(db, owner, sid, at)
    for fact in facts:
        ref = fact.evidence_id
        sources[ref] = f.AnalysisSourceV3(
            schema_version="3.1",
            evidence_id=ref,
            source_id="sec-edgar",
            kind="official_filing",
            title=fact.title,
            locator=fact.locator,
            url=fact.url,
            disclosed_at=fact.disclosed_at,
            retrieved_at=fact.known_at,
            known_at=fact.known_at,
        )
        if ref not in bound:
            bound[ref] = v.EvidenceDrilldownV3(
                schema_version="3.0",
                evidence_id=ref,
                document_key=fact.document_key,
                document_version=str(fact.chunk_id),
                section_path=[fact.subject_ref, fact.metric_id, fact.locator],
                as_of=at,
                redacted=False,
                revision_chain=[
                    v.RevisionChainEntryV3(
                        schema_version="3.0",
                        revision_no=1,
                        disclosed_at=fact.disclosed_at or fact.known_at,
                        known_at=fact.known_at,
                        previous_value=None,
                        corrected_value=fact.value,
                        summary_of_change="修订申报" if fact.corrected else "原始申报",
                    )
                ],
            )
    pages: list[tuple[str, f.AnalysisPageV3]] = []
    filing_refs: dict[str, list[str]] = {}
    for fact in facts:
        if fact.url:
            filing_refs.setdefault(fact.url, []).append(fact.evidence_id)

    def add(
        view: str,
        window: str = "",
        *,
        series: list[f.MetricSeriesV3] | None = None,
        refs: list[str] | None = None,
        gaps: list[str] | None = None,
        **fields: Any,
    ) -> None:
        market = fields.get("market")
        overhead = len(market.model_dump_json().encode()) if market else 0
        overhead += sum(len(g.encode()) + 4 for g in gaps or []) + len(
            str(fields.get("formula", "")).encode()
        )
        urls: dict[str, None] = {}
        if market:
            # Keep every bar and event citation ahead of other cells in the same filings.
            refs = [eid for bar in market.bars for eid in bar.evidence_ids + bar.event_ids]
            urls = dict.fromkeys(sources[eid].url or "" for eid in refs)
        eod_page = market is not None and market.source_id == eod.SOURCE_ID
        packed = batches(
            series or [],
            sources,
            refs or [],
            overhead=overhead,
            optional_refs=()
            if eod_page
            else (ref for url in urls for ref in filing_refs.get(url, ())),
            source_limit=511 if eod_page else 512,
            point_limit=1023 if eod_page else 1024,
        )
        if market:
            # Bars and their indicators must stay together, including all event references.
            parts = list(packed)
            if len(parts) > 1:
                middle = len(market.bars) // 2
                if not middle:
                    raise ApplicationError(ErrorCode.PAYLOAD_TOO_LARGE, "Market bar exceeds limit")
                for bars in (market.bars[:middle], market.bars[middle:]):
                    days = {str(b.day) for b in bars}
                    aligned = [
                        s.model_copy(update={"points": points})
                        for s in series or []
                        if (points := [p for p in s.points if p.period in days])
                    ]
                    add(
                        view,
                        window,
                        market=market.model_copy(update={"bars": bars}),
                        series=aligned,
                        gaps=gaps,
                    )
                return
            packed = iter(parts)
        for data, linked in packed:
            available = bool(
                linked or market or any(not p.is_missing for s in data for p in s.points)
            )
            reasons = gaps or ([] if available else ["source_unavailable"])
            result = page(
                view,
                at,
                report.data_authenticity,
                sid=sid,
                version=report.version,
                series=data,
                sources=linked,
                gaps=reasons,
                status="unavailable" if not available else "partial" if reasons else "ready",
                **fields,
            )
            pages.append((window, result))

    memo = list(
        dict.fromkeys(
            [*evidence_appendix(report), *(ref for ref in bound if ref.startswith("web:"))]
        )
    )
    for start in range(0, max(1, len(memo)), 256):
        add("memo", refs=memo[start : start + 256])
    for view in ("fundamentals", "peers"):
        for window in (f.WindowV3.FY, f.WindowV3.QUARTER, f.WindowV3.YTD, f.WindowV3.TTM):
            metrics, gaps = (
                finance_metrics.fundamentals(facts, subjects, window, traces, peers=view == "peers")
                if subjects and facts
                else ([], ["source_unavailable"])
            )
            if view == "fundamentals" and window == f.WindowV3.FY:
                add("overview", series=overview(metrics), refs=memo[:128])
            add(view, window, series=metrics, gaps=gaps)
            del metrics
    if not lab:
        add("lab", gaps=["not_applicable"])
    for result in lab:
        for src in result.sources:
            sources[src.evidence_id] = src
            bound[src.evidence_id] = v.EvidenceDrilldownV3(
                schema_version="3.0",
                evidence_id=src.evidence_id,
                document_key=str(result.material_id),
                document_version=str(result.lab_binding_id),
                section_path=[src.locator],
                as_of=at,
                redacted=False,
                revision_chain=[],
            )
        pages.append(
            (
                "",
                result.model_copy(
                    update={"session_id": sid, "version": report.version, "as_of": at}
                ),
            )
        )
    calendar = None
    reason = eod_reason or "market_display_not_granted"
    if not template and subject == "XSHG:603986":
        template, calendar, reason = await v3_market_bars.daily(db, lease, at)
        if template:
            candles = template.bars
            await _bind_bars(
                db,
                lease,
                subject,
                candles,
                sources,
                template.source_id,
                template.adjustment_version,
            )
    elif not template and (
        subject.startswith("demo-")
        and report.data_authenticity == "synthetic_demo"
        and "financials-market" in lease.principal.permissions.enabled_plugin_ids
    ):
        candles = finance_market.synthetic_bars(subject, at)
        await _bind_bars(db, lease, subject, candles, sources)
        template = f.MarketSeriesV3(
            schema_version="3.1",
            source_id="synthetic-market",
            subject_ref=subject,
            currency="CNY",
            timezone="Asia/Shanghai",
            interval="day",
            adjustment="raw",
            adjustment_version="synthetic-market.v1",
            bars=candles[:1],
        )
    events: dict[str, datetime] = {}
    seen_docs = set()
    for fact in sorted(facts, key=lambda x: (x.known_at, x.evidence_id)):
        if fact.subject_ref == subject and fact.document_key not in seen_docs:
            events[fact.evidence_id] = max(fact.disclosed_at or fact.known_at, fact.known_at)
            seen_docs.add(fact.document_key)
    request = lease.session.request
    grants = lease.principal.permissions
    directive = resolve_directive(
        request.question, supplement=lease.checkpoint.get("instruction") == request.question
    )
    for doc in visible_disclosures(at):
        if (
            not template
            or subject not in {doc.company_id, doc.ticker}
            or "filings-disclosures" not in grants.enabled_plugin_ids
            or request.source_policy == "attachments_only"
            or (
                request.source_policy == "custom"
                and not {doc.source_id, doc.document_id}.intersection(request.allowed_sources)
            )
        ):
            continue
        event_ref = next(
            (k for k, item in bound.items() if item.document_version == doc.document_id), None
        )
        if not event_ref and not directive.restricted:
            event_ref = next((cell.evidence_id for part in doc.pages for cell in part.cells), None)
            if event_ref:
                bound[event_ref] = drilldown(
                    event_ref, at, allow_raw=grants.allow_raw_disclosure_text
                )
                sources[event_ref] = _source(bound[event_ref])
        if event_ref:
            events[event_ref] = max(doc.disclosed_at, doc.known_at)
    evidence[:] = [item for ref, item in bound.items() if not ref.startswith("bar:")]
    for interval in (f.WindowV3.DAY, f.WindowV3.WEEK):
        if not template:
            add("market", interval, gaps=[reason])
            continue
        bars, indicators, gaps = finance_market.market(
            subject,
            candles,
            interval,
            traces,
            as_of=at,
            currency=template.currency,
            timezone=template.timezone,
            events=events,
            calendar=calendar,
            facts=[fact for fact in facts if fact.subject_ref == subject],
            splits=eod_splits,
        )
        if not bars:
            add("market", interval, gaps=gaps)
        for pos in range(0, len(bars), 96):
            block = bars[pos : pos + 96]
            days = {str(b.day) for b in block}
            aligned: dict[str, f.MetricSeriesV3] = {}
            for series in indicators:
                pts = [p for p in series.points if p.period in days]
                if pts:
                    if series.metric_id not in aligned:
                        aligned[series.metric_id] = series.model_copy(update={"points": []})
                    aligned[series.metric_id].points.extend(pts)
            add(
                "market",
                interval,
                market=template.model_copy(update={"bars": block, "interval": interval}),
                series=list(aligned.values()),
                gaps=gaps,
            )
            del aligned
        del bars, indicators
    candles = []
    facts = []
    bound.clear()
    filing_refs.clear()
    events.clear()
    return SnapshotPages(
        pages,
        traces,
        sources,
        calculations=report.calculations,
        subject=subject,
        as_of=at,
        authenticity=report.data_authenticity,
        sid=sid,
        version=report.version,
    )


async def _bind_bars(
    db: AsyncConnection,
    lease: Lease,
    subject: str,
    bars: list[f.PriceBarV3],
    sources: dict[str, f.AnalysisSourceV3],
    source_id: str = "synthetic-market",
    version: str = "synthetic-market.v1",
) -> None:
    synthetic = source_id == "synthetic-market"
    sealed_market = source_id == eod.SOURCE_ID
    rights = eod.rights_ref() if sealed_market else ""
    did = UUID(
        key(version, subject)
        if synthetic
        else key(source_id, subject, version, *[b.calculation_id for b in bars])
    )
    if not sealed_market:
        await write(
            db,
            """INSERT INTO v3_canonical_disclosures
        (disclosure_id,source_id,document_key,revision_no,parser_version,disclosed_at,known_at,
        period_start,period_end,object_ref,rights_ref,logical_bytes)
VALUES(:id,:source,:doc,1,:version,:at,:at,:first,:last,:subject,:rights,0)
        ON CONFLICT DO NOTHING""",
            id=did,
            subject=subject,
            source=source_id,
            doc=subject if synthetic else str(did),
            version="v1" if synthetic else version,
            rights="synthetic_demo" if synthetic else "dev_only_unverified",
            at=bars[0].known_at,
            first=bars[0].day,
            last=bars[-1].day,
        )
    items = []
    for bar in bars:
        ref = bar.evidence_ids[0]
        sources[ref] = f.AnalysisSourceV3(
            schema_version="3.1",
            source_id=source_id,
            kind="synthetic_demo" if synthetic else "market_data",
            evidence_id=ref,
            title=subject,
            locator=str(bar.day),
            url=None,
            disclosed_at=bar.known_at,
            retrieved_at=bar.known_at,
            known_at=bar.known_at,
        )
        item = v.EvidenceDrilldownV3(
            schema_version="3.0",
            evidence_id=ref,
            document_key=subject,
            document_version=version,
            section_path=[subject, str(bar.day)],
            as_of=lease.session.as_of,
            redacted=False,
            revision_chain=[],
            excerpt=("合成 " if synthetic else "")
            + f"OHLCV {bar.open} {bar.high} {bar.low} {bar.close} {bar.volume}",
        )
        items.append(
            dict(
                cid=str(v3_eod.chunk_id(ref, rights)) if sealed_market else key(ref),
                day=bar.day.toordinal(),
                eid=ref,
                loc=item.model_dump(mode="json"),
            )
        )
    data = json.dumps(items)
    if not sealed_market:
        await write(
            db,
            """INSERT INTO v3_canonical_disclosure_chunks
        (chunk_id,disclosure_id,chunk_no,location_json,text_content)
        SELECT cid,:did,day,jsonb_build_object('evidence_id',eid),''
        FROM jsonb_to_recordset(CAST(:j AS jsonb)) x(cid uuid,day integer,eid text)
        ON CONFLICT DO NOTHING""",
            j=data,
            did=did,
        )
    await write(
        db,
        """INSERT INTO v3_session_evidence_bindings
        (owner_actor_id,session_id,evidence_id,chunk_id,locator_json,permissions_json)
        SELECT :o,:s,eid,cid,loc,CAST(:p AS jsonb)
        FROM jsonb_to_recordset(CAST(:j AS jsonb)) x(cid uuid,eid text,loc jsonb)
        ON CONFLICT DO NOTHING""",
        o=lease.principal.actor_id,
        s=lease.session.session_id,
        p=lease.principal.permissions.model_dump_json(),
        j=data,
    )


async def save(db: AsyncConnection, lease: Lease, report: v.ReportVersionV3, pages: Pages) -> None:
    args = dict(o=lease.principal.actor_id, s=report.session_id, v=report.version)
    has_traces = False
    cat_sources: list[dict[str, Any]] = []
    cat_meta: dict[str, Any] = {}
    if isinstance(pages, SnapshotPages):
        refs = pages.evidence_refs
        has_traces = pages.has_traces
        if has_traces:
            cat_sources = pages.catalog_sources(refs)
            cat_meta = pages.catalog_meta()
        stream: Iterator[tuple[str, f.AnalysisPageV3]] = iter(pages)
    else:
        materialized = list(pages)
        refs = {src.evidence_id for _, p in materialized for src in p.sources}
        has_traces = any(p.view == "trace" for _, p in materialized)
        if has_traces:
            seen_sources: dict[str, dict[str, Any]] = {}
            for _, p in materialized:
                for src in p.sources:
                    if src.evidence_id not in seen_sources:
                        seen_sources[src.evidence_id] = json.loads(src.model_dump_json())
            cat_sources = list(seen_sources.values())
            if materialized:
                cat_meta = dict(
                    json.loads(
                        materialized[0][1].model_dump_json(
                            include={"session_id", "version", "as_of", "data_authenticity"}
                        )
                    )
                )
        stream = iter(materialized)
    await write(
        db,
        """INSERT INTO v3_report_evidence(owner_actor_id,session_id,version,evidence_id)
        SELECT :o,:s,:v,unnest(CAST(:refs AS text[]))""",
        **args,
        refs=sorted(refs),
    )
    counters: dict[tuple[str, str, str], int] = defaultdict(int)
    batch: list[dict[str, Any]] = []
    batch_bytes = 0
    secret = secrets.token_hex(32)
    sec_digest = SecPolicy().digest
    catalog = v3_eod.build_trace_catalog(cat_sources, meta=cat_meta) if has_traces else None
    cat_sources.clear()

    async def flush() -> None:
        nonlocal batch_bytes
        await write(
            db,
            """INSERT INTO v3_analysis_snapshots
            (owner_actor_id,session_id,version,view,window_key,ref_key,page_no,
            payload_json,formula_version,rights_json,logical_bytes)
            SELECT :o,:s,:v,view,w,r,n,CAST(payload AS jsonb),'3.1',rights,size
            FROM jsonb_to_recordset(CAST(:j AS jsonb))
            AS x(view text,w text,r text,n integer,payload text,size bigint,rights jsonb)""",
            **args,
            j=json.dumps(batch, ensure_ascii=False),
        )
        batch.clear()
        batch_bytes = 0

    if catalog is not None:
        cat_payload = v3_eod.pack_catalog(catalog)
        cat_size = len(cat_payload.encode())
        batch.append(
            dict(
                view="trace",
                w="__catalog__",
                r=catalog.catalog_id,
                n=0,
                payload=cat_payload,
                size=cat_size,
                rights=dict(cursor_key=secret, plugins=[]),
            )
        )
        batch_bytes += cat_size

    for window, p in stream:
        ref = p.calculation_id or ""
        coord = p.view, window, ref
        raw_payload = p.model_dump_json(exclude={"has_more", "next_cursor"})
        raw_size = len(raw_payload.encode())
        if raw_size >= 1_000_000:
            raise ApplicationError(ErrorCode.PAYLOAD_TOO_LARGE, "Analysis page exceeds limit")
        payload = (
            v3_eod.pack_trace(raw_payload, catalog=catalog if p.view == "trace" else None)
            if raw_size >= 512
            else raw_payload
        )
        size = len(payload.encode())
        plugins = []
        if p.series or p.market:
            plugins.append("calc-visualization")
        if any(src.kind == "governed_web" for src in p.sources):
            plugins.append("governed-web")
        if any(
            src.source_id == "synthetic-market" or src.kind == "market_data" for src in p.sources
        ):
            plugins.append("financials-market")
        rights = dict(cursor_key=secret, plugins=plugins)
        if any(src.kind == "official_filing" for src in p.sources):
            rights["sec_rights"] = sec_digest
        batch.append(
            dict(
                view=p.view,
                w=window,
                r=ref,
                n=counters[coord],
                payload=payload,
                size=size,
                rights=rights,
            )
        )
        batch_bytes += size
        counters[coord] += 1
        if len(batch) >= 100 or batch_bytes >= 350_000:
            await flush()
    if batch:
        await flush()
