"""Opt-in US end-of-day data for private, unverified development research."""

import asyncio
import csv
import io
import json
import os
import re
from collections.abc import Iterator
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation, localcontext
from hashlib import sha256
from zoneinfo import ZoneInfo

import exchange_calendars
import httpx
import yaml

from stock_assistant.config.yaml_config import load_versioned_config
from stock_assistant.contracts.finance_v3 import PriceBarV3
from stock_assistant.modules.research.finance_math import FINANCE_CONTEXT, SplitEvent, key

SOURCE_ID = "us-eod-market"
PARSER = "us-eod-market.v1"
_LIMIT = 8 * 1024 * 1024
_MAX_BARS = 1460
_NEW_YORK = ZoneInfo("America/New_York")
_FIELDS = ("open", "high", "low", "close", "volume")
_DEFAULT_UA = "StockMarketAgent/0.1 (personal-research; contact=repository-owner)"
_NUMERIC_RE = re.compile(r"[+-]?[0-9]{1,24}(?:\.[0-9]{1,24})?(?:[eE][+-]?[0-9]{1,3})?")


class EodSeries(list[PriceBarV3]):
    """Sealed daily bar list carrying verified split metadata and capture horizon."""

    def __init__(
        self,
        bars: list[PriceBarV3] = (),  # type: ignore[assignment]
        *,
        splits: tuple[SplitEvent, ...] = (),
        captured_day: date | None = None,
        post_cutoff_unadjusted: bool = False,
        gap_reason: str = "",
    ) -> None:
        super().__init__(bars)
        self.splits = splits
        self.captured_day = captured_day or (self[-1].day if self else None)
        self.post_cutoff_unadjusted = post_cutoff_unadjusted
        self.gap_reason = gap_reason


def _user_agent() -> str:
    try:
        policy = load_versioned_config("configs/sources.yaml").data.get("default_http_policy", {})
        agent = str(policy.get("user_agent", "")).strip()
        return agent or _DEFAULT_UA
    except (KeyError, TypeError, ValueError, OSError, AttributeError, yaml.YAMLError):
        return _DEFAULT_UA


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


def _yahoo_price(value: object) -> object:
    if not isinstance(value, Decimal) or not value.is_finite():
        return value
    with localcontext(FINANCE_CONTEXT):
        rounded = value.quantize(Decimal("0.0001"), rounding=ROUND_HALF_EVEN).normalize()
        exponent = rounded.as_tuple().exponent
        if isinstance(exponent, int) and exponent > 0:
            return rounded.quantize(Decimal(1))
        return rounded


def _yahoo_payload(
    data: bytes, ticker: str, as_of: datetime
) -> tuple[list[tuple[date, list[object]]], tuple[SplitEvent, ...]]:
    chart = json.loads(data, parse_float=Decimal)["chart"]
    if chart.get("error"):
        return [], ()
    result = chart["result"][0]
    meta = result.get("meta", {})
    if meta.get("currency", "USD") != "USD" or meta.get("symbol", ticker) != ticker:
        return [], ()
    cutoff_day = as_of.astimezone(_NEW_YORK).date()
    splits: dict[date, SplitEvent] = {}
    raw_splits = (result.get("events") or {}).get("splits") or {}
    if isinstance(raw_splits, dict):
        for item in raw_splits.values():
            if not isinstance(item, dict):
                continue
            stamp = item.get("date")
            if type(stamp) is not int:
                continue
            try:
                split_day = datetime.fromtimestamp(stamp, _NEW_YORK).date()
                num = _decimal(item.get("numerator"))
                den = _decimal(item.get("denominator"))
            except (OSError, OverflowError, ValueError, InvalidOperation):
                continue
            if num <= 0 or den <= 0 or num == den or split_day > cutoff_day:
                continue
            splits[split_day] = SplitEvent(split_day, num, den)
    rows_out: list[tuple[date, list[object]]] = []
    indicators = (result.get("indicators") or {}).get("quote") or []
    timestamps = result.get("timestamp") or []
    if indicators and isinstance(timestamps, list):
        quote = indicators[0]
        for i, stamp in enumerate(timestamps):
            if type(stamp) is not int:
                continue
            try:
                day = datetime.fromtimestamp(stamp, _NEW_YORK).date()
                raw_values = [quote[name][i] for name in _FIELDS]
                values = [*(_yahoo_price(v) for v in raw_values[:4]), raw_values[4]]
            except (IndexError, KeyError, TypeError, OSError, OverflowError, ValueError):
                continue
            rows_out.append((day, values))
    ordered_splits = tuple(splits[d] for d in sorted(splits))
    return rows_out, ordered_splits


def _yahoo(data: bytes, ticker: str) -> Iterator[tuple[date, list[object]]]:
    rows_out, _ = _yahoo_payload(data, ticker, datetime.max.replace(tzinfo=UTC))
    return iter(rows_out)


