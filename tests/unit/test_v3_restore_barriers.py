"""N04A-05. A failing restore blocks every v3 admission point, including maintenance."""

from __future__ import annotations

from datetime import UTC, datetime
from types import ModuleType
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from apps.api import main as api
from apps.scheduler import main as scheduler
from apps.worker import celery_app as celery
from celery.worker.components import Consumer
from fastapi import FastAPI

from stock_assistant.contracts.research_v3 import ResearchJobV3
from stock_assistant.platform.db import v3_worker as worker


def failed_restore(
    monkeypatch: pytest.MonkeyPatch, module: ModuleType
) -> tuple[MagicMock, AsyncMock]:
    engine = MagicMock(dispose=AsyncMock())
    cleanup = AsyncMock(side_effect=RuntimeError("restore unavailable"))

    def create_engine(url: str, *, pool_pre_ping: bool = False) -> MagicMock:
        if module is api:
            assert pool_pre_ping
        return engine

    monkeypatch.setattr(module, "create_async_engine", create_engine)
    monkeypatch.setattr(module, "reconcile_tombstones", cleanup)
    return engine, cleanup


async def test_api_restore_required_before_binding_workbench(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, cleanup = failed_restore(monkeypatch, api)
    application = FastAPI()
    bind = MagicMock()
    monkeypatch.setattr(api, "bind_workbench", bind)
    with pytest.raises(RuntimeError, match="restore unavailable"):
        async with api.lifespan(application):
            pytest.fail("API served before reconciliation")
    cleanup.assert_awaited_once_with(engine)
    bind.assert_not_called()
    engine.dispose.assert_awaited_once()


@pytest.mark.parametrize("maintenance", [False, True])
async def test_scheduler_blocks_relay_and_maintenance_until_restored(
    monkeypatch: pytest.MonkeyPatch, maintenance: bool
) -> None:
    engine, cleanup = failed_restore(monkeypatch, scheduler)
    send = MagicMock()
    repository = MagicMock()
    monkeypatch.setattr(scheduler, "_send_v3", send)
    monkeypatch.setattr(scheduler, "PostgresResearchV3", repository)
    with pytest.raises(RuntimeError, match="restore unavailable"):
        await scheduler.dispatch_v3_outbox_once(datetime.now(UTC), maintenance=maintenance)
    cleanup.assert_awaited_once_with(engine)
    repository.assert_not_called()
    send.assert_not_called()
    engine.dispose.assert_awaited_once()


def test_celery_reconciliation_is_a_mandatory_pre_consumer_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, cleanup = failed_restore(monkeypatch, celery)
    assert celery.ReconcileResearch in celery.celery_app.steps["worker"]
    assert Consumer.last and not celery.ReconcileResearch.last
    instance = MagicMock()
    step = celery.ReconcileResearch(instance)
    with pytest.raises(RuntimeError, match="restore unavailable"):
        step.start(instance)
    cleanup.assert_awaited_once_with(engine)
    engine.dispose.assert_awaited_once()


@pytest.mark.parametrize("operation", [worker.execute_run, worker._verify])
async def test_worker_blocks_leases_and_due_verification_when_restore_fails(
    monkeypatch: pytest.MonkeyPatch, operation
) -> None:
    engine, cleanup = failed_restore(monkeypatch, worker)
    repo = MagicMock()
    verify = AsyncMock()
    monkeypatch.setattr(worker, "PostgresResearchV3", repo)
    monkeypatch.setattr(worker, "verify_due", verify)
    now = datetime.now(UTC)
    job = ResearchJobV3(
        schema_version="3.0",
        job_id=uuid4(),
        correlation_id=uuid4(),
        enqueued_at=now,
        idempotency_key=uuid4().hex,
        run_id=uuid4(),
        lease_epoch=0,
        as_of=now,
    )
    with pytest.raises(RuntimeError, match="restore unavailable"):
        await operation(engine, job)
    cleanup.assert_awaited_once_with(engine)
    repo.assert_not_called()
    verify.assert_not_awaited()
