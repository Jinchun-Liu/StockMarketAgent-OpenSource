"""Acquire outside transactions, fence once, then replay only frozen SEC coordinates."""

import asyncio
import json
import os
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import datetime
from typing import Any
from uuid import UUID

import httpx
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from stock_assistant.common.time import utc_now
from stock_assistant.contracts import research_v3 as v
from stock_assistant.modules.research.finance_math import Fact, key
from stock_assistant.platform.db.v3_access import session_access
from stock_assistant.platform.db.v3_finance import check_binding
from stock_assistant.platform.db.v3_transactions import Lease, fence, one, rows, write
from stock_assistant.platform.llm.v3_web import Citation, permitted, rights_ref
from stock_assistant.platform.sources.sec_edgar import (
    FACTS,
    PARSER,
    SecEdgar,
    SecPolicy,
    resolve_issuer,
)


async def _visible_chunks(
    db: AsyncConnection, subjects: list[str], at: datetime, rights: str
) -> dict[str, list[str]]:
    if not subjects:
        return {}
    data = await rows(
        db,
        """
        SELECT c.location_json->>'subject_ref' AS subject,
               jsonb_agg(c.chunk_id ORDER BY c.chunk_id) AS refs
        FROM v3_canonical_disclosure_chunks c JOIN v3_canonical_disclosures d USING(disclosure_id)
        WHERE d.source_id='sec-edgar' AND d.rights_ref=:rights AND d.disclosed_at<=:at
        AND d.known_at<=:at AND c.location_json->>'end'<=:day
        AND c.location_json->>'subject_ref'=ANY(CAST(:subjects AS text[]))
        GROUP BY 1""",
        subjects=subjects,
        at=at,
        day=at.date().isoformat(),
        rights=rights,
    )
    return {row["subject"]: row["refs"] for row in data}


async def _uncovered(
    db: AsyncConnection, subjects: list[str], at: datetime, rights: str
) -> list[str]:
    """An old canonical slice proves availability only through its last filing.

    If the cutoff moves past that point, collect() can reuse the issuer's current
    SEC submissions and facts cache, including rows missing from legacy slices.
    """
    if not subjects:
        return []
    data = await rows(
        db,
        """SELECT c.location_json->>'subject_ref' AS subject
        FROM v3_canonical_disclosure_chunks c JOIN v3_canonical_disclosures d USING(disclosure_id)
        WHERE d.source_id='sec-edgar' AND d.rights_ref=:rights AND d.parser_version=:parser
        AND c.location_json->>'subject_ref'=ANY(CAST(:subjects AS text[]))
        GROUP BY 1 HAVING max(d.disclosed_at)>=:at
        AND min(greatest(d.disclosed_at,d.known_at))<=:at""",
        subjects=subjects,
        at=at,
        rights=rights,
        parser=PARSER,
    )
    covered = {row["subject"] for row in data}
    return [s for s in subjects if s not in covered]


