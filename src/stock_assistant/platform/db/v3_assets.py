"""Canonical disclosure bindings and deletion replay. Public data survives private purges."""

from __future__ import annotations

import json
from uuid import UUID, uuid4

from pydantic import Field
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from stock_assistant.common.errors import ApplicationError, ErrorCode
from stock_assistant.contracts import research_v3 as v
from stock_assistant.modules.research.v3_corpus import SyntheticDisclosureV3, load_disclosures
from stock_assistant.modules.research.v3_directive import project_preview, resolve_directive
from stock_assistant.modules.research.v3_tools import character_vector, drilldown
from stock_assistant.platform.db import v3_eod
from stock_assistant.platform.db.v3_access import current, require, session_access
from stock_assistant.platform.db.v3_transactions import (
    VISIBLE_HYPOTHESIS,
    Lease,
    one,
    receipt,
    replay,
    rows,
    write,
)
from stock_assistant.platform.v3_market import read_post_close


async def _canonical(db: AsyncConnection, doc: SyntheticDisclosureV3) -> UUID:
    body = doc.model_dump_json()
    await write(
        db,
        """INSERT INTO v3_canonical_disclosures
        (disclosure_id,source_id,document_key,revision_no,parser_version,disclosed_at,known_at,
        period_start,period_end,object_ref,rights_ref,logical_bytes)
        VALUES(:id,:source,:key,:revision,'v1',:published,:known,:start,:end,:ref,:rights,:size)
        ON CONFLICT DO NOTHING""",
        id=uuid4(),
        source=doc.source_id,
        key=doc.document_key,
        revision=doc.revision_no,
        published=doc.disclosed_at,
        known=doc.known_at,
        start=doc.period_start,
        end=doc.period_end,
        ref=doc.document_id,
        rights=doc.source_id,
        size=len(body.encode()),
    )
    disclosure = await one(
        db,
        """SELECT disclosure_id FROM v3_canonical_disclosures
        WHERE source_id=:source AND document_key=:key AND revision_no=:revision
        AND parser_version='v1'""",
        source=doc.source_id,
        key=doc.document_key,
        revision=doc.revision_no,
    )
    did = disclosure["disclosure_id"]
    await write(
        db,
        """INSERT INTO v3_canonical_disclosure_chunks
        (chunk_id,disclosure_id,chunk_no,location_json,text_content)
        VALUES(:id,:did,0,'{}',:body) ON CONFLICT DO NOTHING""",
        id=uuid4(),
        did=did,
        body=body,
    )
    chunk = await one(
        db,
        """SELECT chunk_id FROM v3_canonical_disclosure_chunks
        WHERE disclosure_id=:did AND chunk_no=0""",
        did=did,
    )
    cid: UUID = chunk["chunk_id"]
    if not await rows(
        db,
        """SELECT 1 FROM v3_canonical_vectors WHERE chunk_id=:id
          AND encoder_version='char-hash-512-v1'""",
        id=cid,
    ):
        await write(
            db,
            """INSERT INTO v3_canonical_vectors(chunk_id,encoder_version,embedding)
            VALUES(:id,'char-hash-512-v1',CAST(:vector AS vector)) ON CONFLICT DO NOTHING""",
            id=cid,
            vector=json.dumps(character_vector(body)),
        )
    return cid


