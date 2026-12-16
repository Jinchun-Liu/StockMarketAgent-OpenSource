"""Run real planning through the worker seam and inject failures at its DB boundary."""

from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from apps.scheduler import main as scheduler

from stock_assistant.contracts import research_v3 as v
from stock_assistant.platform.db import v3_worker as worker
from stock_assistant.platform.llm.openai_responses import OpenAIResponsesAdapter

CUTOFF = datetime(2026, 10, 29, 7, tzinfo=UTC)


@pytest.fixture(autouse=True)
def sealed_worker_inputs(monkeypatch: pytest.MonkeyPatch) -> None:
    async def frozen(engine, lease, *args):
        return lease, [], [], []

    monkeypatch.setattr("stock_assistant.platform.db.v3_acquisition.freeze", frozen)


def _lease(live: bool = False) -> worker.Lease:
    permissions = v.V3PermissionSet(
        schema_version="3.0",
        allow_external_model_export=True,
        allow_governed_web=False,
        allow_raw_disclosure_text=True,
        enabled_plugin_ids=["filings-disclosures", "report-delivery", "calc-visualization"],
    )
    principal = v.V3PersonaSummary(
        schema_version="3.0", actor_id="alpha", display_name="A", permissions=permissions
    )
    request = v.ResearchRequestCreateV3(
        schema_version="3.0",
        question="这份表的经营现金流是多少",
        subjects=[
            v.ResearchSubjectRefV3(
                schema_version="3.0",
                kind="instrument",
                ref="demo-yuanchuan",
                display_name="远川制造",
            )
        ],
    )
    session = MagicMock(
        spec=v.ResearchSessionViewV3,
        request=request,
        session_id=uuid4(),
        run_id=uuid4(),
        as_of=CUTOFF,
        latest_report_version=None,
        model_mode="live_astra" if live else "offline_deterministic",
    )
    return worker.Lease(
        session,
        principal,
        {"model_id": "gpt-6.3-astra", "effort": "high", "price_table_version": "test-v1"},
        False,
    )


def _job() -> v.ResearchJobV3:
    return v.ResearchJobV3(
        schema_version="3.0",
        job_id=uuid4(),
        run_id=uuid4(),
        correlation_id=uuid4(),
        lease_epoch=0,
        enqueued_at=CUTOFF,
        as_of=CUTOFF,
        idempotency_key="job",
    )


async def test_at07_worker_pins_as_of_and_fences_before_publication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lease = _lease()
    lease.checkpoint["active_seconds"] = 240
    repo = MagicMock(spec=worker.PostgresResearchV3)
    cleanup = AsyncMock()
    monkeypatch.setattr(worker, "reconcile_tombstones", cleanup)
    repo.engine = MagicMock()
    repo.claim.return_value = lease
    monkeypatch.setattr(worker, "PostgresResearchV3", lambda engine: repo)
    monkeypatch.setattr(worker, "current", AsyncMock(return_value=lease.principal))
    monkeypatch.setattr(worker, "_unreconciled", AsyncMock(return_value=False))
    assert await worker.execute_run(repo.engine, _job()) == 1
    cleanup.assert_awaited_once_with(repo.engine)
    _, report, evidence = repo.publish.await_args.args
    assert report.as_of == CUTOFF and report.version == 1
    assert "yc26r1:cash" in {e.evidence_id for e in evidence}
    assert repo.validate.await_count >= 2
    repo.publish.reset_mock()
    repo.validate.side_effect = worker.StaleLease
    assert await worker.execute_run(repo.engine, _job()) == 0
    repo.publish.assert_not_awaited()
    repo.fail.assert_not_awaited()


async def test_at08_checkpoint_failure_does_not_publish(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker, "reconcile_tombstones", AsyncMock())
    repo = MagicMock(spec=worker.PostgresResearchV3)
    lease = _lease()
    repo.claim.return_value = lease
    repo.engine = MagicMock()
    repo.checkpoint.side_effect = RuntimeError("interrupted")
    monkeypatch.setattr(worker, "PostgresResearchV3", lambda engine: repo)
    monkeypatch.setattr(worker, "current", AsyncMock(return_value=lease.principal))
    monkeypatch.setattr(worker, "_unreconciled", AsyncMock(return_value=False))
    with pytest.raises(RuntimeError, match="interrupted"):
        await worker.execute_run(repo.engine, _job())
    repo.publish.assert_not_awaited()
    repo.fail.assert_awaited_once()


