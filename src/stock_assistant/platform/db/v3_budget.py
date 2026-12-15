"""Concurrent, exact reservations with independent post-cancellation accounting."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from stock_assistant.common.errors import ApplicationError, ErrorCode
from stock_assistant.contracts import research_v3 as v
from stock_assistant.platform.db.v3_transactions import (
    Lease,
    append_event,
    fence,
    receipt,
    replay,
    rows,
    write,
)

DEFAULT_CAPS = v.BudgetTierCapsV3(
    schema_version="3.0",
    per_task_limit=Decimal(10),
    daily_limit=Decimal(100),
    monthly_limit=Decimal(1000),
    tracking_limit=Decimal(100),
)


async def _caps(db: AsyncConnection, owner: str) -> v.BudgetTierCapsV3:
    configured = await rows(
        db,
        """SELECT tier,limit_units FROM v3_budget_accounts
    WHERE owner_actor_id=:owner AND bucket_key='defaults' ORDER BY tier FOR SHARE""",
        owner=owner,
    )
    return DEFAULT_CAPS.model_copy(
        update={r["tier"] + "_limit": r["limit_units"] for r in configured}
    )


async def _account(db: AsyncConnection, owner: str, tier: str, bucket: str, cap: Decimal) -> None:
    await write(
        db,
        """INSERT INTO v3_budget_accounts
    (account_id,owner_actor_id,tier,bucket_key,limit_units) VALUES(:id,:owner,:tier,:bucket,:cap)
    ON CONFLICT(owner_actor_id,tier,bucket_key) DO NOTHING""",
        id=uuid4(),
        owner=owner,
        tier=tier,
        bucket=bucket,
        cap=cap,
    )


async def new_task(db: AsyncConnection, owner: str, sid: UUID, limit: Decimal | None) -> None:
    cap = (await _caps(db, owner)).per_task_limit
    await _account(db, owner, "per_task", str(sid), min(cap, limit) if limit is not None else cap)


async def usage(db: AsyncConnection, owner: str, sid: UUID | None = None) -> v.BudgetUsageSummaryV3:
    caps = await _caps(db, owner)
    if sid:
        tier, bucket, limit = "per_task", str(sid), caps.per_task_limit
    else:
        tier, bucket, limit = "daily", datetime.now(UTC).date().isoformat(), caps.daily_limit
    account = await rows(
        db,
        """SELECT * FROM v3_budget_accounts
    WHERE owner_actor_id=:owner AND tier=:tier AND bucket_key=:bucket""",
        owner=owner,
        tier=tier,
        bucket=bucket,
    )
    settled = reserved = held = Decimal(0)
    if account:
        r = account[0]
        limit, settled, reserved, held = (
            r[k] for k in ("limit_units", "settled_units", "reserved_units", "ambiguous_hold_units")
        )
    if sid:
        # The original task limit stays immutable, including across user cap changes.
        limit = min(limit, caps.per_task_limit)
    ratio = (settled + reserved + held) / limit if limit else Decimal(1)
    return v.BudgetUsageSummaryV3(
        schema_version="3.0",
        caps=caps,
        limit_units=limit,
        settled_units=settled,
        reserved_units=reserved,
        ambiguous_hold_units=held,
        utilization_ratio=ratio,
        warning_80pct=ratio >= Decimal("0.8"),
    )


@dataclass(frozen=True)
class StandaloneCharge:
    """A billed operation with a task cap but no research session."""

    owner: str
    task_id: UUID | None
    call_id: str
    kind: Literal["transcription", "tracking"] = "transcription"

    def __post_init__(self) -> None:
        if self.task_id is None and self.kind != "tracking":
            raise ValueError("Transcription requires a task budget")


class BudgetRepository:
    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine

    async def budget(self, owner: str, session_id: UUID | None = None) -> v.BudgetUsageSummaryV3:
        async with self.engine.begin() as db:
            return await usage(db, owner, session_id)

    async def get_budget(self, request: v.ResearchCallV3[v.V3Contract]) -> v.BudgetUsageSummaryV3:
        return await self.budget(request.principal.actor_id)

    async def set_budget(
        self, request: v.ResearchCallV3[v.BudgetTierCapsV3]
    ) -> v.BudgetUsageSummaryV3:
        owner = request.principal.actor_id
        async with self.engine.begin() as db:
            if previous := await replay(db, request, v.BudgetUsageSummaryV3):
                return previous
            await _lock_budget(db, owner)
            today = datetime.now(UTC).date().isoformat()
            caps = request.payload
            for tier, bucket, limit in [
                ("daily", today, caps.daily_limit),
                ("monthly", today[:7], caps.monthly_limit),
                ("per_task", "defaults", caps.per_task_limit),
                ("tracking", today[:7], caps.tracking_limit),
            ]:
                await _account(db, owner, tier, "defaults", limit)
                existing = await rows(
                    db,
                    """SELECT account_id,settled_units+reserved_units+
                ambiguous_hold_units AS used FROM v3_budget_accounts WHERE owner_actor_id=:owner
                AND tier=:tier AND bucket_key IN ('defaults',:bucket)
                ORDER BY account_id FOR UPDATE""",
                    owner=owner,
                    tier=tier,
                    bucket=bucket,
                )
                for row in existing:
                    if row["used"] > limit:
                        raise ApplicationError(ErrorCode.CONFLICT, "Limit below committed usage")
                    await write(
                        db,
                        """UPDATE v3_budget_accounts SET limit_units=:cap WHERE account_id=:id""",
                        id=row["account_id"],
                        cap=limit,
                    )
            return await receipt(db, request, await usage(db, owner))

    async def reserve_budget(
        self, lease: Lease, call_id: str, amount: Decimal, *, wait_seconds: float = 0.3
    ) -> bool:
        """Wait outside the transaction to avoid blocking settlement."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait_seconds
        while not await self._try_reserve(lease, call_id, amount):
            remaining = deadline - loop.time()
            if remaining <= 0:
                return False
            await asyncio.sleep(min(remaining, 0.05))
        return True

    async def _try_reserve(self, lease: Lease, call_id: str, amount: Decimal) -> bool:
        """Return False while capacity is unavailable. Never auto-reissue a paid call."""
        if not amount.is_finite() or amount <= 0:
            raise ValueError("positive finite reservation required")
        owner = lease.principal.actor_id
        sid = lease.session.session_id
        async with self.engine.begin() as db:
            await fence(db, lease)
            return await self._reserve_locked(
                db, owner, sid, sid, lease.session.run_id, call_id, amount, tracking=False
            )

    async def reserve_standalone(
        self, db: AsyncConnection, charge: StandaloneCharge, amount: Decimal
    ) -> None:
        if not amount.is_finite() or amount <= 0:
            raise ValueError("positive finite reservation required")
        if not await self._reserve_locked(
            db,
            charge.owner,
            charge.task_id,
            None,
            None,
            charge.call_id,
            amount,
            tracking=charge.kind == "tracking",
        ):
            raise ApplicationError(ErrorCode.BUDGET_EXHAUSTED, "Insufficient operation budget")

    async def _reserve_locked(
        self,
        db: AsyncConnection,
        owner: str,
        task_id: UUID | None,
        sid: UUID | None,
        run_id: UUID | None,
        call_id: str,
        amount: Decimal,
        *,
        tracking: bool,
    ) -> bool:
        await _lock_budget(db, owner)
        existing = await rows(
            db,
            """SELECT 1 FROM v3_budget_ledger_entries
         WHERE owner_actor_id=:owner AND call_id=:call LIMIT 1""",
            owner=owner,
            call=call_id,
        )
        if existing:
            if sid is None:
                raise ApplicationError(ErrorCode.CONFLICT, "Operation already submitted")
            return False
        caps = await _caps(db, owner)
        day = datetime.now(UTC).date().isoformat()
        tiers = {"daily": (day, caps.daily_limit), "monthly": (day[:7], caps.monthly_limit)}
        if tracking:
            tiers["tracking"] = (day[:7], caps.tracking_limit)
        for tier, (bucket, limit) in tiers.items():
            await _account(db, owner, tier, bucket, limit)
        if task_id is not None:
            if sid is None:
                await new_task(db, owner, task_id, None)
            tiers["per_task"] = (str(task_id), caps.per_task_limit)
        # The current per-task cap applies even to failed and previously published
        # sessions. Never shrink historical balances or rewrite the original cap.
        accounts = await rows(
            db,
            """WITH applicable AS (
            SELECT account_id,tier,least(limit_units,limits.cap) AS effective_limit,
              settled_units+reserved_units+ambiguous_hold_units AS used
            FROM v3_budget_accounts a JOIN unnest(CAST(:tiers AS text[]),CAST(:buckets AS text[]),
              CAST(:limits AS numeric[])) AS limits(tier,bucket_key,cap) USING(tier,bucket_key)
            WHERE owner_actor_id=:owner ORDER BY account_id FOR UPDATE OF a)
            SELECT account_id,tier,effective_limit AS limit_units, effective_limit-used AS remaining
            FROM applicable""",
            owner=owner,
            tiers=list(tiers),
            buckets=[bucket for bucket, _ in tiers.values()],
            limits=[limit for _, limit in tiers.values()],
        )
        if {row["tier"] for row in accounts} != tiers.keys() or any(
            row["remaining"] < amount for row in accounts
        ):
            return False
        for row in accounts:
            await write(
                db,
                """UPDATE v3_budget_accounts SET reserved_units=reserved_units+:amount
                WHERE account_id=:id""",
                amount=amount,
                id=row["account_id"],
            )
            await _entry(db, owner, sid, row["account_id"], call_id, "RESERVE", amount)
        if (
            sid is not None
            and run_id is not None
            and any(
                row["remaining"] - amount <= row["limit_units"] * Decimal("0.2") < row["remaining"]
                for row in accounts
            )
        ):
            await append_event(db, sid, run_id, "budget_warning", "预算已用或预留达到 80%")
        return True

    async def settle_budget(self, lease: Lease, call_id: str, actual: Decimal) -> None:
        await self._reconcile(lease.principal.actor_id, lease.session.session_id, call_id, actual)

    async def hold_ambiguous_budget(self, lease: Lease, call_id: str) -> None:
        await self._reconcile(lease.principal.actor_id, lease.session.session_id, call_id, None)

    async def reconcile_standalone(self, charge: StandaloneCharge, actual: Decimal | None) -> None:
        await self._reconcile(charge.owner, None, charge.call_id, actual)

    async def _reconcile(
        self, owner: str, session_id: UUID | None, call_id: str, actual: Decimal | None
    ) -> None:
        # Accounting survives cancellation and deletion, intentionally independent of the fence.
        async with self.engine.begin() as db:
            await _lock_budget(db, owner)
            entries = await rows(
                db,
                """SELECT * FROM v3_budget_ledger_entries
                WHERE owner_actor_id=:owner AND call_id=:call ORDER BY account_id FOR UPDATE""",
                owner=owner,
                call=call_id,
            )
            if not entries:
                raise ApplicationError(ErrorCode.NOT_FOUND, "Unknown reservation")
            # Validate each reserved account, including legacy four-tier ledger rows.
            reservations = {r["account_id"]: r for r in entries if r["entry_kind"] == "RESERVE"}
            if not reservations or any(
                r["session_id"] is not None and r["session_id"] != session_id
                for r in reservations.values()
            ):
                raise ApplicationError(ErrorCode.CONFLICT, "Unrelated reservation")
            kinds = {r["entry_kind"] for r in entries}
            if "SETTLE" in kinds or "RELEASE" in kinds:
                settled = {
                    r["account_id"]: r["amount_units"]
                    for r in entries
                    if r["entry_kind"] == "SETTLE"
                }
                if settled != {account: actual for account in reservations}:
                    raise ApplicationError(ErrorCode.CONFLICT, "Reservation already reconciled")
                return
            held = "AMBIGUOUS_HOLD" in kinds
            if held and actual is None:
                return
            for r in reservations.values():
                amount = r["amount_units"]
                if actual is not None and (not actual.is_finite() or actual < 0 or actual > amount):
                    raise ValueError("Settlement outside reservation")
                account = r["account_id"]
                sid = r["session_id"]
                await write(
                    db,
                    """UPDATE v3_budget_accounts SET reserved_units=reserved_units-:released,
                    ambiguous_hold_units=ambiguous_hold_units+:delta,
                    settled_units=settled_units+:actual WHERE account_id=:id""",
                    id=account,
                    released=0 if held else amount,
                    delta=-amount if held else amount if actual is None else 0,
                    actual=actual or Decimal(0),
                )
                if actual is None:
                    await _entry(db, owner, sid, account, call_id, "AMBIGUOUS_HOLD", amount)
                else:
                    await _entry(db, owner, sid, account, call_id, "SETTLE", actual)
                    if actual < amount:
                        await _entry(db, owner, sid, account, call_id, "RELEASE", amount - actual)


async def _lock_budget(db: AsyncConnection, owner: str) -> None:
    await write(db, "SELECT pg_advisory_xact_lock(hashtextextended(:owner,1))", owner=owner)


async def _entry(
    db: AsyncConnection,
    owner: str,
    sid: UUID | None,
    account: UUID,
    call: str,
    kind: str,
    amount: Decimal,
) -> None:
    await write(
        db,
        """INSERT INTO v3_budget_ledger_entries
        (entry_id,owner_actor_id,account_id,session_id,call_id,entry_kind,amount_units)
        VALUES(:id,:owner,:account,:sid,:call,:kind,:amount)""",
        id=uuid4(),
        owner=owner,
        account=account,
        sid=sid,
        call=call,
        kind=kind,
        amount=amount,
    )
