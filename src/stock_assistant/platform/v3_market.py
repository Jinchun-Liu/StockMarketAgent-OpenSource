"""PIT market context for v3. R1 behavior data is licensed per instrument."""

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from stock_assistant.contracts.behavior import (
    BehaviorComputeRequest,
    BehaviorPressureQuery,
    BehaviorPressureSnapshotV1_0,
    PressureMode,
)
from stock_assistant.contracts.common import OperationContext
from stock_assistant.modules.behavior import (
    AnalogObservation,
    BehaviorScoreResult,
    behavior_analog_vector,
    select_analogs,
)
from stock_assistant.modules.behavior.service import materialize_snapshot
from stock_assistant.platform.db.behavior import PostgresBehaviorPressureRepository


def market_snapshot(
    subject: str,
    as_of: datetime,
    *,
    allow_derived: bool,
    request: BehaviorComputeRequest,
    score: BehaviorScoreResult,
    known_at: datetime,
    observations: Sequence[AnalogObservation] = (),
) -> BehaviorPressureSnapshotV1_0 | None:
    """Return no snapshot when a price/volume input, permission or lineage is missing."""
    if (
        not allow_derived
        or subject != request.instrument_id
        or known_at > request.context.as_of
        or request.context.as_of > as_of
        or score.score is None
    ):
        return None
    summary = None
    if request.mode is PressureMode.POST_CLOSE:
        summary = select_analogs(
            query_vector=behavior_analog_vector(score),
            observations=observations,
            selection_as_of=request.context.as_of,
            selection_semantics_hash=request.diagnostic_semantics_hash,
        ).summary
    return materialize_snapshot(
        request=request,
        score_result=score,
        max_input_revision_known_at=known_at,
        historical_analogs=summary,
    )


async def read_post_close(
    bind: AsyncEngine | AsyncConnection, owner: str, subject: str, as_of: datetime
) -> BehaviorPressureSnapshotV1_0 | None:
    """The source grant and plugin are checked by the calling capability boundary."""
    if subject != "XSHG:603986":
        return None

    async def installed(db: AsyncConnection) -> bool:
        return bool(
            await db.scalar(text("SELECT to_regclass('behavior_pressure_assessments') IS NOT NULL"))
        )

    if isinstance(bind, AsyncEngine):
        async with bind.connect() as db:
            if not await installed(db):
                return None
    elif not await installed(bind):
        return None
    result = await PostgresBehaviorPressureRepository(bind).query_assessments(
        BehaviorPressureQuery(
            schema_version="1.0",
            context=OperationContext(schema_version="1.0", actor_id=owner, as_of=as_of),
            instrument_id="XSHG:603986",
            mode=PressureMode.POST_CLOSE,
            limit=1,
        )
    )
    return result.items[0] if result.items else None
