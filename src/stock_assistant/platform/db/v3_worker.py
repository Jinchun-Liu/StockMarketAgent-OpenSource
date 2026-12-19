"""Celery boundary for the v3 research runtime. One DB engine per worker event loop."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from decimal import Decimal
from time import monotonic
from typing import Any
from uuid import uuid4

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from stock_assistant.config import database_url_from_environment, get_settings
from stock_assistant.contracts import research_v3 as v
from stock_assistant.modules.research.v3_harness import (
    HarnessResult,
    OfflineDeterministicResponsesAdapter,
    Planner,
    run_research,
)
from stock_assistant.modules.research.v3_lessons import LessonAvailability, eligible
from stock_assistant.modules.research.v3_review import review_source
from stock_assistant.platform.db.research_v3 import (
    Lease,
    PostgresResearchV3,
    StaleLease,
    allows_live_planning,
)
from stock_assistant.platform.db.v3_access import current, require, session_access
from stock_assistant.platform.db.v3_assets import reconcile_tombstones
from stock_assistant.platform.db.v3_history import verify_due
from stock_assistant.platform.db.v3_transactions import VISIBLE_HYPOTHESIS, rows
from stock_assistant.platform.llm.openai_responses import OpenAIResponsesAdapter, PriceTable
from stock_assistant.platform.v3_market import read_post_close


class ResponsesSettings(BaseSettings):
    """Versioned workbench budget units, independent of provider invoices."""

    model_config = SettingsConfigDict(env_prefix="V3_OPENAI_", allow_inf_nan=False)
    model: str = Field(default="gpt-6.3-astra", min_length=1, max_length=256)
    effort: str = Field(default="high", min_length=1, max_length=32)
    timeout: float = Field(default=220.0, gt=0, le=300)
    price_table_version: str = Field(default="astra-6.3-units-v1", min_length=1, max_length=128)
    input_per_million: Decimal = Field(default=Decimal("2.50"), gt=0)
    output_per_million: Decimal = Field(default=Decimal("10.00"), gt=0)
    cached_per_million: Decimal = Field(default=Decimal("0.50"), ge=0)
    api_key: SecretStr | None = Field(default=None, validation_alias="OPENAI_API_KEY")

    def prices(self) -> PriceTable | None:
        if not self.api_key or not self.api_key.get_secret_value().strip():
            return None
        return PriceTable(
            self.price_table_version,
            self.input_per_million,
            self.output_per_million,
            self.cached_per_million,
        )


def configured_repository(engine: AsyncEngine) -> PostgresResearchV3:
    settings = ResponsesSettings()
    rates = settings.prices()
    return PostgresResearchV3(
        engine,
        model_id=settings.model,
        effort=settings.effort,
        price_table_version=rates.version if rates else "offline-v1",
        live=bool(rates),
    )


async def _unreconciled(repo: PostgresResearchV3, lease: Lease) -> bool:
    """A crashed process may have sent a paid request before persisting its response."""
    async with repo.engine.connect() as db:
        outstanding = await rows(
            db,
            """SELECT call_id,bool_or(entry_kind='AMBIGUOUS_HOLD') AS held
          FROM v3_budget_ledger_entries WHERE owner_actor_id=:owner AND session_id=:sid
          GROUP BY call_id HAVING bool_or(entry_kind='RESERVE')
            AND NOT bool_or(entry_kind IN ('SETTLE','RELEASE'))""",
            owner=lease.principal.actor_id,
            sid=lease.session.session_id,
        )
    for row in outstanding:
        if not row["held"]:
            await repo.hold_ambiguous_budget(lease, row["call_id"])
    return bool(outstanding)


async def _planner(
    repo: PostgresResearchV3, lease: Lease, permissions: v.V3PermissionSet
) -> Planner:
    session = lease.session
    if session.model_mode != "live_astra" or not allows_live_planning(session.request, permissions):
        return OfflineDeterministicResponsesAdapter()
    settings = ResponsesSettings()
    rates = settings.prices()
    if not settings.api_key or not rates:
        return OfflineDeterministicResponsesAdapter()
    if lease.checkpoint.get("price_table_version") != rates.version:
        raise ValueError("run price table unavailable")
    warned = False
    active: set[str] = set()
    progress = asyncio.Lock()

    async def reserve(amount: Decimal) -> str:
        nonlocal warned
        key = f"{session.run_id}:{uuid4()}"
        if not await repo.reserve_budget(lease, key, amount):
            await repo.checkpoint(lease, {}, "budget_warning", "预算不足。停止新增付费调用。")
            return ""
        try:
            usage = await repo.budget(lease.principal.actor_id, session.session_id)
            async with progress:
                if usage.warning_80pct and not warned:
                    await repo.checkpoint(
                        lease, {}, "budget_warning", "预算使用已达八成。包含在途额度。"
                    )
                    warned = True
                active.add(key)
                await repo.checkpoint(
                    lease, {"in_flight_count": len(active)}, "tool_started", "正在请求模型。"
                )
        except BaseException:
            active.discard(key)
            await asyncio.shield(repo.settle_budget(lease, key, Decimal(0)))
            raise
        return key

    async def settle(key: str, amount: Decimal) -> None:
        await asyncio.shield(repo.settle_budget(lease, key, amount))
        try:
            async with progress:
                active.discard(key)
                await repo.checkpoint(
                    lease, {"in_flight_count": len(active)}, "status_changed", "模型调用已结算。"
                )
        except StaleLease:
            active.discard(key)

    async def hold(key: str) -> None:
        await asyncio.shield(repo.hold_ambiguous_budget(lease, key))
        try:
            async with progress:
                active.discard(key)
                await repo.checkpoint(
                    lease,
                    {"in_flight_count": len(active)},
                    "budget_warning",
                    "计费状态待核对。已保留额度并停止自动重试。",
                )
        except StaleLease:
            active.discard(key)

    return OpenAIResponsesAdapter(
        api_key=SecretStr(settings.api_key.get_secret_value().strip()),
        reserve=reserve,
        settle=settle,
        hold=hold,
        model_id=lease.checkpoint["model_id"],
        effort=lease.checkpoint["effort"],
        prices=rates,
        timeout=settings.timeout,
    )


async def _renew_lease(repo: PostgresResearchV3, lease: Lease) -> None:
    while True:
        await asyncio.sleep(30)
        await repo.renew(lease)


async def _investigate(repo: PostgresResearchV3, lease: Lease) -> None:
    work = asyncio.create_task(_research(repo, lease))
    heartbeat = asyncio.create_task(_renew_lease(repo, lease))
    try:
        done, _ = await asyncio.wait((work, heartbeat), return_when=asyncio.FIRST_COMPLETED)
        # Publication closes the lease, so a simultaneous successful finish wins.
        await (work if work in done else heartbeat)
    finally:
        for task in (work, heartbeat):
            task.cancel()
        await asyncio.gather(work, heartbeat, return_exceptions=True)


async def _research(repo: PostgresResearchV3, lease: Lease) -> None:
    from stock_assistant.modules.research.finance_math import Fact
    from stock_assistant.modules.research.v3_harness_finance import attach_finance, finance_evidence
    from stock_assistant.modules.research.v3_harness_runtime import Runtime
    from stock_assistant.platform.db import v3_eod
    from stock_assistant.platform.db.v3_acquisition import SearchResult, freeze
    from stock_assistant.platform.llm.openai_responses import ProviderFailure

    session = lease.session
    owner = lease.principal.actor_id
    request = session.request.model_copy(update={"as_of": session.as_of})

    started = monotonic()
    consumed = float(lease.checkpoint.get("active_seconds", 0))
    limit = {"quick": 90, "standard": 300, "deep": 480}[request.depth]
    snapshot = dict(lease.checkpoint)

    def elapsed() -> float:
        return consumed + monotonic() - started

    async def before() -> v.V3PermissionSet:
        await repo.validate(lease)
        if request.material_refs:
            # Recheck the private material tombstone even after extraction was cached.
            permissions = await session_access(repo.engine, lease.principal, session.session_id)
        else:
            permissions = (await current(repo.engine, lease.principal)).permissions
        require(permissions, "report-delivery")
        return permissions

    async def after(tool: str, state: dict[str, Any]) -> None:
        refs = state.get("evidence_ids", [])
        if refs:
            finding = v.PartialFindingPreviewV3(
                schema_version="3.0",
                summary=f"已定位 {len(refs)} 条可核对证据。",
                evidence_ids=refs,
                open_questions=state.get("gaps", []),
            )
            state["partial_findings"] = [finding.model_dump(mode="json")]
        state["active_seconds"] = elapsed()
        await repo.checkpoint(lease, state, "tool_completed", f"已完成 {tool}", refs)
        snapshot.update(state)

    initial = await before()
    outstanding = await _unreconciled(repo, lease)
    finish = lease.finish or outstanding or elapsed() >= limit
    planner: Planner = (
        OfflineDeterministicResponsesAdapter() if finish else await _planner(repo, lease, initial)
    )

    collection_seconds = min(95, max(0, limit - elapsed()))
    search_deadline = monotonic() + collection_seconds - 2

    async def search(acquired: list[Fact]) -> SearchResult:
        if not isinstance(planner, OpenAIResponsesAdapter) or elapsed() >= limit:
            return SearchResult([], 0, [])

        async def refresh() -> v.V3PermissionSet:
            await repo.validate(lease)
            return await session_access(repo.engine, lease.principal, session.session_id)

        runtime = Runtime(session.request, initial, [], refresh, None, None, ())
        attach_finance(runtime, finance_evidence(acquired, runtime.now))
        try:
            citations = await planner.collect_web(
                runtime, min(search_deadline, monotonic() + planner.timeout)
            )
        except (ProviderFailure, PermissionError, TimeoutError):
            citations = []
        return SearchResult(citations, planner.web_search_calls, planner.web_gaps)

    lease, facts, finance_gaps, web = await freeze(
        repo.engine,
        lease,
        search if isinstance(planner, OpenAIResponsesAdapter) else None,
        0 if finish else collection_seconds,
    )
    session = lease.session
    request = session.request.model_copy(update={"as_of": session.as_of})
    subject = v3_eod.subject_for(request, initial)
    if subject:
        async with repo.engine.connect() as db:
            bars = await v3_eod.sealed(db, lease, session.as_of)
    else:
        bars = []
    financial_rows = finance_evidence(facts, session.as_of)
    materials = []
    if request.material_refs and "material-reader" in initial.enabled_plugin_ids:
        from stock_assistant.platform.db.v3_inputs import load_materials

        materials = await load_materials(repo.engine, owner, request.material_refs)
    lessons: tuple[str, ...] = ()
    if "history-hypotheses" in initial.enabled_plugin_ids:
        async with repo.engine.connect() as db:
            enabled = await rows(
                db,
                f"""SELECT l.lesson_json - 'origin' AS lesson_json,l.updated_at AS enabled_at,
                r.reviewed_at,r.source_revision_hash FROM v3_lesson_candidates l
                JOIN v3_hypotheses h USING(owner_actor_id,hypothesis_id)
                JOIN v3_hypothesis_reviews r USING(owner_actor_id,hypothesis_id)
                WHERE l.owner_actor_id=:owner AND l.status='enabled' AND {VISIBLE_HYPOTHESIS}
                AND r.review_id::text=l.lesson_json->'origin'->>'review_id'
                AND r.source_revision_hash=l.lesson_json->'origin'->>'source_revision_hash'
                AND r.rule_version=h.rule_version AND r.reviewed_at<=:cutoff
                AND l.updated_at<=:cutoff ORDER BY l.lesson_id""",  # noqa: S608 - fixed predicate
                owner=owner,
                cutoff=session.as_of,
            )
        versions: dict[str, None] = {}
        for row in enabled:
            source = review_source(row["source_revision_hash"])
            if source is None:
                continue
            availability = LessonAvailability(
                disclosed_at=source.disclosed_at,
                known_at=source.known_at,
                reviewed_at=row["reviewed_at"],
                enabled_at=row["enabled_at"],
            )
            item = v.LessonCandidateV3.model_validate(row["lesson_json"])
            if eligible(item, session.as_of, availability):
                versions[item.version] = None
        lessons = tuple(versions)
    if isinstance(planner, OpenAIResponsesAdapter) and planner.search_started:
        outstanding = await _unreconciled(repo, lease)
    expired = elapsed() >= limit
    finish = lease.finish or outstanding or expired
    await repo.checkpoint(
        lease,
        {
            "model_id": planner.model_id,
            "in_flight_count": 0,
            "lesson_versions": lessons,
            "active_seconds": elapsed(),
        },
        "status_changed",
        "按已核验资料交付。" if finish else "开始核对资料。",
    )

    async def investigate(local_only: bool) -> HarnessResult:
        return await run_research(
            request,
            initial,
            session_id=session.session_id,
            version=(session.latest_report_version or 0) + 1,
            materials=materials,
            finance_evidence=financial_rows + web,
            finance_bars=bars,
            finance_facts=facts,
            finance_gaps=finance_gaps,
            checkpoint=snapshot,
            market_reader=lambda subject, at: read_post_close(repo.engine, owner, subject, at),
            before=before,
            after=after,
            adapter=planner,
            finish=local_only,
            lessons=lessons,
        )

    if finish:
        result = await investigate(True)
    else:
        deadline = asyncio.timeout(max(0, limit - elapsed()))
        try:
            async with deadline:
                result = await investigate(False)
        except TimeoutError:
            if not deadline.expired():
                raise
            expired = True
            await repo.checkpoint(
                lease,
                {"active_seconds": elapsed()},
                "budget_warning",
                "调查时间已用完。仅交付已核对的证据。",
            )
            result = await investigate(True)
    if expired or outstanding:
        result.report.gaps.append(
            "已有未核对计费记录。未自动再次发起付费请求。"
            if outstanding
            else "调查时间已用完。未继续调用工具。"
        )
        if result.report.completeness_status == "full":
            result.report.completeness_status = "partial"
    if isinstance(planner, OpenAIResponsesAdapter):
        await repo.checkpoint(
            lease,
            {"retries": planner.retries, "rounds": planner.rounds},
            "status_changed",
            "正在核验报告引用。",
        )
    final = await before()
    if (
        any(plugin not in final.enabled_plugin_ids for plugin in initial.enabled_plugin_ids)
        or (initial.allow_raw_disclosure_text and not final.allow_raw_disclosure_text)
        or (initial.allow_governed_web and not final.allow_governed_web)
        or (initial.allow_external_model_export and not final.allow_external_model_export)
    ):
        # Permissions can shrink while the final model response or checkpoint is in flight.
        # Rehydrate only permitted evidence and never repeat the paid turn.
        result = await investigate(True)
    await repo.publish(lease, result.report, list(result.evidence.values()))


async def execute_run(engine: AsyncEngine, job: v.ResearchJobV3) -> int:
    await reconcile_tombstones(engine)
    repo = PostgresResearchV3(engine)
    lease = await repo.claim(job)
    if lease is None:
        return 0
    try:
        try:
            await _investigate(repo, lease)
        except StaleLease:
            raise
        except Exception:
            await repo.fail(lease, "执行未完成。可从最近检查点重试。")
            raise
    except StaleLease:
        # A new worker or user operation has already taken ownership.
        return 0
    return 1


async def _verify(engine: AsyncEngine, job: v.ResearchJobV3) -> int:
    await reconcile_tombstones(engine)
    return await verify_due(engine, min(job.as_of, datetime.now(UTC)))


async def _purge(engine: AsyncEngine, job: v.ResearchJobV3) -> int:
    return await PostgresResearchV3(engine).purge_expired_assets()


async def _dispatch(
    job: v.ResearchJobV3, operation: Callable[[AsyncEngine, v.ResearchJobV3], Awaitable[int]]
) -> v.ResearchJobResultV3:
    engine = create_async_engine(
        database_url_from_environment(get_settings().database_url.get_secret_value())
    )
    try:
        count = await operation(engine, job)
        return v.ResearchJobResultV3(
            schema_version="3.0",
            job_id=job.job_id,
            processed_count=count,
            completed_at=datetime.now(UTC),
        )
    finally:
        await engine.dispose()


class ResearchWorker:
    def execute_run(self, request: v.ResearchJobV3) -> v.ResearchJobResultV3:
        return asyncio.run(_dispatch(request, execute_run))

    def verify_due_hypotheses(self, request: v.ResearchJobV3) -> v.ResearchJobResultV3:
        return asyncio.run(_dispatch(request, _verify))

    def purge_expired_assets(self, request: v.ResearchJobV3) -> v.ResearchJobResultV3:
        return asyncio.run(_dispatch(request, _purge))