@pytest.mark.parametrize("key", [None, "", "   ", "fixture-only"])
async def test_openai_key_alone_selects_live_or_offline(monkeypatch, key):
    for name in (
        "MODEL",
        "EFFORT",
        "PRICE_TABLE_VERSION",
        "INPUT_PER_MILLION",
        "OUTPUT_PER_MILLION",
        "CACHED_PER_MILLION",
    ):
        monkeypatch.delenv("V3_OPENAI_" + name, raising=False)
    if key is None:
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    else:
        monkeypatch.setenv("OPENAI_API_KEY", key)
    repo = worker.configured_repository(MagicMock())
    enabled = bool(key and key.strip())
    assert repo.live is enabled
    version = "astra-6.3-units-v1" if enabled else "offline-v1"
    assert repo.metadata["price_table_version"] == version
    lease = _lease(live=True)
    lease.checkpoint.update(repo.metadata)
    planner = await worker._planner(repo, lease, lease.principal.permissions)
    if enabled:
        assert isinstance(planner, OpenAIResponsesAdapter)
        assert planner.model_id == "gpt-6.3-astra" and planner.effort == "high"
        assert planner.prices == worker.PriceTable(
            version, Decimal("2.50"), Decimal("10.00"), Decimal("0.50")
        )
    else:
        assert planner.model_mode == "offline_deterministic"


@pytest.mark.parametrize("source_policy", ["authorized_all", "attachments_only"])
async def test_planner_keeps_permitted_materials_live(monkeypatch, source_policy):
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-only")
    repo = worker.configured_repository(MagicMock())
    lease = _lease(live=True)
    lease.checkpoint.update(repo.metadata)
    lease.principal.permissions.enabled_plugin_ids.append("material-reader")
    request = lease.session.request
    request.material_refs = [uuid4()]
    request.source_policy = source_policy
    assert isinstance(
        await worker._planner(repo, lease, lease.principal.permissions), OpenAIResponsesAdapter
    )


@pytest.mark.parametrize(
    "sources", [["behavior-pressure"], ["synthetic-disclosures", "behavior-pressure"]]
)
async def test_planner_forces_legacy_live_behavior_pressure_sessions_offline(monkeypatch, sources):
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-only")
    repo = worker.configured_repository(MagicMock())
    lease = _lease(live=True)
    lease.checkpoint.update(repo.metadata)
    lease.principal.permissions.enabled_plugin_ids.append("financials-market")
    request = lease.session.request
    request.allowed_sources = sources
    request.source_policy = "custom"
    planner = await worker._planner(repo, lease, lease.principal.permissions)
    assert isinstance(planner, worker.OfflineDeterministicResponsesAdapter)


async def test_at19_worker_budget_callbacks_and_external_opt_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = MagicMock(spec=worker.PostgresResearchV3)
    lease = _lease(live=True)
    permissions = lease.principal.permissions
    monkeypatch.setenv("OPENAI_API_KEY", "fake-test-value")
    for name, value in (
        ("PRICE_TABLE_VERSION", "test-v1"),
        ("INPUT_PER_MILLION", "1.25"),
        ("OUTPUT_PER_MILLION", "4.25"),
        ("CACHED_PER_MILLION", "0"),
    ):
        monkeypatch.setenv("V3_OPENAI_" + name, value)
    planner = await worker._planner(repo, lease, permissions)
    assert isinstance(planner, OpenAIResponsesAdapter)
    assert planner.prices and planner.prices.charge(100, 0, 100) == 0
    repo.reserve_budget.return_value = True
    repo.budget.return_value = MagicMock(warning_80pct=True)
    call_id = await planner.reserve(Decimal("1.5"))
    await planner.hold(call_id)
    repo.hold_ambiguous_budget.assert_awaited_once_with(lease, call_id)
    assert any(c.args[2] == "budget_warning" for c in repo.checkpoint.await_args_list)
    repo.reserve_budget.return_value = False
    assert not await planner.reserve(Decimal("1.5"))
    permissions.allow_external_model_export = False
    blocked = await worker._planner(repo, lease, permissions)
    assert blocked.model_mode == "offline_deterministic"


async def test_at19_unresolved_reservation_recovery(monkeypatch: pytest.MonkeyPatch) -> None:
    repo = MagicMock(spec=worker.PostgresResearchV3)
    repo.engine = MagicMock()
    lease = _lease(live=True)
    monkeypatch.setattr(
        worker,
        "rows",
        AsyncMock(
            return_value=[
                {"call_id": "never-settled", "held": False},
                {"call_id": "previous", "held": True},
            ]
        ),
    )
    assert await worker._unreconciled(repo, lease)
    repo.hold_ambiguous_budget.assert_awaited_once_with(lease, "never-settled")


