"""Owner-scoped Data Lab mappings, frozen analysis reads and calibration."""

import asyncio
import base64
import hmac
import time
from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from stock_assistant.common.errors import ApplicationError, ErrorCode
from stock_assistant.common.time import utc_now
from stock_assistant.contracts import finance_v3 as f
from stock_assistant.contracts import research_v3 as v
from stock_assistant.modules.research import finance_lab, finance_pages
from stock_assistant.platform.db import v3_eod
from stock_assistant.platform.db.v3_access import current, missing, require, session_access
from stock_assistant.platform.db.v3_transactions import (
    VISIBLE_HYPOTHESIS,
    one,
    receipt,
    replay,
    rows,
    write,
)


class PreviewReceipt(v.V3Contract):
    binding_id: UUID | None
    as_of: datetime


async def check_binding(
    db: AsyncConnection, owner: str, binding: UUID, body: v.ResearchRequestCreateV3
) -> bool:
    """Validate scope and report whether the primary subject has user-supplied bars."""
    row = await one(
        db,
        """SELECT b.material_id,b.created_at,b.mapping_json FROM v3_lab_bindings b
        JOIN v3_user_materials m USING(owner_actor_id,material_id)
        WHERE b.owner_actor_id=:o AND b.binding_id=:b AND b.parser_version='lab.v1'
        AND b.expires_at>now() AND m.deleted_at IS NULL AND m.expires_at>now() FOR SHARE""",
        o=owner,
        b=binding,
    )
    subject = row["mapping_json"].get("subject_ref")
    if (
        row["material_id"] not in body.material_refs
        or body.source_policy == "official_disclosures_only"
        or (body.as_of and row["created_at"] > body.as_of)
        or (subject and subject not in {s.ref for s in body.subjects})
    ):
        raise ApplicationError(ErrorCode.UNPROCESSABLE, "LAB_BINDING_SCOPE")
    return bool(
        body.subjects
        and subject == body.subjects[0].ref
        and any(column["role"] == "close" for column in row["mapping_json"]["columns"])
    )


def _cursor(secret: str, scope: str, index: int, expires: int) -> str:
    body = f"{index}:{expires}".encode()
    mac = hmac.digest(secret.encode(), scope.encode() + body, "sha256")
    return base64.urlsafe_b64encode(body + b":" + mac).decode().rstrip("=")


def _index(cursor: str | None, secret: str, scope: str) -> int:
    if not cursor:
        return 0
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        n, expiry, _ = raw.split(b":", 2)
        index, expires = int(n), int(expiry)
        if (
            0 < index <= 2147483647
            and expires > time.time()
            and hmac.compare_digest(cursor, _cursor(secret, scope, index, expires))
        ):
            return index
    except (ValueError, OverflowError):
        pass
    raise ApplicationError(ErrorCode.VALIDATION_ERROR, "INVALID_CURSOR")