async def _market_pointer(db: AsyncConnection, lease: Lease, item: v.EvidenceDrilldownV3) -> UUID:
    """Share only the immutable public assessment locator. Never duplicate source bars."""
    request = lease.session.request
    require(lease.principal.permissions, "financials-market")
    if (
        request.source_policy != "custom"
        or "behavior-pressure" not in request.allowed_sources
        or "XSHG:603986" not in {s.ref for s in request.subjects}
    ):
        raise ApplicationError(ErrorCode.RIGHTS_BLOCKED, "Market source not granted")
    market = await read_post_close(db, lease.principal.actor_id, "XSHG:603986", item.as_of)
    if (
        not market
        or market.score is None
        or str(market.assessment_id) != item.document_version
        or item.evidence_id != f"behavior:{market.assessment_id}"
    ):
        raise ApplicationError(ErrorCode.RIGHTS_BLOCKED, "Market assessment unavailable")
    await write(
        db,
        """INSERT INTO v3_canonical_disclosures
        (disclosure_id,source_id,document_key,revision_no,parser_version,disclosed_at,known_at,
        period_start,period_end,object_ref,rights_ref,logical_bytes)
        VALUES(:id,'behavior-pressure',:key,1,'behavior-v1',:generated,:known,:start,:end,
               :ref,:rights,0) ON CONFLICT DO NOTHING""",
        id=uuid4(),
        key=item.document_version,
        generated=market.generated_at,
        known=market.pit_lineage.assessment_revision_known_at,
        start=market.window_start.date(),
        end=market.window_end.date(),
        ref=item.evidence_id,
        rights=market.pit_lineage.rights_snapshot_hash,
    )
    doc = await one(
        db,
        """SELECT disclosure_id FROM v3_canonical_disclosures
        WHERE source_id='behavior-pressure' AND document_key=:key AND revision_no=1
        AND parser_version='behavior-v1'""",
        key=item.document_version,
    )
    await write(
        db,
        """INSERT INTO v3_canonical_disclosure_chunks
      (chunk_id,disclosure_id,chunk_no,location_json,text_content)
      VALUES(:id,:did,0,CAST(:location AS jsonb),'') ON CONFLICT DO NOTHING""",
        id=uuid4(),
        did=doc["disclosure_id"],
        location=json.dumps({"assessment_id": item.document_version}),
    )
    chunk = await one(
        db,
        """SELECT chunk_id FROM v3_canonical_disclosure_chunks
         WHERE disclosure_id=:did AND chunk_no=0""",
        did=doc["disclosure_id"],
    )
    return UUID(str(chunk["chunk_id"]))


async def bind_evidence(
    db: AsyncConnection, lease: Lease, evidence: list[v.EvidenceDrilldownV3]
) -> None:
    docs = {doc.document_id: doc for doc in load_disclosures()}
    chunks: dict[str, UUID] = {}
    session = lease.session
    owner = lease.principal.actor_id
    directive = resolve_directive(
        session.request.question,
        supplement=lease.checkpoint.get("instruction") == session.request.question,
    )
    for item in sorted(evidence, key=lambda e: e.document_version):
        grants = lease.principal.permissions.model_dump(mode="json")
        material_id = None
        cid = None
        doc = docs.get(item.document_version)
        if item.as_of != session.as_of:
            raise ApplicationError(ErrorCode.RIGHTS_BLOCKED, "Evidence cutoff mismatch")
        citation_id = None
        if item.evidence_id.startswith("web:"):
            from stock_assistant.platform.llm.v3_web import permitted, rights_ref

            rights = rights_ref()
            citation_id = UUID(item.document_version)
            if (
                not rights
                or not permitted(session.model_mode, session.request, lease.principal.permissions)
                or item.evidence_id != "web:" + citation_id.hex
            ):
                raise ApplicationError(ErrorCode.RIGHTS_BLOCKED, "Web citation denied")
            await one(
                db,
                """SELECT 1 FROM v3_web_citations WHERE owner_actor_id=:o AND session_id=:s
                AND citation_id=:id AND rights_ref=:r AND greatest(known_at, retrieved_at)<=:at
                AND url=:url
                AND (title=:title OR :redacted)""",
                o=owner,
                s=session.session_id,
                id=citation_id,
                r=rights,
                at=session.as_of,
                url=item.section_path[0],
                title=item.excerpt,
                redacted=item.redacted,
            )
            locator = item.model_dump_json()
        elif item.evidence_id.startswith("sec:"):
            require(lease.principal.permissions, "filings-disclosures")
            record = await one(
                db,
                """SELECT c.chunk_id FROM v3_canonical_disclosure_chunks c
                JOIN v3_canonical_disclosures d USING(disclosure_id)
                JOIN v3_finance_runs r ON r.owner_actor_id=:o AND r.session_id=:s
                WHERE c.chunk_id=:c AND c.location_json->>'evidence_id'=:e AND
                d.source_id='sec-edgar'
                AND d.document_key=:doc AND r.acquired_refs_json ? CAST(c.chunk_id AS text)
                AND d.known_at<=:at AND d.disclosed_at<=:at""",
                o=owner,
                s=session.session_id,
                c=UUID(item.document_version),
                e=item.evidence_id,
                doc=item.document_key,
                at=session.as_of,
            )
            from stock_assistant.platform.sources.sec_edgar import SecPolicy

            grants["sec_rights"] = SecPolicy().digest
            cid = record["chunk_id"]
            locator = item.model_dump_json(exclude={"table_preview", "excerpt"})
        elif doc:
            if directive.restricted:
                if not directive.allows_ref(item.evidence_id):
                    raise ApplicationError(ErrorCode.RIGHTS_BLOCKED, "Evidence outside directive")
                # Bind the row projection to this immutable locator. Later changes to
                # the session's question must not reshape a historical preview.
                grants["preview_refs"] = [
                    c.evidence_id
                    for p in doc.pages
                    for c in p.cells
                    if directive.allows_ref(c.evidence_id)
                ]
            if (
                max(doc.known_at, doc.disclosed_at) > session.as_of
                or doc.document_key != item.document_key
                or (
                    session.request.source_policy == "custom"
                    and doc.source_id not in session.request.allowed_sources
                    and doc.document_id not in session.request.allowed_sources
                )
                or session.request.source_policy == "attachments_only"
                or not any(c.evidence_id == item.evidence_id for p in doc.pages for c in p.cells)
            ):
                raise ApplicationError(ErrorCode.RIGHTS_BLOCKED, "Evidence outside permitted scope")
            if doc.document_id not in chunks:
                chunks[doc.document_id] = await _canonical(db, doc)
            cid = chunks[doc.document_id]
            locator = item.model_dump_json(exclude={"table_preview", "excerpt"})
        elif item.document_key == "behavior-pressure":
            cid = await _market_pointer(db, lease, item)
            locator = item.model_dump_json(exclude={"table_preview", "excerpt"})
        else:
            material_id = UUID(item.document_key)
            if material_id not in session.request.material_refs:
                raise ApplicationError(ErrorCode.RIGHTS_BLOCKED, "Unrelated attachment")
            await one(
                db,
                """SELECT 1 FROM v3_user_materials WHERE material_id=:id AND owner_actor_id=:owner
                AND deleted_at IS NULL AND expires_at>now() FOR SHARE""",
                owner=owner,
                id=material_id,
            )
            locator = item.model_dump_json()
        await write(
            db,
            """INSERT INTO v3_session_evidence_bindings
            (owner_actor_id,session_id,evidence_id,chunk_id,material_id,citation_id,
            locator_json,permissions_json)
            VALUES(:owner,:sid,:eid,:cid,:mid,:web,CAST(:locator AS jsonb),CAST(:grants AS jsonb))
            ON CONFLICT DO NOTHING""",
            owner=owner,
            sid=session.session_id,
            eid=item.evidence_id,
            cid=cid,
            mid=material_id,
            web=citation_id,
            locator=locator,
            grants=json.dumps(grants),
        )


