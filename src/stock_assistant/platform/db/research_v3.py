"""Transactional v3 session lifecycle, recovery, checkpointing and publication."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from stock_assistant.common.errors import ApplicationError, ErrorCode
from stock_assistant.contracts import research_v3 as v
from stock_assistant.modules.research.v3_directive import resolve_directive
from stock_assistant.modules.research.v3_tools import resolve_scope
from stock_assistant.platform.db.v3_access import intersection, preferences, require
from stock_assistant.platform.db.v3_assets import AssetRepository, bind_evidence
from stock_assistant.platform.db.v3_budget import BudgetRepository, new_task, usage
from stock_assistant.platform.db.v3_transactions import (
    VISIBLE_HYPOTHESIS,
    Lease,
    StaleLease,
    append_event,
    fence,
    fingerprint,
    one,
    receipt,
    replay,
    rows,
    write,
)

__all__ = ["Lease", "PostgresResearchV3", "StaleLease", "allows_live_planning"]

TASK_NAME = "stock_assistant.research_v3.execute_run.v3"


def allows_live_planning(
    request: v.ResearchRequestCreateV3, permissions: v.V3PermissionSet
) -> bool:
    return (
        permissions.allow_external_model_export
        and "behavior-pressure" not in request.allowed_sources
    )


async def _session(db: AsyncConnection, owner: str, sid: UUID) -> RowMapping:
    # This row serializes all writes, including events, for a session.
    return await one(
        db,
        f"""SELECT s.*,r.run_id,r.job_id,r.checkpoint_json,
        (SELECT count(*) FROM (
            SELECT call_id FROM v3_budget_ledger_entries
            WHERE owner_actor_id=:owner AND session_id=:sid GROUP BY call_id
            HAVING bool_or(entry_kind='RESERVE')
              AND NOT bool_or(entry_kind IN ('SETTLE','RELEASE'))
        ) AS unresolved) AS in_flight,
        (SELECT max(version) FROM v3_report_versions WHERE session_id=s.session_id) AS latest,
        (SELECT count(*) FROM v3_hypotheses h WHERE h.owner_actor_id=s.owner_actor_id
         AND h.linked_session_id=s.session_id AND {VISIBLE_HYPOTHESIS}) AS hypotheses
        FROM v3_research_sessions s JOIN LATERAL
          (SELECT * FROM v3_run_records r WHERE r.session_id=s.session_id
           ORDER BY created_at DESC,run_id DESC LIMIT 1) r ON true
        WHERE s.owner_actor_id=:owner AND s.session_id=:sid AND s.expires_at>now()
        AND s.deleted_at IS NULL AND NOT EXISTS (
          SELECT 1 FROM v3_deletion_tombstones WHERE owner_actor_id=:owner
          AND resource_id=:sid AND resource_kind='session')
        FOR UPDATE OF s""",  # noqa: S608 - fixed visibility predicate
        owner=owner,
        sid=sid,
    )


async def _snapshot(db: AsyncConnection, row: RowMapping) -> v.ResearchSessionViewV3:
    checkpoint = row["checkpoint_json"] or {}
    return v.ResearchSessionViewV3.model_validate(
        {
            "schema_version": "3.0",
            **{
                key: row[key]
                for key in (
                    "session_id",
                    "run_id",
                    "job_id",
                    "as_of",
                    "created_at",
                    "expires_at",
                    "execution_status",
                    "completeness_status",
                    "directive_version",
                    "lease_epoch",
                    "last_seq",
                    "model_mode",
                    "data_authenticity",
                    "parent_session_id",
                    "parent_report_version",
                )
            },
            "request": row["request_json"],
            "hypothesis_count": row["hypotheses"],
            "latest_report_version": row["latest"],
            "in_flight_count": row["in_flight"],
            "partial_findings": checkpoint.get("partial_findings", []),
            "budget": await usage(db, row["owner_actor_id"], row["session_id"]),
        }
    )


async def _dispatch(db: AsyncConnection, owner: str, sid: UUID, job: v.ResearchJobV3) -> None:
    await write(
        db,
        """INSERT INTO v3_outbox_messages
        (message_id,owner_actor_id,session_id,task_name,idempotency_key,payload_json)
        VALUES(:id,:owner,:sid,:task,:key,CAST(:payload AS jsonb))""",
        id=uuid4(),
        owner=owner,
        sid=sid,
        task=TASK_NAME,
        key=job.idempotency_key,
        payload=job.model_dump_json(),
    )


def _job(run: UUID, job: UUID, epoch: int, cutoff: datetime, correlation: UUID) -> v.ResearchJobV3:
    return v.ResearchJobV3(
        schema_version="3.0",
        job_id=job,
        correlation_id=correlation,
        enqueued_at=datetime.now(UTC),
        idempotency_key=f"{job}:{epoch}",
        run_id=run,
        lease_epoch=epoch,
        as_of=cutoff,
    )


class PostgresResearchV3(BudgetRepository, AssetRepository):
    def __init__(
        self,
        engine: AsyncEngine,
        *,
        model_id: str = "gpt-6.3-astra",
        effort: str = "high",
        price_table_version: str = "offline-v1",
        live: bool = False,
    ) -> None:
        self.engine = engine
        self.live = live
        self.metadata = {
            "model_id": model_id,
            "effort": effort,
            "price_table_version": price_table_version,
        }

    async def enqueue(
        self, request: v.ResearchCallV3[v.ResearchRequestCreateV3]
    ) -> v.ResearchSessionAcceptedV3:
        async with self.engine.begin() as db:
            if previous := await replay(db, request, v.ResearchSessionAcceptedV3):
                return previous
            accepted = await self._create(db, request, request.payload)
            return await receipt(db, request, accepted, accepted.session_id)

    async def _create(
        self,
        db: AsyncConnection,
        call: v.ResearchCallV3[Any],
        body: v.ResearchRequestCreateV3,
        parent: RowMapping | None = None,
    ) -> v.ResearchSessionAcceptedV3:
        owner = call.principal.actor_id
        sid = uuid4()
        cutoff = body.as_of or datetime.now(UTC)
        live = (
            self.live
            and body.execution_mode_preference != "offline_deterministic"
            and allows_live_planning(body, call.principal.permissions)
        )
        if body.material_refs:
            materials = await rows(
                db,
                """SELECT logical_bytes FROM v3_user_materials
                WHERE owner_actor_id=:owner AND material_id=ANY(CAST(:ids AS uuid[]))
                AND deleted_at IS NULL AND expires_at>now() FOR SHARE""",
                owner=owner,
                ids=body.material_refs,
            )
            if len(materials) != len(body.material_refs):
                raise ApplicationError(ErrorCode.NOT_FOUND, "Material unavailable")
            if sum(row["logical_bytes"] for row in materials) > v.MAX_TOTAL_BYTES:
                raise ApplicationError(
                    ErrorCode.PAYLOAD_TOO_LARGE, "Combined file size exceeds 50 MiB"
                )
        await write(
            db,
            """INSERT INTO v3_research_sessions
            (session_id,owner_actor_id,idempotency_key,request_hash,request_json,
            permission_snapshot_json,parent_session_id,parent_report_version,as_of,model_mode,
            data_authenticity) VALUES(:sid,:owner,:key,:hash,CAST(:request AS jsonb),
            CAST(:snapshot AS jsonb),:parent,:version,:cutoff,:mode,:authenticity)""",
            sid=sid,
            owner=owner,
            key=call.idempotency_key,
            hash=fingerprint(body),
            request=body.model_dump_json(),
            snapshot=call.principal.model_dump_json(),
            parent=parent["session_id"] if parent else None,
            version=parent["latest"] if parent else None,
            cutoff=cutoff,
            mode="live_astra" if live else "offline_deterministic",
            authenticity="dev_only_unverified"
            if body.source_policy == "attachments_only"
            else "synthetic_demo",
        )
        from stock_assistant.platform.db.v3_acquisition import start_finance

        await start_finance(db, call, sid, body, cutoff, parent is None, live)
        await new_task(db, owner, sid, body.budget_limit_units)
        return await self._run(db, owner, sid, cutoff, call.correlation_id, 0, 1)

    async def _run(
        self,
        db: AsyncConnection,
        owner: str,
        sid: UUID,
        cutoff: datetime,
        correlation: UUID,
        epoch: int,
        version: int,
    ) -> v.ResearchSessionAcceptedV3:
        run, job = uuid4(), uuid4()
        await write(
            db,
            """INSERT INTO v3_run_records
            (owner_actor_id,session_id,run_id,job_id,lease_epoch,directive_version,checkpoint_json)
            VALUES(:owner,:sid,:run,:job,:epoch,:version,CAST(:meta AS jsonb))""",
            owner=owner,
            sid=sid,
            run=run,
            job=job,
            epoch=epoch,
            version=version,
            meta=json.dumps(self.metadata),
        )
        await _dispatch(db, owner, sid, _job(run, job, epoch, cutoff, correlation))
        await append_event(db, sid, run, "queued", "研究已加入队列")
        url = f"/api/v3/research-sessions/{sid}"
        return v.ResearchSessionAcceptedV3(
            schema_version="3.0",
            session_id=sid,
            run_id=run,
            job_id=job,
            status_url=url,
            events_url=url + "/events",
        )

    async def load_session(
        self, request: v.ResearchCallV3[v.SessionQueryV3]
    ) -> v.ResearchSessionViewV3:
        async with self.engine.begin() as db:
            return await _snapshot(
                db, await _session(db, request.principal.actor_id, request.payload.session_id)
            )

    async def list_sessions(
        self, request: v.ResearchCallV3[v.PageQueryV3]
    ) -> v.ResearchSessionPageV3:
        owner = request.principal.actor_id
        try:
            offset = int(request.payload.cursor or 0)
            if offset < 0:
                raise ValueError
        except ValueError as exc:
            raise ApplicationError(ErrorCode.VALIDATION_ERROR, "Invalid cursor") from exc
        limit = request.payload.limit
        async with self.engine.begin() as db:
            sessions = await rows(
                db,
                """SELECT session_id FROM v3_research_sessions s
                WHERE owner_actor_id=:owner AND deleted_at IS NULL AND expires_at>now()
                AND NOT EXISTS (SELECT 1 FROM v3_deletion_tombstones WHERE owner_actor_id=:owner
                  AND resource_id=s.session_id AND resource_kind='session')
                ORDER BY created_at DESC,session_id DESC LIMIT :limit OFFSET :offset""",
                owner=owner,
                limit=limit + 1,
                offset=offset,
            )
            items = [
                await _snapshot(db, await _session(db, owner, r["session_id"]))
                for r in sessions[:limit]
            ]
            return v.ResearchSessionPageV3(
                schema_version="3.0",
                items=items,
                next_cursor=str(offset + limit) if len(sessions) > limit else None,
            )

    async def read_events(
        self, request: v.ResearchCallV3[v.SessionEventsQueryV3]
    ) -> v.RunEventPageV3:
        owner = request.principal.actor_id
        sid = request.payload.session_id
        after = request.payload.after
        async with self.engine.begin() as db:
            await _session(db, owner, sid)
            result = await rows(
                db,
                """SELECT event_json FROM v3_run_events WHERE owner_actor_id=:owner
                AND session_id=:sid AND seq>:after ORDER BY seq LIMIT 101""",
                owner=owner,
                sid=sid,
                after=after,
            )
            items = [v.RunEventV3.model_validate(row["event_json"]) for row in result[:100]]
            return v.RunEventPageV3(
                schema_version="3.0",
                items=items,
                last_seq=items[-1].seq if items else after,
                has_more=len(result) > 100,
            )

    async def continue_session(
        self,
        request: v.ResearchCallV3[v.ResourceChangeV3[v.FollowUpQuestionRequestV3]],
        updated: v.ResearchRequestCreateV3,
        *,
        preview: tuple[str, int] | None = None,
    ) -> v.ResearchSessionAcceptedV3:
        owner = request.principal.actor_id
        sid = request.payload.resource_id
        async with self.engine.begin() as db:
            if prior := await replay(db, request, v.ResearchSessionAcceptedV3):
                return prior
            row = await _session(db, owner, sid)
            if preview is not None:
                digest, directive = preview
                if directive != row["directive_version"] or not await rows(
                    db,
                    """SELECT 1 FROM v3_outbox_messages WHERE owner_actor_id=:owner
                    AND session_id=:sid AND task_name='investigation.preview'
                    AND idempotency_key=:digest""",
                    owner=owner,
                    sid=sid,
                    digest=digest,
                ):
                    raise ApplicationError(ErrorCode.CONFLICT, "INVESTIGATION_PREVIEW_REQUIRED")
            if (
                row["execution_status"] != "succeeded"
                or row["latest"] != request.payload.body.report_version
                or request.payload.body.mode != "continue_investigation"
            ):
                raise ApplicationError(
                    ErrorCode.VERSION_CONFLICT, "Continuation requires latest published version"
                )
            original = v.ResearchRequestCreateV3.model_validate(row["request_json"])
            # A confirmed continuation may add named peers. Replacing original subjects,
            # changing the time boundary, or expanding source rights requires a fork.
            prior_refs = {s.ref for s in original.subjects}
            refs = {s.ref for s in updated.subjects}
            if (
                request.payload.body.confirmed_budget_units is None
                or not prior_refs <= refs
                or len(updated.subjects) > 3
                or len(refs) != len(updated.subjects)
                or original.model_dump(exclude={"question", "subjects"})
                != updated.model_dump(exclude={"question", "subjects"})
            ):
                raise ApplicationError(ErrorCode.CONFLICT, "Scope change requires a fork")
            if refs - prior_refs:
                snapshot = v.V3PersonaSummary.model_validate(row["permission_snapshot_json"])
                effective = intersection(snapshot.permissions, request.principal.permissions)
                latest = await preferences(db, owner)
                if latest:
                    effective = intersection(
                        effective, v.V3PermissionSet.model_validate(latest["permissions"])
                    )
                require(effective, "instrument-directory")
                require(effective, "filings-disclosures")
                resolved = resolve_scope(
                    request.payload.body.question, row["as_of"], for_follow_up=True
                )
                if (
                    original.source_policy == "attachments_only"
                    or resolved.needs_confirmation
                    or not refs - prior_refs
                    <= {key for c in resolved.candidates for key in (c.ref, c.ticker)}
                ):
                    raise ApplicationError(ErrorCode.RIGHTS_BLOCKED, "Peer outside confirmed scope")
            await write(
                db,
                """UPDATE v3_research_sessions SET execution_status='queued',
                completeness_status='pending',
                directive_version=directive_version+1,lease_epoch=lease_epoch+1,
                request_json=CAST(:body AS jsonb) WHERE session_id=:sid""",
                sid=sid,
                body=updated.model_dump_json(),
            )
            accepted = await self._run(
                db,
                owner,
                sid,
                row["as_of"],
                request.correlation_id,
                row["lease_epoch"] + 1,
                row["directive_version"] + 1,
            )
            return await receipt(db, request, accepted, sid)

    async def operate_session(
        self, request: v.ResearchCallV3[v.ResourceChangeV3[v.SessionOperationRequestV3]]
    ) -> v.SessionOperationResultV3:
        sid = request.payload.resource_id
        owner = request.principal.actor_id
        change = request.payload.body
        op = change.operation
        async with self.engine.begin() as db:
            if prior := await replay(db, request, v.SessionOperationResultV3):
                return prior
            row = await _session(db, owner, sid)
            if change.expected_directive_version != row["directive_version"]:
                raise ApplicationError(ErrorCode.VERSION_CONFLICT, "Directive version changed")
            body = v.ResearchRequestCreateV3.model_validate(row["request_json"])
            fork = None
            if op == "fork_scope":
                body.as_of = change.as_of or row["as_of"]
                if change.subjects is not None:
                    body.subjects = change.subjects
                fork = await self._create(db, request, body, row)
            else:
                status = row["execution_status"]
                allowed = {
                    "pause": {"queued", "running"},
                    "resume": {"paused"},
                    "cancel": {"running", "paused", "queued", "failed"},
                    "retry": {"failed"},
                    "supplement": {"running", "paused", "queued"},
                    "finish_with_current": {"running", "paused", "queued"},
                }
                if status not in allowed[op]:
                    raise ApplicationError(
                        ErrorCode.CONFLICT, "Operation unavailable in current state"
                    )
                checkpoint = row["checkpoint_json"] or {}
                if op == "supplement":
                    # The active directive is independent of superseded turns.
                    # Keep cost/lease state, never stale evidence or cached derivations.
                    body.question = str(change.instruction)
                    checkpoint["instruction"] = body.question
                    checkpoint["directive"] = resolve_directive(
                        body.question, supplement=True
                    ).checkpoint()
                    for key in (
                        "tool_manifest",
                        "scope_id",
                        "tool_results",
                        "calls",
                        "calculations",
                        "evidence_ids",
                        "partial_findings",
                        "gaps",
                        "finish",
                    ):
                        checkpoint.pop(key, None)
                if op == "finish_with_current":
                    checkpoint["finish"] = True
                new_status = {"pause": "paused", "cancel": "cancelled"}.get(op, "queued")
                if op == "supplement" and status == "paused":
                    new_status = "paused"
                epoch = row["lease_epoch"] + 1
                version = row["directive_version"] + 1
                await write(
                    db,
                    """UPDATE v3_research_sessions SET lease_epoch=:epoch,
                    directive_version=:version,execution_status=:status,
                    request_json=CAST(:body AS jsonb)
                    WHERE session_id=:sid""",
                    epoch=epoch,
                    version=version,
                    status=new_status,
                    body=body.model_dump_json(),
                    sid=sid,
                )
                await write(
                    db,
                    """UPDATE v3_run_records SET lease_epoch=:epoch,
                    directive_version=:version,lease_expires_at=NULL,completed_at=NULL,
                    checkpoint_json=CAST(:checkpoint AS jsonb),
                    attempt=attempt+:inc WHERE run_id=:run""",
                    epoch=epoch,
                    version=version,
                    run=row["run_id"],
                    checkpoint=json.dumps(checkpoint),
                    inc=int(op == "retry"),
                )
                if new_status == "queued":
                    await _dispatch(
                        db,
                        owner,
                        sid,
                        _job(
                            row["run_id"],
                            row["job_id"],
                            epoch,
                            row["as_of"],
                            request.correlation_id,
                        ),
                    )
                await append_event(
                    db,
                    sid,
                    row["run_id"],
                    "cancelled" if op == "cancel" else "directive_changed",
                    op,
                )
            snapshot = await _snapshot(db, await _session(db, owner, sid))
            return await receipt(
                db,
                request,
                v.SessionOperationResultV3(
                    schema_version="3.0", operation=op, session=snapshot, fork=fork
                ),
                sid,
            )

    async def relay(self, send: Callable[[v.ResearchJobV3], None], limit: int = 100) -> int:
        """Republish lost deliveries and expired leases. Claim fences duplicate delivery."""
        async with self.engine.begin() as db:
            messages = await rows(
                db,
                """SELECT m.message_id,m.payload_json,s.lease_epoch
                FROM v3_outbox_messages m JOIN v3_research_sessions s
                USING(session_id,owner_actor_id)
                JOIN v3_run_records r ON r.run_id=CAST(m.payload_json->>'run_id' AS uuid)
                WHERE m.task_name=:task AND m.available_at<=now() AND s.deleted_at IS NULL
                 AND s.expires_at>now() AND r.completed_at IS NULL
                 AND NOT EXISTS (SELECT 1 FROM v3_deletion_tombstones t
                    WHERE t.owner_actor_id=s.owner_actor_id AND t.resource_id=s.session_id
                    AND t.resource_kind='session') AND
                 ((s.execution_status='queued' AND
                   CAST(m.payload_json->>'lease_epoch' AS bigint)=s.lease_epoch AND
                   (m.dispatched_at IS NULL OR m.dispatched_at<now()-interval '2 minutes'))
                  OR (s.execution_status='running' AND r.lease_expires_at<now()
                   AND (CAST(m.payload_json->>'lease_epoch' AS bigint)=s.lease_epoch-1
                     OR (CAST(m.payload_json->>'lease_epoch' AS bigint)=s.lease_epoch
                         AND m.dispatched_at<now()-interval '2 minutes'))))
                ORDER BY m.created_at LIMIT :limit FOR UPDATE OF m SKIP LOCKED""",
                task=TASK_NAME,
                limit=limit,
            )
            for message in messages:
                job = v.ResearchJobV3.model_validate(message["payload_json"])
                job.lease_epoch = message["lease_epoch"]
                send(job)
                await write(
                    db,
                    """UPDATE v3_outbox_messages SET attempts=attempts+1,
                    dispatched_at=now(),payload_json=CAST(:job AS jsonb) WHERE message_id=:id""",
                    id=message["message_id"],
                    job=job.model_dump_json(),
                )
            return len(messages)

    async def claim(self, job: v.ResearchJobV3) -> Lease | None:
        async with self.engine.begin() as db:
            candidates = await rows(
                db,
                """SELECT s.session_id,s.owner_actor_id,s.lease_epoch
                FROM v3_research_sessions s JOIN v3_run_records r USING(session_id,owner_actor_id)
                WHERE r.job_id=:job AND r.run_id=:run AND r.completed_at IS NULL
                AND s.deleted_at IS NULL AND s.expires_at>now() AND
                s.directive_version=r.directive_version
                AND r.lease_epoch=s.lease_epoch AND s.lease_epoch=:epoch
                AND NOT EXISTS (SELECT 1 FROM v3_deletion_tombstones t
                    WHERE t.owner_actor_id=s.owner_actor_id AND t.resource_id=s.session_id
                    AND t.resource_kind='session')
                AND (s.execution_status='queued' OR (s.execution_status='running'
                     AND r.lease_expires_at<clock_timestamp())) FOR UPDATE OF s,r""",
                job=job.job_id,
                run=job.run_id,
                epoch=job.lease_epoch or 0,
            )
            if not candidates or job.run_id is None:
                return None
            sid = candidates[0]["session_id"]
            owner = candidates[0]["owner_actor_id"]
            await write(
                db,
                """UPDATE v3_research_sessions SET lease_epoch=lease_epoch+1,
                execution_status='running' WHERE session_id=:sid""",
                sid=sid,
            )
            await write(
                db,
                """UPDATE v3_run_records SET lease_epoch=lease_epoch+1,
                lease_expires_at=clock_timestamp()+interval '2 minutes' WHERE run_id=:run""",
                run=job.run_id,
            )
            await append_event(db, sid, job.run_id, "status_changed", "研究进行中")
            row = await _session(db, owner, sid)
            checkpoint = row["checkpoint_json"] or {}
            return Lease(
                await _snapshot(db, row),
                v.V3PersonaSummary.model_validate(row["permission_snapshot_json"]),
                checkpoint,
                bool(checkpoint.get("finish")),
            )

    async def validate(self, lease: Lease) -> None:
        async with self.engine.begin() as db:
            await fence(db, lease)

    async def renew(self, lease: Lease) -> None:
        async with self.engine.begin() as db:
            await fence(db, lease)
            await write(
                db,
                """UPDATE v3_run_records SET lease_expires_at=clock_timestamp()+interval '2 minutes'
                WHERE run_id=:run""",
                run=lease.session.run_id,
            )

    async def checkpoint(
        self,
        lease: Lease,
        data: dict[str, Any],
        kind: v.RunEventKindV3,
        summary: str,
        evidence_ids: list[str] | None = None,
    ) -> None:
        async with self.engine.begin() as db:
            await fence(db, lease)
            await write(
                db,
                """UPDATE v3_run_records SET checkpoint_json=checkpoint_json||CAST(:data AS jsonb),
                lease_expires_at=clock_timestamp()+interval '2 minutes' WHERE run_id=:run""",
                data=json.dumps(data),
                run=lease.session.run_id,
            )
            await append_event(
                db, lease.session.session_id, lease.session.run_id, kind, summary, evidence_ids
            )

    async def publish(
        self, lease: Lease, report: v.ReportVersionV3, evidence: list[v.EvidenceDrilldownV3]
    ) -> None:
        session = lease.session
        sid = session.session_id
        parent = session.latest_report_version
        if (
            report.session_id != sid
            or report.version != (parent or 0) + 1
            or report.as_of != session.as_of
            or report.parent_report_version != parent
        ):
            raise ApplicationError(ErrorCode.VERSION_CONFLICT, "Report scope or version mismatch")
        async with self.engine.begin() as db:
            await fence(db, lease)
            from stock_assistant.platform.db.v3_snapshots import prepare, save

            snapshots = await prepare(db, lease, report, evidence)
            await bind_evidence(db, lease, evidence)
            await write(
                db,
                """INSERT INTO v3_report_versions
                (owner_actor_id,session_id,run_id,version,parent_version,as_of,report_json)
                VALUES(:owner,:sid,:run,:version,:parent,:cutoff,CAST(:report AS jsonb))""",
                owner=lease.principal.actor_id,
                sid=sid,
                run=session.run_id,
                version=report.version,
                parent=parent,
                cutoff=session.as_of,
                report=report.model_dump_json(),
            )
            await save(db, lease, report, snapshots)
            await write(
                db,
                """UPDATE v3_research_sessions SET execution_status='succeeded',
                completeness_status=:quality,model_mode=:mode,
                data_authenticity=:auth WHERE session_id=:sid""",
                quality=report.completeness_status,
                mode=report.model_mode,
                auth=report.data_authenticity,
                sid=sid,
            )
            await self._close(db, session.run_id)
            await append_event(
                db, sid, session.run_id, "report_published", f"已发布第 {report.version} 版"
            )
            await append_event(db, sid, session.run_id, "completed", "研究完成")

    async def fail(self, lease: Lease, summary: str) -> None:
        async with self.engine.begin() as db:
            await fence(db, lease)
            await write(
                db,
                """UPDATE v3_research_sessions SET execution_status='failed'
                WHERE session_id=:sid""",
                sid=lease.session.session_id,
            )
            await self._close(db, lease.session.run_id)
            await append_event(
                db, lease.session.session_id, lease.session.run_id, "failed", summary
            )

    async def _close(self, db: AsyncConnection, run: UUID) -> None:
        await write(
            db,
            """UPDATE v3_run_records SET completed_at=now(),lease_expires_at=NULL
             WHERE run_id=:run""",
            run=run,
        )
