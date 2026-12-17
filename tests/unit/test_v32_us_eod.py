"""Offline source admission, fallback, PIT and size boundaries for US daily quotes."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import exchange_calendars
import httpx
import pytest

from stock_assistant.platform.sources import us_eod_market as eod

_FLAG = "V3_DEV_MARKET_PRICE_ENABLED"
_CUTOFF = datetime(2025, 7, 7, 20, tzinfo=UTC)
_HEADER = "Date,Open,High,Low,Close,Volume\n"


async def test_market_display_not_granted_without_both_gates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected(request: httpx.Request) -> httpx.Response:
        pytest.fail(f"unexpected market request to {request.url.host}")

    transport = httpx.MockTransport(unexpected)
    monkeypatch.delenv(_FLAG, raising=False)
    assert not eod.us_eod_enabled()
    assert not await eod.fetch_us_eod("XNAS:NVDA", _CUTOFF, transport=transport)
    monkeypatch.setenv(_FLAG, "on")
    assert not eod.us_eod_enabled()
    monkeypatch.setenv(_FLAG, "  yeS ")
    assert eod.us_eod_enabled()
    for subject in ("XSHG:600000", "XNYS:BRK.B?a", "XNAS:../foo"):
        assert not await eod.fetch_us_eod(subject, _CUTOFF, transport=transport)
    rows = eod.load_versioned_config("configs/sources.yaml").data["sources"]
    row = next(r for r in rows if r["id"] == "us-eod-market")
    with monkeypatch.context() as patch:
        patch.setitem(row["data_rights"], "redistribution_allowed", True)
        assert not eod.us_eod_enabled()
        assert not await eod.fetch_us_eod("XNAS:NVDA", _CUTOFF, transport=transport)
    monkeypatch.setitem(row, "enabled", False)
    assert not eod.us_eod_enabled()


async def test_daily_history_five_years_order_limit_and_revisions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(_FLAG, "true")
    start = date(2019, 12, 1)
    days = [start + timedelta(days=n) for n in range(2060)]
    prices = "".join(f"{d},10,12,9,11,500\n" for d in reversed(days))
    latest = "11.5"

    def primary(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://stooq.com/q/d/l/?s=brk-b.us&i=d"
        assert request.extensions["timeout"]["connect"] == 5
        assert request.extensions["timeout"]["read"] == 12
        return httpx.Response(200, text=_HEADER + prices + f"2025-07-07,10,12,9,{latest},500\n")

    transport = httpx.MockTransport(primary)
    bars = await eod.fetch_us_eod("XNYS:BRK.B", _CUTOFF, transport=transport)
    expected = exchange_calendars.get_calendar("XNYS").sessions_in_range(start, _CUTOFF.date())
    assert [b.day for b in bars] == [d.date() for d in expected[-1320:]]
    assert bars[-1].known_at == _CUTOFF
    assert bars[-1].close == Decimal("11.5")
    assert bars[-1].evidence_ids[0].startswith("bar:")
    assert bars[-2].day == date(2025, 7, 3)
    assert bars[0].day < date(2020, 7, 7)
    latest = "11.6"
    revised = await eod.fetch_us_eod("XNYS:BRK.B", _CUTOFF, transport=transport)
    assert revised[:-1] == bars[:-1]
    assert revised[-1].evidence_ids != bars[-1].evidence_ids


@pytest.mark.parametrize("failure", ["timeout", "rate", "empty", "oversize", "invalid"])
async def test_yahoo_fallback_and_new_york_session_cutoff(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    monkeypatch.setenv(_FLAG, "1")
    requests: list[str] = []

    def send(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        if request.url.host == "stooq.com":
            if failure == "timeout":
                raise httpx.ReadTimeout("offline test")
            if failure == "rate":
                return httpx.Response(429)
            if failure == "oversize":
                return httpx.Response(
                    200,
                    content=(_HEADER + "2025-07-01,1,2,1,2,0\n").encode()
                    + b" " * (8 * 1024 * 1024),
                )
            if failure == "invalid":
                return httpx.Response(
                    200,
                    text=_HEADER
                    + "".join(
                        f"2025-07-02,{row}\n"
                        for row in (
                            "0,2,1,1,1",
                            "2,1,1,2,1",
                            "1,2,2,2,1",
                            "1,2,1,2,-1",
                            "1,2,1,2,0.1",
                            "NaN,2,1,2,1",
                            "1,2,1,2,Infinity",
                        )
                    ),
                )
            return httpx.Response(200, text="No data")
        dates = [datetime(2025, 7, day, 14, tzinfo=UTC) for day in (2, 3, 4, 5, 7)]
        quote = {
            "open": [1] * 5,
            "high": [2] * 5,
            "low": [1] * 5,
            "close": [None, 1.1, 2, 2, 2],
            "volume": [0] * 5,
        }
        result = {
            "meta": {"currency": "USD", "symbol": "BRK-B"},
            "timestamp": [int(d.timestamp()) for d in dates],
            "indicators": {"quote": [quote]},
        }
        return httpx.Response(200, json={"chart": {"result": [result], "error": None}})

    bars = await eod.fetch_us_eod(
        "XNYS:BRK.B", _CUTOFF - timedelta(seconds=1), transport=httpx.MockTransport(send)
    )
    assert requests == [
        "https://stooq.com/q/d/l/?s=brk-b.us&i=d",
        "https://query1.finance.yahoo.com/v8/finance/chart/BRK-B?range=6y&interval=1d",
    ]
    assert [b.day for b in bars] == [date(2025, 7, 3)]
    assert bars[0].close == Decimal("1.1")
    assert bars[0].volume == 0


async def test_market_both_sources_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_FLAG, "TRUE")
    transport = httpx.MockTransport(lambda _: httpx.Response(200, text="<html>unavailable"))
    assert not await eod.fetch_us_eod("XNAS:NVDA", _CUTOFF, transport=transport)
