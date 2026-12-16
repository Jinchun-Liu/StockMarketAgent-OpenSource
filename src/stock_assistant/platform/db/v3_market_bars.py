"""Read one authorized series of daily Shanghai market revisions for a frozen report."""

from datetime import date, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncConnection

from stock_assistant.common.time import CHINA_TZ
from stock_assistant.contracts import finance_v3 as f
from stock_assistant.contracts.common import OperationContext
from stock_assistant.contracts.ingestion import RightsCheck, RightsOperation, RightsPermittedUse
from stock_assistant.contracts.market_data import MarketBarRevision, MarketDataRevisionQuery
from stock_assistant.contracts.sectors import ExchangeCalendarQuery, TradingDayStatus
from stock_assistant.modules.research.finance_math import key
from stock_assistant.platform.calendars.exchange_calendars import ExchangeCalendarsXshgAdapter
from stock_assistant.platform.db.behavior import PostgresMarketDataRepository
from stock_assistant.platform.db.v3_transactions import Lease, one
from stock_assistant.platform.sources.r1_free_live import (
    FREE_SOURCE_BY_ID,
    FreeDevelopmentRightsPolicy,
)


async def daily(
    db: AsyncConnection, lease: Lease, at: datetime
) -> tuple[f.MarketSeriesV3 | None, set[date] | None, str]:
    subject = "XSHG:603986"
    req = lease.session.request
    denied = (None, None, "market_display_not_granted")
    absent = (None, None, "source_unavailable")
    if (
        "financials-market" not in lease.principal.permissions.enabled_plugin_ids
        or req.source_policy not in ("authorized_all", "custom")
    ):
        return denied
    if not (await one(db, "SELECT to_regclass('market_data_revisions') IS NOT NULL AS installed"))[
        "installed"
    ]:
        return absent
    ctx = OperationContext(schema_version="1.0", as_of=at, actor_id=lease.principal.actor_id)
    query = MarketDataRevisionQuery(
        schema_version="1.0",
        context=ctx,
        instrument_ids=[subject],
        kinds=["bar"],
        effective_until=at,
        limit=10000,
    )
    repo = PostgresMarketDataRepository(db)
    by_day: dict[date, MarketBarRevision] = {}
    while True:
        page = await repo.query_revisions(query)
        for rev in page.items:
            if (
                not isinstance(rev, MarketBarRevision)
                or rev.bar.interval != "1d"
                or rev.bar.adjusted
                or max(rev.effective_at, rev.available_at, rev.revision_known_at) > at
            ):
                continue
            day = rev.bar.closed_at.astimezone(CHINA_TZ).date()
            previous = by_day.get(day)
            if previous is None or (rev.revision_known_at, str(rev.revision_id)) > (
                previous.revision_known_at,
                str(previous.revision_id),
            ):
                by_day[day] = rev
        if not page.next_cursor:
            break
        query.cursor = page.next_cursor
    if not by_day:
        return absent
    revisions = [by_day[day] for day in sorted(by_day)]
    last = revisions[-1]
    spec = FREE_SOURCE_BY_ID.get(last.source_id)
    if (
        not spec
        or spec.capability != "market.snapshot"
        or (
            req.source_policy == "custom"
            and not {last.source_id, "behavior-pressure", "financials-market"}.intersection(
                req.allowed_sources
            )
        )
    ):
        return denied
    grant = await FreeDevelopmentRightsPolicy().authorize(
        RightsCheck(
            context=ctx,
            source_id=last.source_id,
            rights_snapshot_hash=last.rights_snapshot_hash,
            operation=RightsOperation.DERIVE,
            content_category="market_data",
            permitted_use=RightsPermittedUse.DISPLAY,
        )
    )
    if not grant.allowed or grant.rights_snapshot_hash != last.rights_snapshot_hash:
        return denied
    bars = []
    for rev in revisions:
        item = rev.bar
        if (rev.source_id, rev.rights_snapshot_hash, item.adjustment_version) != (
            last.source_id,
            last.rights_snapshot_hash,
            last.bar.adjustment_version,
        ):
            continue
        bars.append(
            f.PriceBarV3(
                schema_version="3.1",
                day=item.closed_at.astimezone(CHINA_TZ).date(),
                open=item.open_price,
                high=item.high_price,
                low=item.low_price,
                close=item.close_price,
                volume=item.volume,
                known_at=rev.revision_known_at,
                calculation_id="bar:" + key(rev.revision_id),
                evidence_ids=["bar:" + rev.revision_id.hex],
                event_ids=[],
                incomplete=False,
            )
        )
    bars = bars[-256:]
    try:
        calendar = await ExchangeCalendarsXshgAdapter().get_calendar(
            ExchangeCalendarQuery(
                schema_version="1.0",
                context=ctx,
                exchanges=["XSHG"],
                date_from=bars[0].day - timedelta(days=bars[0].day.weekday()),
                date_to=bars[-1].day + timedelta(days=4 - bars[-1].day.weekday()),
            )
        )
    except (ImportError, ValueError):
        return None, None, "calendar_unavailable"
    sessions = {d.trading_date for d in calendar.days if d.status != TradingDayStatus.CLOSED}
    if not all(b.day in sessions for b in bars):
        return None, None, "calendar_mismatch"
    return (
        f.MarketSeriesV3(
            schema_version="3.1",
            subject_ref=subject,
            source_id=last.source_id,
            currency="CNY",
            timezone="Asia/Shanghai",
            interval="day",
            adjustment="raw",
            adjustment_version=last.bar.adjustment_version,
            bars=bars,
        ),
        sessions,
        "",
    )
