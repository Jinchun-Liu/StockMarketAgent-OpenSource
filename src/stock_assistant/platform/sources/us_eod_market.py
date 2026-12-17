"""Opt-in US end-of-day data for private, unverified development research."""

import asyncio
import csv
import io
import json
import os
import re
from collections.abc import Iterator
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from zoneinfo import ZoneInfo

import exchange_calendars
import httpx
import yaml

from stock_assistant.config.yaml_config import load_versioned_config
from stock_assistant.contracts.finance_v3 import PriceBarV3
from stock_assistant.modules.research.finance_math import key

SOURCE_ID = "us-eod-market"
PARSER = "us-eod-market.v1"
_LIMIT = 8 * 1024 * 1024
_NEW_YORK = ZoneInfo("America/New_York")
_FIELDS = ("open", "high", "low", "close", "volume")


def rights_ref() -> str:
    """Bind a permitted capture to the exact development rights profile."""
    if os.getenv("V3_DEV_MARKET_PRICE_ENABLED", "").strip().lower() not in {"1", "true", "yes"}:
        return ""
    try:
        rows = load_versioned_config("configs/sources.yaml").data["sources"]
        (row,) = (item for item in rows if item["id"] == SOURCE_ID)
        live = row["dev_live"]
        rights = row["data_rights"]
        if not (
            row["enabled"] is True
            and row["tier"] == "development_only"
            and row["authority"] == 0.35
            and row["capabilities"] == ["daily_quotes"]
            and live["runtime_mode"] == "dev_live"
            and live["release_tier"] == "dev_only"
            and live["rights_status"] == "unverified"
            and live["capability"] == "research.us_eod_market"
            and live["provider"] == SOURCE_ID
            and live["access_channel"] == "official_http"
            and live["adapter_name"] == "us_eod_market"
            and live["canonical_url"] == "https://stooq.com/"
            and set(live["allowed_hosts"]) == {"stooq.com", "query1.finance.yahoo.com"}
            and rights["license_id"] == "pending-r7-review"
            and rights["expiry"] is None
            and rights["redistribution_allowed"] is False
            and rights["fulltext_allowed"] is False
            and rights["embedding_allowed"] is False
            and rights["training_allowed"] is False
            and rights["cache_allowed"] == "allowlisted_structured_fields_only"
            and rights["retention_days"] == 30
            and rights["permitted_uses"] == ["noncommercial_private_research_preview"]
            and {"fetch", "retain", "display", "non_display", "summary", "ai_use"}
            <= set(rights["permitted_operations"])
        ):
            return ""
        return sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()
    except (KeyError, TypeError, ValueError, OSError, AttributeError, yaml.YAMLError):
        return ""


def us_eod_enabled() -> bool:
    return bool(rights_ref())


async def _download(client: httpx.AsyncClient, url: str) -> bytes:
    body = bytearray()
    async with asyncio.timeout(17), client.stream("GET", url) as response:
        response.raise_for_status()
        if int(response.headers.get("content-length", "0")) > _LIMIT:
            raise ValueError("market response too large")
        async for part in response.aiter_bytes(chunk_size=65536):
            if len(body) + len(part) > _LIMIT:
                raise ValueError("market response too large")
            body.extend(part)
    return bytes(body)


def _stooq(data: bytes) -> Iterator[tuple[date, list[object]]]:
    for row in csv.DictReader(io.StringIO(data.decode("utf-8-sig"))):
        try:
            day = date.fromisoformat(row["Date"])
        except (TypeError, ValueError):
            continue
        yield day, [row[name.title()] for name in _FIELDS]


def _yahoo(data: bytes, ticker: str) -> Iterator[tuple[date, list[object]]]:
    chart = json.loads(data, parse_float=Decimal)["chart"]
    if chart.get("error"):
        return
    result = chart["result"][0]
    meta = result.get("meta", {})
    if meta.get("currency", "USD") != "USD" or meta.get("symbol", ticker) != ticker:
        return
    quote = result["indicators"]["quote"][0]
    for i, stamp in enumerate(result["timestamp"]):
        if type(stamp) is not int:
            continue
        try:
            day = datetime.fromtimestamp(stamp, _NEW_YORK).date()
            values = [quote[name][i] for name in _FIELDS]
        except (IndexError, OSError, OverflowError, ValueError):
            continue
        yield day, values


def _decimal(value: object) -> Decimal:
    if not isinstance(value, (str, int, Decimal)) or isinstance(value, bool):
        raise ValueError("invalid daily quote")
    if isinstance(value, str) and not re.fullmatch(r"[0-9]{1,24}(?:\.[0-9]{1,24})?", value):
        raise ValueError("invalid daily quote")
    number = Decimal(value)
    if not number.is_finite() or not -24 <= number.adjusted() <= 24:
        raise ValueError("invalid daily quote")
    return number


def _bars(
    rows: Iterator[tuple[date, list[object]]],
    subject: str,
    provider: str,
    as_of: datetime,
    sessions: set[date],
) -> list[PriceBarV3]:
    by_day: dict[date, PriceBarV3] = {}
    for day, values in rows:
        if day not in sessions:
            continue
        close_utc = datetime.combine(day, time(16), _NEW_YORK).astimezone(UTC)
        if close_utc > as_of:
            continue
        try:
            o, h, low, c, volume = (_decimal(v) for v in values)
            evidence = "bar:" + key(PARSER, provider, subject, day, o, h, low, c, volume)
            # The public contract validates the OHLC envelope and integral share volume.
            by_day[day] = PriceBarV3(
                schema_version="3.1",
                day=day,
                open=o,
                high=h,
                low=low,
                close=c,
                volume=volume,
                known_at=close_utc,
                calculation_id="bar.v1:" + key(evidence),
                evidence_ids=[evidence],
                event_ids=[],
                incomplete=False,
            )
        except (InvalidOperation, ValueError):
            continue
    return [by_day[day] for day in sorted(by_day)[-1320:]]


async def fetch_us_eod(
    subject_id: str,
    as_of: datetime,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[PriceBarV3]:
    """Fetch one bounded snapshot. A failed source never contributes partial rows."""
    match = re.fullmatch(r"(?:XNAS|XNYS):([A-Z][A-Z0-9]{0,9}(?:[.-][A-Z0-9]{1,4})?)", subject_id)
    if not match or as_of.utcoffset() is None or not us_eod_enabled():
        return []
    ticker = match[1].replace(".", "-")
    calendar = exchange_calendars.get_calendar("XNYS")
    end = as_of.astimezone(_NEW_YORK).date()
    first = max(end - timedelta(days=2010), calendar.first_session.date())
    last = min(end, calendar.last_session.date())
    if first > last:
        return []
    sessions = {s.date() for s in calendar.sessions_in_range(first, last)}
    urls = {
        "stooq": f"https://stooq.com/q/d/l/?s={ticker.lower()}.us&i=d",
        "yahoo": f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?range=6y&interval=1d",
    }
    async with httpx.AsyncClient(
        transport=transport,
        timeout=httpx.Timeout(12, connect=5),
        follow_redirects=False,
    ) as client:
        for provider, url in urls.items():
            try:
                data = await _download(client, url)
                rows = _stooq(data) if provider == "stooq" else _yahoo(data, ticker)
                bars = _bars(rows, subject_id, provider, as_of, sessions)
            except (
                httpx.HTTPError,
                TimeoutError,
                csv.Error,
                ValueError,
                TypeError,
                KeyError,
                IndexError,
                AttributeError,
                InvalidOperation,
                RecursionError,
            ):
                continue
            if bars:
                return bars
    return []