async def _purge(db: AsyncConnection, owner: str, sid: UUID, delete_hypotheses: bool) -> None:
    if delete_hypotheses:
        await write(
            db,
            """DELETE FROM v3_outbox_messages WHERE owner_actor_id=:owner
            AND task_name='mutation.receipt' AND payload_json->'result'->>'hypothesis_id' IN (
            SELECT hypothesis_id::text FROM v3_hypotheses
            WHERE owner_actor_id=:owner AND source_session_id=:sid)""",
            owner=owner,
            sid=sid,
        )
        await write(
            db,
            """DELETE FROM v3_hypotheses WHERE owner_actor_id=:owner
            AND source_session_id=:sid""",
            owner=owner,
            sid=sid,
        )
    sessions = await rows(
        db,
        """DELETE FROM v3_research_sessions WHERE owner_actor_id=:owner
        AND session_id=:sid RETURNING request_json""",
        owner=owner,
        sid=sid,
    )
    for row in sessions:
        for mid in row["request_json"].get("material_refs", []):
            removed = await rows(
                db,
                """DELETE FROM v3_user_materials WHERE owner_actor_id=:owner AND material_id=:id
                AND NOT EXISTS (SELECT FROM v3_research_sessions WHERE owner_actor_id=:owner
                    AND request_json->'material_refs' @> CAST(:ref AS jsonb))
                RETURNING material_id""",
                owner=owner,
                id=UUID(mid),
                ref=json.dumps([mid]),
            )
            if removed:
                await _clear_receipts(db, owner, UUID(mid))
    await write(
        db,
        """UPDATE v3_deletion_tombstones SET purge_status='purged',purged_at=now(),
        purge_attempts=purge_attempts+1 WHERE owner_actor_id=:owner AND resource_kind='session'
        AND resource_id=:sid""",
        owner=owner,
        sid=sid,
    )