async def test_at16_relay_and_maintenance_jobs(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = MagicMock(dispose=AsyncMock())

    class Repository:
        async def relay(self, send):
            send(_job())
            return 1

    sent = []
    reconciled = AsyncMock()
    monkeypatch.setattr(scheduler, "reconcile_tombstones", reconciled)
    monkeypatch.setattr(scheduler, "PostgresResearchV3", lambda engine: Repository())
    monkeypatch.setattr(scheduler, "create_async_engine", lambda url: engine)
    monkeypatch.setattr(scheduler, "_send_v3", lambda name, job: sent.append((name, job)))
    assert await scheduler.dispatch_v3_outbox_once(CUTOFF, maintenance=True) == 1
    reconciled.assert_awaited_once_with(engine)
    assert [name for name, _ in sent] == [
        "research_v3_execute_run",
        "research_v3_verify_due_hypotheses",
        "research_v3_purge_expired_assets",
    ]
    assert all(job.as_of == CUTOFF for _, job in sent)
    engine.dispose.assert_awaited_once()


@pytest.mark.parametrize("expired", [True, False])
async def test_at19_recovery_never_reissues_expired_or_ambiguous_call(
    monkeypatch: pytest.MonkeyPatch, expired: bool
) -> None:
    lease = _lease(live=True)
    if expired:
        lease.checkpoint["active_seconds"] = 300
    repo = MagicMock(spec=worker.PostgresResearchV3)
    repo.engine = MagicMock()
    monkeypatch.setattr(worker, "current", AsyncMock(return_value=lease.principal))
    monkeypatch.setattr(worker, "_unreconciled", AsyncMock(return_value=not expired))
    planner = AsyncMock()
    monkeypatch.setattr(worker, "_planner", planner)
    await worker._investigate(repo, lease)
    planner.assert_not_awaited()
    repo.reserve_budget.assert_not_awaited()
    _, report, evidence = repo.publish.await_args.args
    assert not evidence and report.completeness_status == "insufficient_evidence"
    reason = "调查时间" if expired else "未核对计费"
    assert any(reason in gap for gap in report.gaps)


async def test_at18_raw_text_revoked_at_final_checkpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    lease = _lease()
    repo = MagicMock(spec=worker.PostgresResearchV3)
    repo.engine = MagicMock()
    monkeypatch.setattr(worker, "_unreconciled", AsyncMock(return_value=False))
    revoked = lease.principal.model_copy(deep=True)
    revoked.permissions.allow_raw_disclosure_text = False

    async def current(engine, principal):
        return revoked if repo.checkpoint.await_count >= 2 else principal

    monkeypatch.setattr(worker, "current", current)
    await worker._investigate(repo, lease)
    _, _, evidence = repo.publish.await_args.args
    assert evidence and all(e.redacted and not e.table_preview and not e.excerpt for e in evidence)


async def test_heartbeat_stops_research_on_lost_lease(monkeypatch):
    import asyncio

    lease = _lease()
    repo = AsyncMock()
    repo.renew.side_effect = worker.StaleLease
    stopped = asyncio.Event()

    async def research(*args):
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    sleep = AsyncMock()
    monkeypatch.setattr(worker.asyncio, "sleep", sleep)
    monkeypatch.setattr(worker, "_research", research)
    with pytest.raises(worker.StaleLease):
        await worker._investigate(repo, lease)
    sleep.assert_awaited_once_with(30)
    repo.renew.assert_awaited_once_with(lease)
    assert stopped.is_set()


def test_external_runtime_omits_empty_tools():
    from stock_assistant.modules.research.v3_harness_runtime import Runtime

    assert worker.ResponsesSettings.model_fields["timeout"].default == 220
    for symbol in ("XNAS:NVDA", "XNYS:IBM", "XSHE:999999"):
        lease = _lease()
        request = lease.session.request
        request.subjects[0] = request.subjects[0].model_copy(update={"ref": symbol})
        runtime = Runtime(request, lease.principal.permissions, [], None, None, None, ())
        assert runtime.allowed("load_method")
        assert not any(
            runtime.allowed(name)
            for name in (
                "search_disclosures",
                "read_evidence_table",
                "get_period_metric",
                "check_breakdown",
                "calc_financial_metric",
                "compare_peers",
            )
        )


async def test_renew_checks_fence_before_extending_the_same_run(monkeypatch):
    from stock_assistant.platform.db import research_v3

    lease = _lease()
    engine = MagicMock()
    db = engine.begin.return_value.__aenter__.return_value
    repo = research_v3.PostgresResearchV3(engine)
    fence, write = AsyncMock(), AsyncMock()
    monkeypatch.setattr(research_v3, "fence", fence)
    monkeypatch.setattr(research_v3, "write", write)
    await repo.renew(lease)
    fence.assert_awaited_once_with(db, lease)
    assert write.await_args.kwargs == {"run": lease.session.run_id}
    assert "lease_expires_at" in write.await_args.args[1]
    fence.side_effect = worker.StaleLease
    with pytest.raises(worker.StaleLease):
        await repo.renew(lease)
    write.assert_awaited_once()