async def start_finance(
    db: AsyncConnection,
    call: v.ResearchCallV3[Any],
    sid: UUID,
    body: v.ResearchRequestCreateV3,
    at: datetime,
    root: bool,
    live: bool,
) -> None:
    owner = call.principal.actor_id
    if call.lab_binding_id:
        await check_binding(db, owner, call.lab_binding_id, body)
    subjects = [s.ref for s in body.subjects if s.ref.startswith(("XNAS:", "XNYS:"))]
    allowed = body.source_policy != "attachments_only" and (
        body.source_policy != "custom"
        or bool({"sec-edgar", "filings-disclosures"}.intersection(body.allowed_sources))
    )
    if not allowed or "filings-disclosures" not in call.principal.permissions.enabled_plugin_ids:
        subjects = []
    fixed = not root or body.as_of is not None
    web = (
        not fixed
        and live
        and permitted("live_astra", body, call.principal.permissions)
        and bool(rights_ref())
    )
    policy = SecPolicy()
    cached = (
        await _visible_chunks(db, subjects, at, policy.digest) if fixed and policy.enabled else {}
    )
    can_collect = policy.enabled and bool(os.getenv("SEC_EDGAR_USER_AGENT", "").strip())
    missing = (
        await _uncovered(db, subjects, at, policy.digest) if fixed and can_collect else subjects
    )
    collecting = web or bool(can_collect and missing)
    await write(
        db,
        """INSERT INTO v3_finance_runs(owner_actor_id,session_id,phase,requested_at,
        frozen_at,lab_binding_id,source_plan_json,acquired_refs_json,draft_revision,search_calls)
        VALUES(:o,:s,:phase,now(),:at,:b,CAST(:j AS jsonb),CAST(:refs AS jsonb),'3.1',0)""",
        refs=json.dumps([ref for group in cached.values() for ref in group]),
        o=owner,
        s=sid,
        phase="collecting" if collecting else "frozen",
        at=None if collecting else at,
        b=call.lab_binding_id,
        j=json.dumps(
            {
                "sec": subjects,
                "web": web,
                "lab": bool(call.lab_binding_id),
                "fixed": fixed,
                "missing": missing,
            }
        ),
    )


async def _store(db: AsyncConnection, facts: list[Fact], rights: str) -> None:
    if not facts:
        return
    docs: dict[str, dict[str, Any]] = {}
    chunks = []
    for fact, raw in zip(facts, FACTS.dump_python(facts, mode="json"), strict=True):
        doc = docs.setdefault(
            fact.document_key,
            dict(
                id=key(PARSER, fact.document_key),
                doc=fact.document_key,
                at=fact.disclosed_at,
                known=fact.known_at,
                start=fact.start or fact.end,
                end=fact.end,
                url=fact.url,
                size=0,
            ),
        )
        doc["start"] = min(doc["start"], fact.start or fact.end)
        doc["end"] = max(doc["end"], fact.end)
        doc["size"] += len(json.dumps(raw).encode())
        chunks.append(dict(id=fact.chunk_id, doc=doc["id"], location=raw))
    await write(
        db,
        """INSERT INTO v3_canonical_disclosures
        (disclosure_id,source_id,document_key,revision_no,parser_version,disclosed_at,known_at,
        period_start,period_end,object_ref,rights_ref,logical_bytes)
        SELECT id,'sec-edgar',doc,1,:p,at,known,first_day,last_day,url,:r,size
        FROM jsonb_to_recordset(CAST(:j AS jsonb)) AS x(id uuid,doc text,at timestamptz,
        known timestamptz, first_day date, last_day date, url text, size bigint) ON CONFLICT DO
        NOTHING""",
        p=PARSER,
        r=rights,
        j=json.dumps(
            [dict(d, first_day=d["start"], last_day=d["end"]) for d in docs.values()], default=str
        ),
    )
    await write(
        db,
        """INSERT INTO v3_canonical_disclosure_chunks
        (chunk_id,disclosure_id,chunk_no,location_json,text_content)
        SELECT id,doc,coalesce((SELECT max(chunk_no)+1 FROM v3_canonical_disclosure_chunks
        WHERE disclosure_id=x.doc),0)+row_number() OVER(PARTITION BY doc ORDER BY id)-1,location,''
        FROM jsonb_to_recordset(CAST(:j AS jsonb)) AS x(id uuid,doc uuid,location jsonb)
        ON CONFLICT(chunk_id) DO NOTHING""",
        j=json.dumps(chunks, default=str),
    )


async def sealed(db: AsyncConnection, owner: str, sid: UUID, at: datetime) -> list[Fact]:
    data = await rows(
        db,
        """SELECT c.location_json FROM v3_finance_runs r
        CROSS JOIN LATERAL jsonb_array_elements_text(r.acquired_refs_json) AS a(id)
        JOIN v3_canonical_disclosure_chunks c ON c.chunk_id=CAST(a.id AS uuid)
        JOIN v3_canonical_disclosures d USING(disclosure_id)
        WHERE r.owner_actor_id=:o AND r.session_id=:s AND d.source_id='sec-edgar'
        AND d.known_at<=:at AND d.disclosed_at<=:at AND d.rights_ref=:rights""",
        o=owner,
        s=sid,
        at=at,
        rights=SecPolicy().digest,
    )
    return [
        f
        for f in FACTS.validate_python([r["location_json"] for r in data])
        if max(f.known_at, f.disclosed_at or f.known_at) <= at and f.end <= at.date()
    ]