class Finance:
    engine: AsyncEngine

    async def analysis_preview(
        self, request: v.ResearchCallV3[f.PreviewQueryV3]
    ) -> f.AnalysisPageV3:
        actor = await current(self.engine, request.principal)
        require(actor.permissions, "material-reader")
        q = request.payload
        async with self.engine.begin() as db:
            material = await one(
                db,
                """SELECT parse_result_json,expires_at FROM v3_user_materials
                WHERE owner_actor_id=:o AND material_id=:m AND deleted_at IS NULL AND
                expires_at>now() FOR SHARE""",
                o=actor.actor_id,
                m=q.material_id,
            )
            prior = await replay(db, request, PreviewReceipt)
            stamp = prior or PreviewReceipt(
                schema_version="3.0",
                binding_id=uuid4() if q.body.mode == "confirm" else None,
                as_of=utc_now(),
            )
            if prior and stamp.binding_id:
                await one(
                    db,
                    """SELECT 1 FROM v3_lab_bindings WHERE owner_actor_id=:o AND material_id=:m
                    AND binding_id=:b AND expires_at>now()""",
                    o=actor.actor_id,
                    m=q.material_id,
                    b=stamp.binding_id,
                )
            parsed = material["parse_result_json"]
            result = await asyncio.to_thread(
                finance_lab.analyze,
                v.UserMaterialV3.model_validate(parsed["material"]),
                parsed["text"],
                q.body,
                stamp.as_of,
                stamp.binding_id,
                {},
            )
            if not prior:
                if stamp.binding_id:
                    await write(
                        db,
                        """INSERT INTO v3_lab_bindings
                        (owner_actor_id, binding_id, material_id, parser_version, mapping_json,
                        created_at, expires_at)
                        VALUES(:o,:b,:m,:p,CAST(:j AS jsonb),:at,:end)""",
                        o=actor.actor_id,
                        b=stamp.binding_id,
                        m=q.material_id,
                        p=q.parser_version,
                        j=q.body.model_dump_json(),
                        at=stamp.as_of,
                        end=material["expires_at"],
                    )
                await receipt(db, request, stamp)
            return result[0]

    async def calibration(self, request: v.ResearchCallV3[v.HypothesisQueryV3]) -> f.AnalysisPageV3:
        actor = await current(self.engine, request.principal)
        require(actor.permissions, "history-hypotheses")
        q = request.payload
        at = utc_now()
        async with self.engine.connect() as db:
            data = await rows(
                db,
                f"""SELECT h.hypothesis_id,h.prior_probability,h.scheduled_at,
                r.review_id,r.review_json->>'ruling' AS ruling
                FROM v3_hypotheses h LEFT JOIN v3_report_versions v
                ON v.owner_actor_id=h.owner_actor_id AND v.session_id=h.linked_session_id
                AND v.version=h.source_report_version
                LEFT JOIN LATERAL (SELECT review_id,review_json FROM v3_hypothesis_reviews
                    WHERE owner_actor_id=h.owner_actor_id AND hypothesis_id=h.hypothesis_id AND
                    reviewed_at<=:at
                    ORDER BY reviewed_at DESC,review_id DESC LIMIT 1) r ON true
                WHERE h.owner_actor_id=:o AND {VISIBLE_HYPOTHESIS} AND h.established_at<=:at
                AND (CAST(:view AS text) IS NULL OR h.status=:view) AND
                COALESCE(v.report_json->>'data_authenticity', CASE
                    WHEN EXISTS (SELECT FROM unnest(h.evidence_ids || h.ruling_sources) AS src
                        WHERE src ~ '^(sec:|web:|mat:|bar:|market:|behavior:|behavior-pressure)'
                        OR src ~ '^(sec-edgar|governed-web|user-material)')
                    THEN 'dev_only_unverified'
                    WHEN EXISTS (SELECT FROM unnest(h.evidence_ids || h.ruling_sources) AS src
                        WHERE src ~ '^(demo-|synthetic|scenario:|replay:|annual)'
                        OR src ~ '^(yc|hj|dh)[0-9]')
                    THEN 'synthetic_demo'
                    END)=:cohort
                ORDER BY h.hypothesis_id""",  # noqa: S608 - constant visibility predicate
                o=actor.actor_id,
                at=at,
                view=q.view,
                cohort=q.cohort,
            )
        samples = []
        for row in data:
            due = not row["scheduled_at"] or row["scheduled_at"] <= at
            y = {"satisfied": 1, "unsatisfied": 0}.get(row["ruling"]) if due else None
            samples.append(
                (row["prior_probability"], y, f"{row['hypothesis_id']}/{row['review_id']}")
            )
        return finance_pages.calibration(at, q.cohort, samples)

    async def analyses(self, request: v.ResearchCallV3[f.AnalysisQueryV3]) -> f.AnalysisPageV3:
        q = request.payload
        grants = await session_access(self.engine, request.principal, q.session_id)
        require(grants, "report-delivery")
        args = dict(
            o=request.principal.actor_id,
            s=q.session_id,
            v=q.version,
            view=q.view,
            w=q.normalized_window(),
            r=q.ref or "",
        )
        async with self.engine.connect() as db:
            head = await one(
                db,
                """SELECT v.as_of,v.report_json->>'data_authenticity' AS authenticity,
                a.rights_json,fr.session_id AS modern,
                (SELECT max(updated_at) FROM v3_research_templates WHERE owner_actor_id=:o AND
                name='@permissions') AS generation
                FROM v3_report_versions v LEFT JOIN v3_finance_runs fr USING(owner_actor_id,
                session_id)
                LEFT JOIN v3_analysis_snapshots a ON a.owner_actor_id=v.owner_actor_id AND
                a.session_id=v.session_id
                AND a.version=v.version AND a.view=:view AND a.window_key=:w AND a.ref_key=:r AND
                a.page_no=0
                WHERE v.owner_actor_id=:o AND v.session_id=:s AND v.version=:v""",
                **args,
            )
            if not head["rights_json"]:
                if head["modern"] or q.cursor:
                    raise missing()
                return finance_pages.page(
                    q.view,
                    head["as_of"],
                    head["authenticity"],
                    sid=q.session_id,
                    version=q.version,
                    status="unavailable",
                    gaps=["legacy_snapshot_absent"],
                    calculation_id=q.ref,
                    formula="legacy_snapshot_absent" if q.ref else None,
                )
            secret = head["rights_json"]["cursor_key"]
            scope = str((args, head["as_of"], head["generation"], grants.model_dump_json()))
            index = _index(q.cursor, secret, scope)
            row = await one(
                db,
                """SELECT payload_json,rights_json,EXISTS(SELECT 1 FROM v3_analysis_snapshots n
                WHERE n.owner_actor_id=:o AND n.session_id=:s AND n.version=:v AND n.view=:view
                AND n.window_key=:w AND n.ref_key=:r AND n.page_no=:i+1) AS more
                FROM v3_analysis_snapshots WHERE owner_actor_id=:o AND session_id=:s AND version=:v
                AND view=:view AND window_key=:w AND ref_key=:r AND page_no=:i""",
                **args,
                i=index,
            )
            catalog_id = (
                row["payload_json"].get("catalog_id")
                if isinstance(row["payload_json"], dict)
                else None
            )
            if isinstance(catalog_id, str) and not v3_eod.has_catalog(catalog_id):
                cat_row = await one(
                    db,
                    """SELECT payload_json FROM v3_analysis_snapshots
                    WHERE owner_actor_id=:o AND session_id=:s AND version=:v
                    AND view='trace' AND window_key='__catalog__' AND ref_key=:cid AND page_no=0""",
                    o=args["o"],
                    s=args["s"],
                    v=args["v"],
                    cid=catalog_id,
                )
                v3_eod.register_catalog(catalog_id, cat_row["payload_json"])
        rights = row["rights_json"]
        if "sec_rights" in rights:
            from stock_assistant.platform.sources.sec_edgar import SecPolicy

            policy = SecPolicy()
            if not policy.enabled or policy.digest != rights["sec_rights"]:
                raise ApplicationError(ErrorCode.RIGHTS_BLOCKED, "SEC rights changed")
        for plugin in rights["plugins"]:
            require(grants, plugin)
        token = _cursor(secret, scope, index + 1, int(time.time()) + 900) if row["more"] else None
        return f.AnalysisPageV3.model_validate(
            v3_eod.unpack_page(row["payload_json"])
            | {"has_more": bool(token), "next_cursor": token}
        )
