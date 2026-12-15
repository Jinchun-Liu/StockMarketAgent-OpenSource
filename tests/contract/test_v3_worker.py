"""The Celery boundary validates each wire request before resolving the v3 service."""

from unittest.mock import create_autospec
from uuid import uuid4

import pytest
from apps.worker import tasks
from apps.worker.task_names import TASK_NAMES
from pydantic import ValidationError

from stock_assistant.common.errors import ApplicationError, ErrorCode
from stock_assistant.common.time import utc_now
from stock_assistant.contracts.research_v3 import ResearchJobResultV3, ResearchJobV3
from stock_assistant.ports.research_v3 import ResearchWorkerV3Port


def _job() -> ResearchJobV3:
    return ResearchJobV3(
        schema_version="3.0",
        job_id=uuid4(),
        correlation_id=uuid4(),
        enqueued_at=utc_now(),
        idempotency_key="v3-test",
        run_id=uuid4(),
        lease_epoch=0,
        as_of=utc_now(),
    )


@pytest.mark.parametrize(
    "operation", ["execute_run", "verify_due_hypotheses", "purge_expired_assets"]
)
def test_v3_worker_dispatch(monkeypatch: pytest.MonkeyPatch, operation: str) -> None:
    key = f"research_v3_{operation}"
    task = getattr(tasks, key)
    assert task.name == TASK_NAMES[key] == f"stock_assistant.research_v3.{operation}.v3"
    monkeypatch.setattr(tasks.celery_app, "research_worker_v3", None, raising=False)
    with pytest.raises(ValidationError):
        task({"schema_version": "3.0"})
    job = _job()
    wire = job.model_dump(mode="json")
    with pytest.raises(ApplicationError) as missing:
        task(wire)
    assert missing.value.code == ErrorCode.DEPENDENCY_UNAVAILABLE

    worker = create_autospec(ResearchWorkerV3Port, instance=True)
    tasks.bind_research_worker_v3(worker)
    handler = getattr(worker, operation)
    result = ResearchJobResultV3(
        schema_version="3.0",
        job_id=job.job_id,
        completed_at=utc_now(),
        processed_count=1,
    )
    handler.return_value = result
    assert task(wire) == result.model_dump(mode="json")
    handler.assert_called_once_with(job)
    handler.return_value = result.model_copy(update={"job_id": uuid4()})
    with pytest.raises(ApplicationError) as mismatch:
        task(wire)
    assert mismatch.value.code == ErrorCode.CONFLICT


@pytest.mark.parametrize("missing", ["run_id", "lease_epoch"])
def test_run_requires_fenced_identity(missing: str) -> None:
    wire = _job().model_dump(mode="json", exclude={missing})
    with pytest.raises(ApplicationError) as invalid:
        tasks.research_v3_execute_run(wire)
    assert invalid.value.code == ErrorCode.VALIDATION_ERROR
