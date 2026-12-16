"""Common transaction helpers for the v3 workbench."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncConnection

from stock_assistant.common.errors import ApplicationError, ErrorCode
from stock_assistant.contracts import research_v3 as v

# All consumers join the scoped hypothesis row as h before pagination/aggregation.
VISIBLE_HYPOTHESIS = """NOT EXISTS (
    SELECT 1 FROM v3_deletion_tombstones t WHERE t.owner_actor_id=h.owner_actor_id AND (
      (t.resource_kind='hypothesis' AND t.resource_id=h.hypothesis_id) OR
      (t.resource_kind='session' AND t.resource_id=h.source_session_id AND t.delete_hypotheses)
    )
)"""


class StaleLease(Exception):
    """A more recent worker or user directive owns the run."""


@dataclass(frozen=True, slots=True)
class Lease:
    session: v.ResearchSessionViewV3
    principal: v.V3PersonaSummary
    checkpoint: dict[str, Any]
    finish: bool


async def rows(db: AsyncConnection, sql: str, **args: object) -> list[RowMapping]:
    return list((await db.execute(text(sql), args)).mappings())


async def one(db: AsyncConnection, sql: str, **args: object) -> RowMapping:
    result = (await db.execute(text(sql), args)).mappings().one_or_none()
    if result is None:
        raise ApplicationError(ErrorCode.NOT_FOUND, "Resource unavailable")
    return result


async def write(db: AsyncConnection, sql: str, **args: object) -> None:
    await db.execute(text(sql), args)


async def fence(db: AsyncConnection, lease: Lease) -> None:
    session = lease.session
    valid = await rows(
        db,
        """
    SELECT s.session_id FROM v3_research_sessions s
    JOIN v3_run_records r USING(session_id,owner_actor_id)
    WHERE s.owner_actor_id=:owner AND s.session_id=:sid AND r.run_id=:run
      AND s.lease_epoch=:epoch AND s.directive_version=:version
      AND s.lease_epoch=r.lease_epoch AND s.directive_version=r.directive_version
      AND s.execution_status='running' AND s.deleted_at IS NULL AND s.expires_at>now()
      AND r.lease_expires_at>clock_timestamp() AND r.completed_at IS NULL
      AND NOT EXISTS (SELECT 1 FROM v3_deletion_tombstones t
                    WHERE t.owner_actor_id=s.owner_actor_id AND t.resource_id=s.session_id
                    AND t.resource_kind='session')
    FOR UPDATE OF s,r
    """,
        owner=lease.principal.actor_id,
        sid=session.session_id,
        run=session.run_id,
        epoch=session.lease_epoch,
        version=session.directive_version,
    )
    if not valid:
        raise StaleLease


def fingerprint(payload: v.V3Contract) -> str:
    return hashlib.sha256(
        json.dumps(payload.model_dump(mode="json"), sort_keys=True).encode()
    ).hexdigest()


def request_hash(request: v.ResearchCallV3[Any]) -> str:
    if request.lab_binding_id:
        return hashlib.sha256(
            f"create:lab.v1:{request.lab_binding_id}:{fingerprint(request.payload)}".encode()
        ).hexdigest()
    return fingerprint(request.payload)


async def replay[T: v.V3Contract](
    db: AsyncConnection, request: v.ResearchCallV3[Any], cls: type[T]
) -> T | None:
    """Serialize an owner/key pair and read a completed mutation receipt."""
    owner = request.principal.actor_id
    key = request.idempotency_key
    if not key:
        raise ApplicationError(ErrorCode.VALIDATION_ERROR, "Idempotency-Key required")
    await write(db, "SELECT pg_advisory_xact_lock(hashtextextended(:key,0))", key=f"{owner}/{key}")
    matches = await rows(
        db,
        """SELECT payload_json FROM v3_outbox_messages
    WHERE owner_actor_id=:owner AND task_name='mutation.receipt' AND idempotency_key=:key""",
        owner=owner,
        key=key,
    )
    if matches:
        receipt = matches[0]["payload_json"]
        if receipt["hash"] != request_hash(request) or receipt["class"] != cls.__name__:
            raise ApplicationError(ErrorCode.IDEMPOTENCY_MISMATCH, "Idempotency key already used")
        return cls.model_validate(receipt["result"])
    return None


async def receipt[T: v.V3Contract](
    db: AsyncConnection, request: v.ResearchCallV3[Any], result: T, sid: UUID | None = None
) -> T:
    """Store already-dispatched receipts atomically. Session deletion cascades private results."""
    await write(
        db,
        """INSERT INTO v3_outbox_messages
    (message_id,owner_actor_id,session_id,task_name,idempotency_key,payload_json,dispatched_at)
    VALUES(:id,:owner,:sid,'mutation.receipt',:key,CAST(:payload AS jsonb),now())""",
        id=uuid4(),
        owner=request.principal.actor_id,
        sid=sid,
        key=request.idempotency_key,
        payload=json.dumps(
            {
                "hash": request_hash(request),
                "class": type(result).__name__,
                "result": result.model_dump(mode="json"),
            }
        ),
    )
    return result


async def append_event(
    db: AsyncConnection,
    sid: UUID,
    run: UUID,
    kind: v.RunEventKindV3,
    summary: str,
    evidence_ids: list[str] | None = None,
) -> None:
    row = await one(
        db,
        """SELECT owner_actor_id,last_seq,execution_status FROM v3_research_sessions
                        WHERE session_id=:sid FOR UPDATE""",
        sid=sid,
    )
    event = v.RunEventV3(
        schema_version="3.0",
        session_id=sid,
        run_id=run,
        seq=row["last_seq"] + 1,
        occurred_at=datetime.now(UTC),
        kind=kind,
        summary=summary[:1000],
        evidence_ids=evidence_ids or [],
        execution_status=row["execution_status"],
    )
    await write(
        db,
        """INSERT INTO v3_run_events
        (owner_actor_id,session_id,run_id,seq,event_kind,event_json,occurred_at)
        VALUES(:owner,:sid,:run,:seq,:kind,CAST(:event AS jsonb),:at)""",
        owner=row["owner_actor_id"],
        sid=sid,
        run=run,
        seq=event.seq,
        kind=kind,
        event=event.model_dump_json(),
        at=event.occurred_at,
    )