Search = Callable[[list[Fact]], Awaitable[list[Citation]]]


async def freeze(
    engine: AsyncEngine, lease: Lease, search: Search | None = None, seconds: float = 35
) -> tuple[Lease, list[Fact], list[str], list[v.EvidenceDrilldownV3]]:
    session = lease.session
    sid = session.session_id
    owner = lease.principal.actor_id
    async with engine.connect() as db:
        runs = await rows(
            db,
            """SELECT * FROM v3_finance_runs WHERE owner_actor_id=:o AND session_id=:s""",
            o=owner,
            s=sid,
        )
    if not runs:
        return lease, [], [], []
    plan = runs[0]["source_plan_json"]
    added = [
        s.ref
        for s in session.request.subjects
        if s.ref.startswith(("XNAS:", "XNYS:")) and s.ref not in plan["sec"]
    ]
    if (
        not session.latest_report_version
        or session.request.source_policy == "attachments_only"
        or (
            session.request.source_policy == "custom"
            and not {"sec-edgar", "filings-disclosures"}.intersection(
                session.request.allowed_sources
            )
        )
    ):
        added = []
    if not added and not plan["sec"] and not plan.get("web"):
        return lease, [], [], []
    run = runs[0]
    grants = await session_access(engine, lease.principal, sid)
    client = SecEdgar(engine)
    sec_allowed = "filings-disclosures" in grants.enabled_plugin_ids and client.descriptor.enabled
    subjects = [*plan["sec"], *added]
    fixed = bool(added) or plan.get("fixed", session.request.as_of is not None)
    cutoff = session.as_of if fixed else utc_now()
    gaps: list[str] = []
    web: list[Citation] = []
    rights = (
        rights_ref()
        if plan.get("web") and not plan.get("fixed") and not session.request.as_of
        else ""
    )
    facts: list[Fact] = []
    if run["phase"] == "collecting" or added:
        missing = plan.get("missing", subjects)
        if added:
            # Only append the newly confirmed peers. Keep the original evidence set immutable.
            async with engine.connect() as db:
                missing = await _uncovered(db, added, cutoff, client.rights)
        if (
            missing
            and sec_allowed
            and seconds > 0
            and os.getenv("SEC_EDGAR_USER_AGENT", "").strip()
        ):
            try:
                async with asyncio.timeout(min(35, seconds)):
                    extra = await client.directory(cutoff)
                    for subject in missing:
                        issuer = resolve_issuer(subject, cutoff, extra)
                        if issuer:
                            acquired = await client.collect(issuer)
                            # Store the complete authorized response. Only the session's
                            # frozen references are restricted to its historical cutoff.
                            facts.extend(f for f in acquired if f.subject_ref == subject)
            except (ValueError, KeyError, TypeError, httpx.HTTPError, TimeoutError):
                # Keep completed issuers. Missing subjects get explicit gaps below.
                pass
        if (
            not fixed
            and rights
            and search
            and not run["search_calls"]
            and permitted(session.model_mode, session.request, grants)
        ):
            # Reserve the full provider-side cap before leaving the transaction.
            # A lost response or crashed worker cannot cause another search on retry.
            async with engine.begin() as db:
                await fence(db, lease)
                await one(
                    db,
                    """UPDATE v3_finance_runs SET search_calls=2 WHERE owner_actor_id=:o
                    AND session_id=:s AND phase='collecting' AND search_calls=0 RETURNING
                    session_id""",
                    o=owner,
                    s=sid,
                )
            web = await search(facts)
        grants = await session_access(engine, lease.principal, sid)
        if not permitted(session.model_mode, session.request, grants) or rights != rights_ref():
            web = []
        async with engine.begin() as db:
            await fence(db, lease)
            for item in web:
                await write(
                    db,
                    """INSERT INTO v3_web_citations(owner_actor_id, session_id, citation_id,
                    title, url, retrieved_at, known_at, rights_ref,
                    provider_call_ref, annotation_no)
                    VALUES(:o,:s,:id,:title,:url,now(),now(),:rights,:call,:n)""",
                    o=owner,
                    s=sid,
                    id=item.id,
                    title=item.title,
                    url=item.url,
                    rights=rights,
                    call=item.call,
                    n=item.number,
                )
            sec_allowed = sec_allowed and "filings-disclosures" in grants.enabled_plugin_ids
            if not sec_allowed:
                facts = []
            if facts:
                await write(db, "SELECT pg_advisory_xact_lock(hashtextextended('sec-canonical',0))")
                await _store(db, facts, client.rights)
            refs = [str(f.chunk_id) for f in facts]
            if fixed:
                visible = (
                    await _visible_chunks(db, added or subjects, cutoff, client.rights)
                    if sec_allowed
                    else {}
                )
                refs = [ref for group in visible.values() for ref in group]
            if added:
                plan["sec"] = subjects
                await write(
                    db,
                    """UPDATE v3_finance_runs SET source_plan_json=CAST(:plan AS jsonb),
                    acquired_refs_json=acquired_refs_json || CAST(:refs AS jsonb)
                    WHERE owner_actor_id=:o AND session_id=:s AND phase='frozen'""",
                    o=owner,
                    s=sid,
                    plan=json.dumps(plan),
                    refs=json.dumps(refs),
                )
            else:
                frozen = await one(
                    db,
                    """UPDATE v3_finance_runs SET phase='frozen',
                    frozen_at=COALESCE(CAST(:fixed_at AS timestamptz),clock_timestamp()),
                    acquired_refs_json=CAST(:refs AS jsonb)
                    WHERE owner_actor_id=:o AND session_id=:s
                    AND phase='collecting' AND NOT EXISTS (SELECT 1 FROM v3_report_versions WHERE
                    session_id=:s)
                    RETURNING frozen_at""",
                    o=owner,
                    s=sid,
                    fixed_at=cutoff if fixed else None,
                    refs=json.dumps(refs),
                )
                at = frozen["frozen_at"]
                await write(
                    db,
                    "UPDATE v3_research_sessions SET as_of=:at "
                    "WHERE owner_actor_id=:o AND session_id=:s",
                    o=owner,
                    s=sid,
                    at=at,
                )
                lease = replace(lease, session=session.model_copy(update={"as_of": at}))
    async with engine.connect() as db:
        at = lease.session.as_of
        facts = await sealed(db, owner, sid, at) if sec_allowed else []
        citations = []
        if rights and permitted(session.model_mode, session.request, grants):
            for row in await rows(
                db,
                """SELECT * FROM v3_web_citations WHERE owner_actor_id=:o AND session_id=:s
                AND rights_ref=:r AND greatest(retrieved_at, known_at)<=:at ORDER BY
                annotation_no""",
                o=owner,
                s=sid,
                r=rights,
                at=at,
            ):
                citations.append(
                    v.EvidenceDrilldownV3(
                        schema_version="3.0",
                        evidence_id="web:" + row["citation_id"].hex,
                        document_key="governed-web",
                        document_version=str(row["citation_id"]),
                        section_path=[row["url"], row["retrieved_at"].isoformat()],
                        excerpt=row["title"],
                        as_of=at,
                        redacted=False,
                        revision_chain=[],
                    )
                )
            if not citations and not session.request.as_of:
                gaps.append("未取得可核验的公开网页引用。")
    gaps.extend(
        f"source_unavailable {s}" for s in subjects if not any(f.subject_ref == s for f in facts)
    )
    return lease, facts, gaps, citations