def _decimal(value: object, *, round_volume: bool = False) -> Decimal:
    if not isinstance(value, (str, int, Decimal)) or isinstance(value, bool):
        raise ValueError("invalid daily quote")
    if isinstance(value, str):
        text = value.strip()
        if not _NUMERIC_RE.fullmatch(text):
            raise ValueError("invalid daily quote")
        number = Decimal(text)
    else:
        number = Decimal(value)
    if not number.is_finite() or not -24 <= number.adjusted() <= 24:
        raise ValueError("invalid daily quote")
    with localcontext(FINANCE_CONTEXT):
        if round_volume:
            if number < 0:
                raise ValueError("invalid daily quote")
            integral = number.to_integral_value(rounding=ROUND_HALF_EVEN).quantize(Decimal(1))
            if number > 0 and integral == 0:
                raise ValueError("invalid daily quote")
            return integral
        # Normalize scientific-notation strings (e.g. 1.5e2) to plain fixed-point representation.
        exponent = number.as_tuple().exponent
        if isinstance(exponent, int) and exponent > 0:
            return number.quantize(Decimal(1))
        return number


def _is_contiguous(bars: list[PriceBarV3], valid_sessions: set[date]) -> bool:
    if not bars:
        return False
    first_day = bars[0].day
    last_day = bars[-1].day
    expected = {d for d in valid_sessions if first_day <= d <= last_day}
    return {b.day for b in bars} == expected


def _bars(
    rows: Iterator[tuple[date, list[object]]],
    subject: str,
    provider: str,
    as_of: datetime,
    sessions: set[date],
    all_sessions: set[date] | None = None,
) -> EodSeries:
    by_day: dict[date, PriceBarV3] = {}
    universe = all_sessions if all_sessions is not None else sessions
    max_captured: date | None = None
    for day, values in rows:
        if day not in universe:
            continue
        try:
            o, h, low, c = (_decimal(v) for v in values[:4])
            volume = _decimal(values[4], round_volume=True)
            close_utc = datetime.combine(day, time(16), _NEW_YORK).astimezone(UTC)
            evidence = "bar:" + key(PARSER, provider, subject, day, o, h, low, c, volume)
            # The public contract validates the OHLC envelope and integral share volume.
            bar = PriceBarV3(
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
        except (InvalidOperation, ValueError, IndexError):
            continue
        if max_captured is None or day > max_captured:
            max_captured = day
        if day in sessions and close_utc <= as_of:
            by_day[day] = bar
    selected = [by_day[day] for day in sorted(by_day)[-_MAX_BARS:]]
    return EodSeries(selected, captured_day=max_captured)


_FETCH_ERRORS = (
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
)


async def fetch_us_eod(
    subject_id: str,
    as_of: datetime,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[PriceBarV3]:
    """Fetch one bounded snapshot. Falls back when primary is unavailable or gapped."""
    match = re.fullmatch(r"(?:XNAS|XNYS):([A-Z][A-Z0-9]{0,9}(?:[.-][A-Z0-9]{1,4})?)", subject_id)
    if not match or as_of.utcoffset() is None or not us_eod_enabled():
        return EodSeries()
    ticker = match[1].replace(".", "-")
    calendar = exchange_calendars.get_calendar("XNYS")
    end = as_of.astimezone(_NEW_YORK).date()
    first = max(end - timedelta(days=2192), calendar.first_session.date())
    last = min(end, calendar.last_session.date())
    if first > last:
        return EodSeries()
    sessions = {s.date() for s in calendar.sessions_in_range(first, last)}
    valid_sessions = {
        d for d in sessions if datetime.combine(d, time(16), _NEW_YORK).astimezone(UTC) <= as_of
    }
    horizon = min(
        max(last, datetime.now(UTC).astimezone(_NEW_YORK).date()), calendar.last_session.date()
    )
    all_sessions = (
        {s.date() for s in calendar.sessions_in_range(first, horizon)}
        if horizon >= first
        else sessions
    )
    stooq_url = f"https://stooq.com/q/d/l/?s={ticker.lower()}.us&i=d"
    yahoo_url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}"
        "?range=6y&interval=1d&events=splits"
    )
    async with httpx.AsyncClient(
        transport=transport,
        timeout=httpx.Timeout(12, connect=5),
        follow_redirects=False,
        headers={"User-Agent": _user_agent()},
    ) as client:
        stooq_bars = EodSeries()
        try:
            stooq_data = await _download(client, stooq_url)
            stooq_bars = _bars(
                _stooq(stooq_data), subject_id, "stooq", as_of, sessions, all_sessions
            )
        except _FETCH_ERRORS:
            stooq_bars = EodSeries()

        stooq_contiguous = _is_contiguous(stooq_bars, valid_sessions)
        yahoo_bars = EodSeries()
        yahoo_splits: tuple[SplitEvent, ...] = ()
        try:
            yahoo_data = await _download(client, yahoo_url)
            yahoo_rows, yahoo_splits = _yahoo_payload(yahoo_data, ticker, as_of)
            if not stooq_contiguous:
                yahoo_bars = _bars(
                    iter(yahoo_rows), subject_id, "yahoo", as_of, sessions, all_sessions
                )
        except _FETCH_ERRORS:
            yahoo_bars = EodSeries()

        if stooq_contiguous:
            return EodSeries(
                stooq_bars,
                splits=yahoo_splits,
                captured_day=stooq_bars.captured_day,
            )
        if yahoo_bars and (
            _is_contiguous(yahoo_bars, valid_sessions) or len(yahoo_bars) >= len(stooq_bars)
        ):
            return EodSeries(
                yahoo_bars,
                splits=yahoo_splits,
                captured_day=yahoo_bars.captured_day,
            )
        if stooq_bars:
            return EodSeries(
                stooq_bars,
                splits=yahoo_splits,
                captured_day=stooq_bars.captured_day,
            )
    return EodSeries()
