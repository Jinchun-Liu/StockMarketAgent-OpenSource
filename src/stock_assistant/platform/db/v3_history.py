# Localized Chinese punctuation.
"""Owner-scoped hypotheses, immutable review history and opt-in method versions."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from stock_assistant.common.errors import ApplicationError, ErrorCode
from stock_assistant.common.time import utc_now
from stock_assistant.config import get_settings
from stock_assistant.contracts import research_v3 as v
from stock_assistant.modules.research.v3_corpus import annual_disclosure, load_disclosures
from stock_assistant.modules.research.v3_lessons import (
    RECOMMENDATION,
    TRIGGER,
    VERSION,
    evaluate_attribution,
    verified_evaluation,
)
from stock_assistant.modules.research.v3_review import (
    ANNUAL_SOURCES,
    REPLAY_CUTOFFS,
    ReviewChange,
    review,
    supported_rule,
)
from stock_assistant.platform.db.v3_access import (
    current,
    identity,
    missing,
    preferences,
    require,
    session_access,
)
from stock_assistant.platform.db.v3_transactions import (
    VISIBLE_HYPOTHESIS,
    one,
    receipt,
    replay,
    rows,
    write,
)


def offset(page: v.PageQueryV3) -> int:
    if page.cursor and (not page.cursor.isdecimal() or len(page.cursor) > 9):
        raise ApplicationError(ErrorCode.VALIDATION_ERROR, "INVALID_CURSOR")
    return int(page.cursor or 0)


async def read_card(c: AsyncConnection, o: str, h: UUID) -> v.HypothesisCardV3:
    row = await one(
        c,
        f"""
            SELECT h.* FROM v3_hypotheses h WHERE h.owner_actor_id=:o AND h.hypothesis_id=:h
            AND {VISIBLE_HYPOTHESIS} FOR UPDATE
            """,  # noqa: S608 - fixed visibility predicate
        o=o,
        h=h,
    )
    data = {k: row[k] for k in v.HypothesisCardV3.model_fields if k in row}
    data["schema_version"] = "3.0"
    data["reviews"] = [
        r["review_json"]
        for r in await rows(
            c,
            f"""
                SELECT review_json FROM v3_hypothesis_reviews r
                JOIN v3_hypotheses h USING(owner_actor_id,hypothesis_id)
                WHERE h.owner_actor_id=:o AND h.hypothesis_id=:h AND {VISIBLE_HYPOTHESIS}
                ORDER BY reviewed_at,review_id
                """,  # noqa: S608 - fixed visibility predicate
            o=o,
            h=h,
        )
    ]
    return v.HypothesisCardV3.model_validate(data)


def _issuer(evidence_ids: list[str]) -> str | None:
    issuers = {doc.document_id: doc.company_id for doc in load_disclosures()}
    names = {issuers.get(key.partition(":")[0]) for key in evidence_ids}
    return next(iter(names)) if len(names) == 1 else None


def _scenario(sources: list[str]) -> str | None:
    selected = {s.strip().casefold() for s in sources} & REPLAY_CUTOFFS.keys()
    if "yc26loss" in sources:
        selected.add("negative_profit")
    if len(selected) > 1:
        raise ApplicationError(ErrorCode.UNPROCESSABLE, "CONFLICTING_ANNUAL_SCENARIOS")
    return next(iter(selected), None)


def _authorize_replay(issuer: str | None) -> None:
    if get_settings().app_env == "production" or issuer != "demo-yuanchuan":
        raise ApplicationError(ErrorCode.PERMISSION_DENIED, "SYNTHETIC_REPLAY_DISABLED")


def _validate_rule(body: v.HypothesisCreateRequestV3) -> None:
    allowed = ANNUAL_SOURCES | REPLAY_CUTOFFS.keys()
    issuer = _issuer(body.evidence_ids)
    if _scenario(body.ruling_sources):
        _authorize_replay(issuer)
    documents = {
        key
        for doc in load_disclosures()
        if doc.company_id == issuer and doc.period == body.target_period
        for key in (doc.document_key, doc.document_id)
    }
    if not supported_rule(body) or any(
        source.casefold().strip() not in allowed and source not in documents
        for source in body.ruling_sources
    ):
        raise ApplicationError(ErrorCode.UNPROCESSABLE, "UNSUPPORTED_HYPOTHESIS_RULE")


async def verify(
    c: AsyncConnection,
    o: str,
    card: v.HypothesisCardV3,
    at: datetime,
    allowed: bool,
    scenario: str | None = None,
) -> v.HypothesisReviewRecordV3:
    if card.status == "stopped":
        raise ApplicationError(ErrorCode.CONFLICT, "HYPOTHESIS_STOPPED")
    company = _issuer(card.evidence_ids)
    frozen = _scenario(card.ruling_sources)
    if scenario:
        _authorize_replay(company)
        at = REPLAY_CUTOFFS[scenario]
    if not scenario and card.reviews and at < card.reviews[-1].reviewed_at:
        return card.reviews[-1]
    if frozen and get_settings().app_env == "production":
        raise ApplicationError(ErrorCode.PERMISSION_DENIED, "SYNTHETIC_REPLAY_DISABLED")
    doc = (
        annual_disclosure(
            company,
            card.target_period,
            at,
            negative_profit=(scenario or frozen) == "negative_profit",
        )
        if allowed and company
        else None
    )
    result = review(card, doc, at)
    for previous in card.reviews:
        if previous.source_revision_hash == result.source_revision_hash:
            return previous
    if scenario:
        # A user can exercise alternative scenarios sharing a disclosure time, or
        # replay a prior cutoff after a correction. Keep append order independent
        # of source visibility, and identify repeats by the actual revision hash.
        recorded_at = max(at, card.established_at)
        if card.reviews:
            recorded_at = max(recorded_at, card.reviews[-1].reviewed_at + timedelta(microseconds=1))
        if recorded_at != at:
            result.post_mortem.new_disclosures = (
                f"合成回放截点 {at.isoformat()}。" + result.post_mortem.new_disclosures
            )
            result.reviewed_at = recorded_at
            at = recorded_at
    await write(
        c,
        """
            INSERT INTO v3_hypothesis_reviews(
                review_id,owner_actor_id,hypothesis_id,rule_version,source_revision_hash,
                reviewed_at,ruling,review_json,brier_error)
            VALUES(:id,:o,:h,:v,:hash,:at,:r,cast(:j as jsonb),:b)
            """,
        id=result.review_id,
        o=o,
        h=card.hypothesis_id,
        v=card.rule_version,
        hash=result.source_revision_hash,
        at=at,
        r=result.ruling,
        j=result.model_dump_json(),
        b=result.brier_error,
    )
    await write(
        c,
        """
            UPDATE v3_hypotheses SET status=:s,next_review_at=cast(:at as timestamptz) +
            interval '1 day' WHERE hypothesis_id=:h AND owner_actor_id=:o
            """,
        s="needs_supplement" if result.ruling == "needs_supplement" else "verified",
        at=at,
        h=card.hypothesis_id,
        o=o,
    )
    if doc and result.ruling != "needs_supplement":
        lesson = v.LessonCandidateV3(
            schema_version="3.0",
            lesson_id=identity(o, "lesson", str(card.hypothesis_id)),
            hypothesis_id=card.hypothesis_id,
            trigger_condition=TRIGGER,
            recommendation=RECOMMENDATION,
            version=VERSION,
        )
        await write(
            c,
            """INSERT INTO v3_lesson_candidates(lesson_id,owner_actor_id,hypothesis_id,lesson_json)
        VALUES(:id,:o,:h,cast(:j as jsonb)) ON CONFLICT DO NOTHING""",
            id=lesson.lesson_id,
            o=o,
            h=card.hypothesis_id,
            # Only the first qualifying review creates the lesson. Subsequent
            # corrections must not move that immutable origin to another revision.
            j=json.dumps(
                lesson.model_dump(mode="json")
                | {
                    "origin": {
                        "review_id": str(result.review_id),
                        "source_revision_hash": result.source_revision_hash,
                    }
                }
            ),
        )
    return result


async def verify_due(engine: AsyncEngine, at: datetime) -> int:
    count = 0
    async with engine.begin() as c:
        pending = await rows(
            c,
            f"""SELECT owner_actor_id,hypothesis_id FROM v3_hypotheses h WHERE status!='stopped'
          AND trigger_kind!='manual' AND next_review_at<=:at AND established_at<=:at
          AND {VISIBLE_HYPOTHESIS}
          ORDER BY next_review_at LIMIT 100 FOR UPDATE SKIP LOCKED""",  # noqa: S608 - fixed visibility predicate
            at=at,
        )
        for row in pending:
            owner, h = row["owner_actor_id"], row["hypothesis_id"]
            prefs = await preferences(c, owner)
            plugins = prefs.get("permissions", {}).get(
                "enabled_plugin_ids", ["history-hypotheses", "filings-disclosures"]
            )
            if "history-hypotheses" not in plugins:
                await write(
                    c,
                    """UPDATE v3_hypotheses
                    SET next_review_at=cast(:at as timestamptz)+interval '1 day'
                    WHERE hypothesis_id=:h""",
                    at=at,
                    h=h,
                )
                continue
            card = await read_card(c, owner, h)
            updated = await verify(c, owner, card, at, "filings-disclosures" in plugins)
            count += int(updated not in card.reviews)
            await write(
                c,
                """
                    UPDATE v3_hypotheses SET next_review_at=cast(:at as timestamptz)+interval
                    '1 day' WHERE hypothesis_id=:h
                    """,
                at=at,
                h=h,
            )
    return count


async def lesson_by_id(c: AsyncConnection, o: str, key: UUID) -> v.LessonCandidateV3:
    row = await one(
        c,
        f"""
            SELECT l.lesson_json - 'origin' AS lesson_json FROM v3_lesson_candidates l
            JOIN v3_hypotheses h USING(owner_actor_id,hypothesis_id)
            WHERE l.owner_actor_id=:o AND l.lesson_id=:id AND {VISIBLE_HYPOTHESIS}
            FOR UPDATE OF h,l
            """,  # noqa: S608 - fixed visibility predicate
        o=o,
        id=key,
    )
    return v.LessonCandidateV3.model_validate(row["lesson_json"])


class History:
    engine: AsyncEngine

    async def create_hypothesis(
        self, request: v.ResearchCallV3[v.HypothesisCreateRequestV3]
    ) -> v.HypothesisCardV3:
        p = request.payload
        o = request.principal.actor_id
        require(
            await session_access(self.engine, request.principal, p.source_session_id),
            "history-hypotheses",
        )
        async with self.engine.begin() as c:
            if prior := await replay(c, request, v.HypothesisCardV3):
                return await read_card(c, o, prior.hypothesis_id)
            row = await one(
                c,
                """
                    SELECT report_json FROM v3_report_versions WHERE owner_actor_id=:o AND
                    session_id=:s AND version=:v FOR SHARE
                    """,
                o=o,
                s=p.source_session_id,
                v=p.source_report_version,
            )
            from stock_assistant.modules.research.v3_pdf import evidence_appendix

            if not set(p.evidence_ids) <= set(
                evidence_appendix(v.ReportVersionV3.model_validate(row["report_json"]))
            ):
                raise missing()
            bound = await rows(
                c,
                """SELECT evidence_id FROM v3_session_evidence_bindings
                WHERE owner_actor_id=:o AND session_id=:s
                AND evidence_id=ANY(CAST(:ids AS text[]))""",
                o=o,
                s=p.source_session_id,
                ids=p.evidence_ids,
            )
            if len(bound) != len(set(p.evidence_ids)):
                raise missing()
            _validate_rule(p)
            version = 1
            if p.previous_hypothesis_id:
                version = (await read_card(c, o, p.previous_hypothesis_id)).rule_version + 1
            card = v.HypothesisCardV3(
                **p.model_dump(),
                hypothesis_id=uuid4(),
                established_at=utc_now(),
                rule_version=version,
                status="pending",
                reviews=[],
            )
            fields = card.model_dump(exclude={"schema_version", "reviews"})
            fields.update(owner_actor_id=o, next_review_at=p.scheduled_at or card.established_at)
            await write(
                c,
                """
                    INSERT INTO v3_hypotheses (hypothesis_id, owner_actor_id,
                    source_session_id, source_report_version, previous_hypothesis_id,
                    rule_version, proposition, metric_expression, comparison_operator,
                    threshold_value, applicability_condition, trigger_kind, scheduled_at,
                    target_period, ruling_sources, prior_probability, evidence_ids,
                    established_at, next_review_at, status) VALUES (:hypothesis_id,
                    :owner_actor_id, :source_session_id, :source_report_version,
                    :previous_hypothesis_id, :rule_version, :proposition, :metric_expression,
                    :comparison_operator, :threshold_value, :applicability_condition,
                    :trigger_kind, :scheduled_at, :target_period, :ruling_sources,
                    :prior_probability, :evidence_ids, :established_at, :next_review_at,
                    :status)
                    """,
                **fields,
            )
            return await receipt(c, request, card, p.source_session_id)

    async def get_hypothesis(
        self, request: v.ResearchCallV3[v.ResourceQueryV3]
    ) -> v.HypothesisCardV3:
        require((await current(self.engine, request.principal)).permissions, "history-hypotheses")
        async with self.engine.begin() as c:
            return await read_card(c, request.principal.actor_id, request.payload.resource_id)

    async def list_hypotheses(
        self, request: v.ResearchCallV3[v.HypothesisQueryV3]
    ) -> v.HypothesisPageV3:
        require((await current(self.engine, request.principal)).permissions, "history-hypotheses")
        o, p = request.principal.actor_id, request.payload
        async with self.engine.begin() as c:
            ids = await rows(
                c,
                f"""
                    SELECT hypothesis_id FROM v3_hypotheses h WHERE owner_actor_id=:o AND
                    {VISIBLE_HYPOTHESIS} AND
                    (cast(:view as text) IS NULL OR status=:view) ORDER BY established_at
                    DESC,hypothesis_id LIMIT :n OFFSET :off
                    """,  # noqa: S608 - fixed visibility predicate
                o=o,
                view=p.view,
                n=p.limit + 1,
                off=offset(p),
            )
            cards = [await read_card(c, o, i["hypothesis_id"]) for i in ids[: p.limit]]
            population = await one(
                c,
                f"""
                SELECT avg(last_review.brier_error) AS score FROM v3_hypotheses h
                JOIN LATERAL (
                    SELECT r.brier_error FROM v3_hypothesis_reviews r
                    WHERE r.owner_actor_id=h.owner_actor_id AND r.hypothesis_id=h.hypothesis_id
                    ORDER BY r.reviewed_at DESC,r.review_id DESC LIMIT 1
                ) last_review ON true
                WHERE h.owner_actor_id=:o AND {VISIBLE_HYPOTHESIS}
                AND (CAST(:view AS text) IS NULL OR h.status=:view)
                """,  # noqa: S608 - fixed visibility predicate
                o=o,
                view=p.view,
            )
        return v.HypothesisPageV3(
            schema_version="3.0",
            items=cards,
            next_cursor=str(offset(p) + p.limit) if len(ids) > p.limit else None,
            grouped_brier_error=population["score"],
        )

    async def review_hypothesis(
        self, request: v.ResearchCallV3[v.ResourceChangeV3[v.HypothesisReviewTriggerRequestV3]]
    ) -> v.HypothesisReviewRecordV3:
        actor = await current(self.engine, request.principal)
        require(actor.permissions, "history-hypotheses")
        o, h, p = actor.actor_id, request.payload.resource_id, request.payload.body
        replay_header = (
            request.payload.synthetic_replay if isinstance(request.payload, ReviewChange) else None
        )
        async with self.engine.begin() as c:
            previous = await replay(c, request, v.HypothesisReviewRecordV3)
            card = await read_card(c, o, h)
            if replay_header:
                _authorize_replay(_issuer(card.evidence_ids))
            if previous:
                return previous
            if card.status == "stopped":
                raise ApplicationError(ErrorCode.CONFLICT, "HYPOTHESIS_STOPPED")
            if p.review_id:
                prev = next((x for x in card.reviews if x.review_id == p.review_id), None)
                if not prev:
                    raise missing()
                result = prev.model_copy(update={"error_attribution": p.error_attribution})
                await write(
                    c,
                    """
                        UPDATE v3_hypothesis_reviews SET error_attribution=:a,
                        review_json=cast(:j as jsonb) WHERE owner_actor_id=:o AND
                        review_id=:id
                        """,
                    a=p.error_attribution,
                    j=result.model_dump_json(),
                    o=o,
                    id=p.review_id,
                )
                return await receipt(c, request, result)
            result = await verify(
                c,
                o,
                card,
                utc_now(),
                "filings-disclosures" in actor.permissions.enabled_plugin_ids,
                replay_header or _scenario(card.ruling_sources),
            )
            return await receipt(c, request, result)

    async def stop_hypothesis(
        self, request: v.ResearchCallV3[v.ResourceQueryV3]
    ) -> v.HypothesisCardV3:
        actor = await current(self.engine, request.principal)
        o, h = actor.actor_id, request.payload.resource_id
        async with self.engine.begin() as c:
            previous = await replay(c, request, v.HypothesisCardV3)
            card = await read_card(c, o, h)
            if not previous:
                await write(
                    c,
                    """UPDATE v3_hypotheses SET status='stopped',next_review_at=NULL
                    WHERE owner_actor_id=:o AND hypothesis_id=:h""",
                    o=o,
                    h=h,
                )
                card.status = "stopped"
                previous = await receipt(c, request, card)
            if "history-hypotheses" in actor.permissions.enabled_plugin_ids:
                return previous
            # The frozen response requires a card. Withhold historical fields and reviews.
            hidden = "历史记录访问已关闭"
            return previous.model_copy(
                update={
                    "reviews": [],
                    "proposition": hidden,
                    "metric_expression": hidden,
                    "applicability_condition": hidden,
                    "ruling_sources": [hidden],
                    "evidence_ids": [hidden],
                    "prior_probability": None,
                    "previous_hypothesis_id": None,
                    "threshold_value": Decimal(0),
                    "target_period": hidden,
                    "trigger_kind": "manual",
                    "scheduled_at": None,
                }
            )

    async def delete_hypothesis(
        self, request: v.ResearchCallV3[v.ResourceQueryV3]
    ) -> v.DeletedResourceV3:
        o, h = request.principal.actor_id, request.payload.resource_id
        async with self.engine.begin() as c:
            if old := await replay(c, request, v.DeletedResourceV3):
                return old
            await one(
                c,
                """
                    DELETE FROM v3_hypotheses WHERE owner_actor_id=:o AND hypothesis_id=:h
                    RETURNING hypothesis_id
                    """,
                o=o,
                h=h,
            )
            await write(
                c,
                """
                    DELETE FROM v3_outbox_messages WHERE owner_actor_id=:o AND
                    task_name='mutation.receipt' AND
                    payload_json->'result'->>'hypothesis_id'=:id
                    """,
                o=o,
                id=str(h),
            )
            await write(
                c,
                """
                    INSERT INTO
                    v3_deletion_tombstones(owner_actor_id,resource_kind,resource_id,purge_status,purged_at)
                    VALUES(:o,'hypothesis',:h,'purged',now())
                    """,
                o=o,
                h=h,
            )
            return await receipt(
                c,
                request,
                v.DeletedResourceV3(schema_version="3.0", resource_id=h, deleted_at=utc_now()),
            )

    async def list_lessons(self, request: v.ResearchCallV3[v.PageQueryV3]) -> v.LessonPageV3:
        require((await current(self.engine, request.principal)).permissions, "history-hypotheses")
        p = request.payload
        async with self.engine.connect() as c:
            data = await rows(
                c,
                f"""
                    SELECT l.lesson_json - 'origin' AS lesson_json FROM v3_lesson_candidates l
                    JOIN v3_hypotheses h USING(owner_actor_id,hypothesis_id)
                    WHERE l.owner_actor_id=:o AND {VISIBLE_HYPOTHESIS} ORDER
                    BY l.created_at DESC,l.lesson_id LIMIT :n OFFSET :off
                    """,  # noqa: S608 - fixed visibility predicate
                o=request.principal.actor_id,
                n=p.limit + 1,
                off=offset(p),
            )
        return v.LessonPageV3(
            schema_version="3.0",
            items=[v.LessonCandidateV3.model_validate(i["lesson_json"]) for i in data[: p.limit]],
            next_cursor=str(offset(p) + p.limit) if len(data) > p.limit else None,
        )

    async def evaluate_lesson(
        self, request: v.ResearchCallV3[v.ResourceQueryV3]
    ) -> v.LessonEvaluationReceiptV3:
        require((await current(self.engine, request.principal)).permissions, "history-hypotheses")
        async with self.engine.begin() as c:
            owner, key = request.principal.actor_id, request.payload.resource_id
            item = await lesson_by_id(c, owner, key)
            result = evaluate_attribution(item, utc_now())
            if item.evaluation and item.evaluation.holdout_id == result.holdout_id:
                return item.evaluation
            item = item.model_copy(
                update={
                    "evaluation": result,
                    "status": "verified_disabled" if result.passed else "candidate",
                }
            )
            await write(
                c,
                """
                    UPDATE v3_lesson_candidates SET lesson_json=lesson_json || cast(:j as
                    jsonb),evaluation_receipt_json=cast(:e as
                    jsonb),status=:s,updated_at=now() WHERE lesson_id=:id
                    """,
                j=item.model_dump_json(),
                e=result.model_dump_json(),
                s=item.status,
                id=key,
            )
            return result

    async def toggle_lesson(
        self, request: v.ResearchCallV3[v.ResourceChangeV3[v.LessonToggleRequestV3]]
    ) -> v.LessonCandidateV3:
        require((await current(self.engine, request.principal)).permissions, "history-hypotheses")
        async with self.engine.begin() as c:
            owner, key = request.principal.actor_id, request.payload.resource_id
            item = await lesson_by_id(c, owner, key)
            if prior := await replay(c, request, v.LessonCandidateV3):
                return prior
            if request.payload.body.enabled and not verified_evaluation(item, utc_now()):
                raise ApplicationError(ErrorCode.CONFLICT, "LESSON_NOT_VERIFIED")
            item = item.model_copy(
                update={"status": "enabled" if request.payload.body.enabled else "revoked"}
            )
            await write(
                c,
                """
                    UPDATE v3_lesson_candidates SET lesson_json=lesson_json || cast(:j as
                    jsonb),status=:s,updated_at=now() WHERE lesson_id=:id
                    """,
                j=item.model_dump_json(),
                s=item.status,
                id=key,
            )
            return await receipt(c, request, item)
