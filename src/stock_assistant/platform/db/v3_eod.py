"""Per-revision US trading days shared by acquisition and immutable report playback."""

import base64
import json
import zlib
from datetime import datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from stock_assistant.contracts import research_v3 as v
from stock_assistant.contracts.finance_v3 import PriceBarV3
from stock_assistant.modules.research.finance_math import key
from stock_assistant.platform.db.v3_transactions import Lease, rows, write
from stock_assistant.platform.sources import us_eod_market as eod


def pack_trace(payload: str) -> str:
    """Compress repeated full leaf metadata only at the database boundary."""
    compressed = zlib.compress(payload.encode(), level=1)
    return json.dumps({"eod_trace_zlib_v1": base64.b64encode(compressed).decode("ascii")})


def unpack_page(payload: dict[str, object]) -> dict[str, object]:
    if "eod_trace_zlib_v1" not in payload:
        return payload
    encoded = payload["eod_trace_zlib_v1"]
    if not isinstance(encoded, str):
        raise ValueError("invalid EOD trace")
    stream = zlib.decompressobj()
    raw = stream.decompress(base64.b64decode(encoded, validate=True), 1_000_000)
    if not stream.eof or stream.unused_data or len(raw) >= 1_000_000:
        raise ValueError("invalid EOD trace size")
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get("view") != "trace":
        raise ValueError("invalid EOD trace payload")
    return data


def subject_for(request: v.ResearchRequestCreateV3, grants: v.V3PermissionSet) -> str:
    if (
        not request.subjects
        or not request.subjects[0].ref.startswith(("XNAS:", "XNYS:"))
        or "financials-market" not in grants.enabled_plugin_ids
        or request.source_policy in {"official_disclosures_only", "attachments_only"}
        or (
            request.source_policy == "custom"
            and not {eod.SOURCE_ID, "financials-market", "sec-edgar"}.intersection(
                request.allowed_sources
            )
        )
        or not eod.us_eod_enabled()
    ):
        return ""
    return request.subjects[0].ref


def chunk_id(ref: str, rights: str) -> UUID:
    return UUID(key(eod.PARSER, rights, ref))


async def store(
    db: AsyncConnection, subject: str, bars: list[PriceBarV3], rights: str
) -> list[str]:
    """A correction gets a new coordinate. Unchanged days cost no new chunks."""
    items = [
        dict(
            cid=str(chunk_id(bar.evidence_ids[0], rights)),
            day=bar.day.isoformat(),
            stamp=bar.known_at.isoformat(),
            bar=bar.model_dump(mode="json"),
        )
        for bar in bars
    ]
    # Serialize reuse against expiry until the same transaction seals the run.
    await write(db, "SELECT pg_advisory_xact_lock(hashtextextended('us-eod-market',0))")
    await write(
        db,
        """WITH days AS (
            SELECT * FROM jsonb_to_recordset(CAST(:items AS jsonb))
            x(cid uuid, day date, stamp timestamptz, bar jsonb)
        ), inserted AS (
            INSERT INTO v3_canonical_disclosures
            (disclosure_id,source_id,document_key,revision_no,parser_version,disclosed_at,known_at,
             period_start,period_end,object_ref,rights_ref,logical_bytes)
            SELECT cid,:src,cid::text,1,:parser,stamp,stamp,day,day,:subject,:rights,
                   octet_length(bar::text)
            FROM days ORDER BY day ON CONFLICT DO NOTHING RETURNING disclosure_id
        )
        INSERT INTO v3_canonical_disclosure_chunks
        (chunk_id,disclosure_id,chunk_no,location_json,text_content)
        SELECT cid,cid,0,jsonb_build_object('bar',bar,'retained_at',now()),''
        FROM days JOIN inserted ON disclosure_id=cid""",
        items=json.dumps(items),
        src=eod.SOURCE_ID,
        parser=eod.PARSER,
        subject=subject,
        rights=rights,
    )
    return [str(item["cid"]) for item in items]


async def purge_orphans(db: AsyncConnection) -> None:
    """Expire only unreferenced public cache entries, measured from capture, not trade date."""
    await write(db, "SELECT pg_advisory_xact_lock(hashtextextended('us-eod-market',0))")
    await write(
        db,
        """DELETE FROM v3_canonical_disclosures d USING v3_canonical_disclosure_chunks c
        WHERE d.disclosure_id=c.disclosure_id AND d.source_id=:src
        AND CAST(c.location_json->>'retained_at' AS timestamptz)<=now()-interval '30 days'
        AND NOT EXISTS (SELECT FROM v3_session_evidence_bindings b WHERE b.chunk_id=c.chunk_id)
        AND NOT EXISTS (SELECT FROM v3_finance_runs r WHERE
            r.acquired_refs_json ? CAST(c.chunk_id AS text))""",
        src=eod.SOURCE_ID,
    )


async def sealed(db: AsyncConnection, lease: Lease, at: datetime) -> list[PriceBarV3]:
    subject = subject_for(lease.session.request, lease.principal.permissions)
    if not subject:
        return []
    records = await rows(
        db,
        """SELECT c.location_json->'bar' AS location_json FROM v3_finance_runs r
        CROSS JOIN LATERAL jsonb_array_elements_text(r.acquired_refs_json) a(id)
        JOIN v3_canonical_disclosure_chunks c ON c.chunk_id=CAST(a.id AS uuid)
        JOIN v3_canonical_disclosures d USING(disclosure_id)
        WHERE r.owner_actor_id=:o AND r.session_id=:s AND r.phase='frozen'
        AND d.source_id=:src AND d.object_ref=:subject AND d.rights_ref=:rights
        AND d.known_at<=:at AND d.disclosed_at<=:at ORDER BY d.period_end""",
        o=lease.principal.actor_id,
        s=lease.session.session_id,
        src=eod.SOURCE_ID,
        subject=subject,
        at=at,
        rights=eod.rights_ref(),
    )
    return [PriceBarV3.model_validate(row["location_json"]) for row in records]