async def _clear_receipts(db: AsyncConnection, owner: str, mid: UUID) -> None:
    await write(
        db,
        """DELETE FROM v3_outbox_messages WHERE owner_actor_id=:owner
        AND task_name='mutation.receipt' AND payload_json->'result'->>'material_id'=:id""",
        owner=owner,
        id=str(mid),
    )


class DeletionPreview(v.SessionDeletionPreviewV3):
    """The HTTP adapter transmits only the count in a header when history is disabled."""

    linked_count: int = Field(exclude=True)


class AssetRepository:
    engine: AsyncEngine

    async def read_evidence(
        self, request: v.ResearchCallV3[v.EvidenceQueryV3]
    ) -> v.EvidenceDrilldownV3:
        sid = request.payload.session_id
        grants = await session_access(self.engine, request.principal, sid)
        async with self.engine.begin() as db:
            if request.payload.version is not None:
                from stock_assistant.modules.research.v3_pdf import evidence_appendix

                query = request.payload
                version = await one(
                    db,
                    """SELECT r.report_json,f.session_id AS modern,
                    EXISTS(SELECT 1 FROM v3_report_evidence b WHERE b.owner_actor_id=:o
                    AND b.session_id=:s AND b.version=:v AND b.evidence_id=:e) AS linked
                    FROM v3_report_versions r LEFT JOIN v3_finance_runs f USING(owner_actor_id,
                    session_id)
                    WHERE r.owner_actor_id=:o AND r.session_id=:s AND r.version=:v""",
                    o=request.principal.actor_id,
                    s=sid,
                    v=query.version,
                    e=query.evidence_id,
                )
                if not version["linked"] and (
                    version["modern"]
                    or query.evidence_id
                    not in evidence_appendix(
                        v.ReportVersionV3.model_validate(version["report_json"])
                    )
                ):
                    raise ApplicationError(ErrorCode.NOT_FOUND, "Evidence unavailable")
            row = await one(
                db,
                """SELECT locator_json,material_id,permissions_json FROM
                v3_session_evidence_bindings
                WHERE owner_actor_id=:owner AND session_id=:sid AND evidence_id=:eid""",
                owner=request.principal.actor_id,
                sid=sid,
                eid=request.payload.evidence_id,
            )
            locator = row["locator_json"]
            if row["material_id"]:
                require(grants, "material-reader")
                return v.EvidenceDrilldownV3.model_validate(locator)
            if request.payload.evidence_id.startswith("web:"):
                require(grants, "governed-web")
                if not grants.allow_governed_web or not grants.allow_external_model_export:
                    raise ApplicationError(ErrorCode.RIGHTS_BLOCKED, "WEB_DENIED")
                return v.EvidenceDrilldownV3.model_validate(locator)
            if request.payload.evidence_id.startswith("sec:"):
                from stock_assistant.platform.sources.sec_edgar import SecPolicy

                require(grants, "filings-disclosures")
                policy = SecPolicy()
                if not policy.enabled or row["permissions_json"].get("sec_rights") != policy.digest:
                    raise ApplicationError(ErrorCode.RIGHTS_BLOCKED, "SEC rights changed")
                return v.EvidenceDrilldownV3.model_validate(locator)
            if request.payload.evidence_id.startswith("bar:"):
                require(grants, "financials-market")
                return v.EvidenceDrilldownV3.model_validate(locator)
            if locator.get("document_key") == "behavior-pressure":
                require(grants, "financials-market")
                return v.EvidenceDrilldownV3.model_validate(locator)
            require(grants, "filings-disclosures")
            raw = (
                grants.allow_raw_disclosure_text
                and row["permissions_json"]["allow_raw_disclosure_text"]
            )
            evidence = v.EvidenceDrilldownV3.model_validate(locator)
            result = drilldown(
                evidence.evidence_id, evidence.as_of, allow_raw=raw and not evidence.redacted
            )
            result.revision_chain = evidence.revision_chain
            if "preview_refs" in row["permissions_json"]:
                project_preview(result, set(row["permissions_json"]["preview_refs"]))
            result.calculation_trace = evidence.calculation_trace
            return result

    async def storage(
        self, request: v.ResearchCallV3[v.V3Contract]
    ) -> v.StorageDeduplicationLedgerV3:
        async with self.engine.begin() as db:
            totals = await one(
                db,
                """WITH bindings AS (
                SELECT b.chunk_id FROM v3_session_evidence_bindings b JOIN v3_research_sessions s
                USING(owner_actor_id,session_id) WHERE owner_actor_id=:owner AND
                s.deleted_at IS NULL
                AND s.expires_at>now()
                AND NOT EXISTS (SELECT 1 FROM v3_deletion_tombstones t
                    WHERE t.owner_actor_id=s.owner_actor_id AND t.resource_id=s.session_id
                    AND t.resource_kind='session')), docs AS (
                SELECT * FROM v3_canonical_disclosures WHERE disclosure_id IN (
                  SELECT disclosure_id FROM v3_canonical_disclosure_chunks WHERE chunk_id IN
                    (SELECT chunk_id FROM bindings))), vectors AS (
                SELECT * FROM v3_canonical_vectors WHERE chunk_id IN (SELECT
                chunk_id FROM bindings))
                SELECT count(*) AS revisions, count(*)-count(DISTINCT
                    (source_id,document_key,revision_no,parser_version)) AS duplicates,
                    (SELECT count(*) FROM vectors) AS vectors,
                    (SELECT count(*)-count(DISTINCT (chunk_id,encoder_version))
                    FROM vectors) AS copies,
                    (SELECT count(*) FROM bindings) AS bindings,
                    (SELECT count(*) FROM v3_deletion_tombstones WHERE owner_actor_id=:owner
                        AND purge_status<>'purged') AS pending,
                    (coalesce(sum(logical_bytes),0)+(SELECT coalesce(sum(a.logical_bytes),0)
                    FROM v3_analysis_snapshots a JOIN v3_research_sessions s
                    USING(owner_actor_id, session_id)
                    WHERE a.owner_actor_id=:owner AND s.deleted_at IS NULL AND
                    s.expires_at>now()))::bigint AS size FROM docs""",
                owner=request.principal.actor_id,
            )
            return v.StorageDeduplicationLedgerV3(
                schema_version="3.0",
                canonical_disclosure_revisions=totals["revisions"],
                duplicate_canonical_copies=totals["duplicates"],
                canonical_vectors=totals["vectors"],
                duplicate_same_encoder_vectors=totals["copies"],
                active_session_bindings=totals["bindings"],
                pending_purge_items=totals["pending"],
                logical_bytes=totals["size"],
            )

    async def deletion_preview(
        self, request: v.ResearchCallV3[v.SessionQueryV3]
    ) -> v.SessionDeletionPreviewV3:
        sid = request.payload.session_id
        owner = request.principal.actor_id
        grants = (await current(self.engine, request.principal)).permissions
        async with self.engine.begin() as db:
            await one(
                db,
                """SELECT 1 FROM v3_research_sessions s WHERE owner_actor_id=:owner
                AND session_id=:sid AND deleted_at IS NULL AND expires_at>now()
                AND NOT EXISTS (SELECT 1 FROM v3_deletion_tombstones t
                    WHERE t.owner_actor_id=s.owner_actor_id AND t.resource_id=s.session_id
                    AND t.resource_kind='session')""",
                owner=owner,
                sid=sid,
            )
            ids = await rows(
                db,
                f"""SELECT h.hypothesis_id FROM v3_hypotheses h
              WHERE h.owner_actor_id=:owner AND h.linked_session_id=:sid
              AND {VISIBLE_HYPOTHESIS} ORDER BY h.hypothesis_id""",  # noqa: S608 - fixed visibility predicate
                owner=owner,
                sid=sid,
            )
            cards = []
            if "history-hypotheses" in grants.enabled_plugin_ids:
                from stock_assistant.platform.db.v3_history import read_card

                cards = [await read_card(db, owner, x["hypothesis_id"]) for x in ids]
            return DeletionPreview(
                schema_version="3.0", session_id=sid, linked_hypotheses=cards, linked_count=len(ids)
            )

    async def tombstone(
        self, request: v.ResearchCallV3[v.SessionDeleteQueryV3]
    ) -> v.SessionDeleteResultV3:
        sid = request.payload.session_id
        delete = request.payload.delete_hypotheses
        owner = request.principal.actor_id
        async with self.engine.begin() as db:
            if old := await replay(db, request, v.SessionDeleteResultV3):
                return old
            await one(
                db,
                """SELECT 1 FROM v3_research_sessions WHERE owner_actor_id=:owner
                AND session_id=:sid AND deleted_at IS NULL FOR UPDATE""",
                owner=owner,
                sid=sid,
            )
            row = await one(
                db,
                """INSERT INTO v3_deletion_tombstones
                (owner_actor_id,resource_kind,resource_id,delete_hypotheses)
                VALUES(:owner,'session',:sid,:remove) RETURNING deleted_at""",
                owner=owner,
                sid=sid,
                remove=delete,
            )
            ids = [
                h["hypothesis_id"]
                for h in await rows(
                    db,
                    """SELECT hypothesis_id FROM v3_hypotheses
                WHERE owner_actor_id=:owner AND linked_session_id=:sid""",
                    owner=owner,
                    sid=sid,
                )
            ]
            await _purge(db, owner, sid, delete)
            return await receipt(
                db,
                request,
                v.SessionDeleteResultV3(
                    schema_version="3.0",
                    session_id=sid,
                    deleted_at=row["deleted_at"],
                    deleted_hypothesis_ids=ids if delete else [],
                    retained_hypothesis_ids=[] if delete else ids,
                    pending_purge_items=0,
                ),
            )

    async def purge_expired_assets(self) -> int:
        async with self.engine.begin() as db:
            await write(
                db,
                """INSERT INTO v3_deletion_tombstones(owner_actor_id,resource_kind,resource_id)
                SELECT owner_actor_id,'session',session_id FROM v3_research_sessions
                WHERE expires_at<=now() OR deleted_at IS NOT NULL ON CONFLICT DO NOTHING""",
            )
            # Recheck even completed tombstones: a restored snapshot can contain purged objects.
            pending = await rows(
                db,
                """SELECT t.* FROM v3_deletion_tombstones t
                WHERE resource_kind='session' AND (purge_status<>'purged' OR EXISTS (
                SELECT 1 FROM v3_research_sessions s WHERE s.owner_actor_id=t.owner_actor_id
                AND s.session_id=t.resource_id) OR (t.delete_hypotheses AND EXISTS (
                    SELECT 1 FROM v3_hypotheses h WHERE h.owner_actor_id=t.owner_actor_id
                    AND h.source_session_id=t.resource_id))) ORDER BY t.resource_id FOR UPDATE""",
            )
            for row in pending:
                await _purge(
                    db, row["owner_actor_id"], row["resource_id"], row["delete_hypotheses"]
                )
            removed = await rows(
                db,
                """DELETE FROM v3_user_materials WHERE expires_at<=now()
                OR deleted_at IS NOT NULL RETURNING material_id,owner_actor_id""",
            )
            for material in removed:
                await _clear_receipts(db, material["owner_actor_id"], material["material_id"])
            # A separate direct deletion can postdate the restored session snapshot.
            restored = await rows(
                db,
                """DELETE FROM v3_hypotheses h USING v3_deletion_tombstones t
                WHERE t.resource_kind='hypothesis' AND t.owner_actor_id=h.owner_actor_id
                AND t.resource_id=h.hypothesis_id RETURNING h.hypothesis_id""",
            )
            await write(
                db,
                """DELETE FROM v3_outbox_messages m USING v3_deletion_tombstones t
                WHERE t.resource_kind='hypothesis' AND m.owner_actor_id=t.owner_actor_id
                AND m.task_name='mutation.receipt'
                AND m.payload_json->'result'->>'hypothesis_id'=t.resource_id::text""",
            )
            await write(
                db,
                """UPDATE v3_deletion_tombstones SET purge_status='purged',purged_at=now(),
                purge_attempts=purge_attempts+1 WHERE resource_kind='hypothesis'
                AND purge_status<>'purged'""",
            )
            transcripts = await rows(
                db,
                """DELETE FROM v3_outbox_messages
                WHERE task_name='mutation.receipt'
                AND payload_json->>'class'='TranscriptionResultV3'
                AND created_at<=now()-interval '168 hours' RETURNING message_id""",
            )
            await v3_eod.purge_orphans(db)
            return len(pending) + len(removed) + len(restored) + len(transcripts)

    async def replay_tombstones(self) -> int:
        return await self.purge_expired_assets()


async def reconcile_tombstones(engine: AsyncEngine) -> int:
    """Synchronous readiness barrier, including already purged rows restored from old backups."""
    repository = AssetRepository()
    repository.engine = engine
    return await repository.replay_tombstones()
