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
    start = date(2019, 9, 1)
    days = [start + timedelta(days=n) for n in range((date(2025, 7, 6) - start).days + 1)]
    prices = "".join(f"{d},10,12,9,11,500\n" for d in reversed(days))
    latest = "11.5"
    expected_ua = eod.load_versioned_config("configs/sources.yaml").data["default_http_policy"][
        "user_agent"
    ]

    def primary(request: httpx.Request) -> httpx.Response:
        assert request.headers["User-Agent"] == expected_ua
        if request.url.host == "query1.finance.yahoo.com":
            return httpx.Response(404)
        assert str(request.url) == "https://stooq.com/q/d/l/?s=brk-b.us&i=d"
        assert request.extensions["timeout"]["connect"] == 5
        assert request.extensions["timeout"]["read"] == 12
        return httpx.Response(200, text=_HEADER + prices + f"2025-07-07,10,12,9,{latest},500\n")

    transport = httpx.MockTransport(primary)
    bars = await eod.fetch_us_eod("XNYS:BRK.B", _CUTOFF, transport=transport)
    expected = exchange_calendars.get_calendar("XNYS").sessions_in_range(start, _CUTOFF.date())
    assert len(bars) == 1460
    assert [b.day for b in bars] == [d.date() for d in expected[-1460:]]
    assert bars[-1].known_at == _CUTOFF
    assert bars[-1].close == Decimal("11.5")
    assert bars[-1].evidence_ids[0].startswith("bar:")
    assert bars[-2].day == date(2025, 7, 3)
    assert bars[0].day < date(2020, 1, 1)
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
    expected_ua = eod.load_versioned_config("configs/sources.yaml").data["default_http_policy"][
        "user_agent"
    ]

    def send(request: httpx.Request) -> httpx.Response:
        assert request.headers["User-Agent"] == expected_ua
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
        "https://query1.finance.yahoo.com/v8/finance/chart/BRK-B?range=6y&interval=1d&events=splits",
    ]
    assert [b.day for b in bars] == [date(2025, 7, 3)]
    assert bars[0].close == Decimal("1.1")
    assert bars[0].volume == 0


async def test_stooq_scientific_and_fractional_volumes_and_gapped_fallback_to_yahoo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(_FLAG, "true")
    expected_ua = eod.load_versioned_config("configs/sources.yaml").data["default_http_policy"][
        "user_agent"
    ]
    # Part 1: Contiguous Stooq CSV with fractional and scientific split-adjusted volumes
    # plus Yahoo split events captured alongside.
    split_ts_2021 = int(datetime(2021, 7, 20, 14, tzinfo=UTC).timestamp())
    split_ts_2024 = int(datetime(2024, 6, 10, 14, tzinfo=UTC).timestamp())
    future_split_ts = int(datetime(2025, 8, 1, 14, tzinfo=UTC).timestamp())

    def contiguous_stooq(request: httpx.Request) -> httpx.Response:
        assert request.headers["User-Agent"] == expected_ua
        if request.url.host == "stooq.com":
            # 2025-07-01, 2025-07-02, 2025-07-03, (July 4 closed), 2025-07-07 -> contiguous XNYS!
            csv_body = (
                _HEADER
                + "2025-07-01,100,105,99,102,12345678.5\n"
                + "2025-07-02,102,106,101,104,12345679.5\n"
                + "2025-07-03,104,108,103,107,1.54e+09\n"
                + "2025-07-07,107,110,106,109,987654.25\n"
            )
            return httpx.Response(200, text=csv_body)
        result = {
            "meta": {"currency": "USD", "symbol": "NVDA"},
            "timestamp": [],
            "events": {
                "splits": {
                    str(split_ts_2021): {"date": split_ts_2021, "numerator": 4, "denominator": 1},
                    str(split_ts_2024): {"date": split_ts_2024, "numerator": 10, "denominator": 1},
                    str(future_split_ts): {
                        "date": future_split_ts,
                        "numerator": 2,
                        "denominator": 1,
                    },
                }
            },
            "indicators": {"quote": [{}]},
        }
        return httpx.Response(200, json={"chart": {"result": [result], "error": None}})

    bars = await eod.fetch_us_eod(
        "XNAS:NVDA", _CUTOFF, transport=httpx.MockTransport(contiguous_stooq)
    )
    assert [b.day for b in bars] == [
        date(2025, 7, 1),
        date(2025, 7, 2),
        date(2025, 7, 3),
        date(2025, 7, 7),
    ]
    # HALF_EVEN rounding + plain fixed-point integral serialization
    assert [b.volume for b in bars] == [
        Decimal(12345678),
        Decimal(12345680),
        Decimal(1540000000),
        Decimal(987654),
    ]
    assert "e" not in str(bars[2].volume).lower()
    splits = getattr(bars, "splits", ())
    assert [(s.day, s.numerator, s.denominator) for s in splits] == [
        (date(2021, 7, 20), Decimal(4), Decimal(1)),
        (date(2024, 6, 10), Decimal(10), Decimal(1)),
    ]

    # Part 2: Discontinuous Stooq series (missing interior XNYS trading day 2025-07-02)
    # must fall back to contiguous Yahoo Chart v8 series!
    def gapped_stooq_then_yahoo(request: httpx.Request) -> httpx.Response:
        assert request.headers["User-Agent"] == expected_ua
        if request.url.host == "stooq.com":
            return httpx.Response(
                200,
                text=(
                    _HEADER
                    + "2025-07-01,100,105,99,102,1000\n"
                    # 2025-07-02 missing!
                    + "2025-07-03,104,108,103,107,1000\n"
                    + "2025-07-07,107,110,106,109,1000\n"
                ),
            )
        yahoo_days = [datetime(2025, 7, d, 14, tzinfo=UTC) for d in (1, 2, 3, 7)]
        quote = {
            "open": [100, 102, 104, 107],
            "high": [105, 106, 108, 110],
            "low": [99, 101, 103, 106],
            "close": [102, 104, 107, 109],
            "volume": [5000, 6000, 7000, 8000],
        }
        result = {
            "meta": {"currency": "USD", "symbol": "NVDA"},
            "timestamp": [int(d.timestamp()) for d in yahoo_days],
            "events": {
                "splits": {
                    str(split_ts_2024): {"date": split_ts_2024, "numerator": 10, "denominator": 1}
                }
            },
            "indicators": {"quote": [quote]},
        }
        return httpx.Response(200, json={"chart": {"result": [result], "error": None}})

    fallback_bars = await eod.fetch_us_eod(
        "XNAS:NVDA", _CUTOFF, transport=httpx.MockTransport(gapped_stooq_then_yahoo)
    )
    assert [b.day for b in fallback_bars] == [
        date(2025, 7, 1),
        date(2025, 7, 2),
        date(2025, 7, 3),
        date(2025, 7, 7),
    ]
    assert [b.volume for b in fallback_bars] == [5000, 6000, 7000, 8000]
    assert len(getattr(fallback_bars, "splits", ())) == 1


async def test_market_both_sources_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_FLAG, "TRUE")
    transport = httpx.MockTransport(lambda _: httpx.Response(200, text="<html>unavailable"))
    assert not await eod.fetch_us_eod("XNAS:NVDA", _CUTOFF, transport=transport)


async def test_yahoo_float32_price_noise_rounds_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_FLAG, "true")
    ts = int(datetime(2025, 7, 3, 14, tzinfo=UTC).timestamp())
    payload = {
        "chart": {
            "result": [
                {
                    "meta": {"currency": "USD", "symbol": "NVDA"},
                    "timestamp": [ts],
                    "indicators": {
                        "quote": [
                            {
                                "open": [137.69000244140625],
                                "high": [141.72000122070312],
                                "low": [134.57000732421875],
                                "close": [141.22000122070312],
                                "volume": [377201600],
                            }
                        ]
                    },
                }
            ],
            "error": None,
        }
    }

    def responder(request: httpx.Request) -> httpx.Response:
        if request.url.host == "stooq.com":
            return httpx.Response(200, text="No data")
        return httpx.Response(200, json=payload)

    bars = await eod.fetch_us_eod("XNAS:NVDA", _CUTOFF, transport=httpx.MockTransport(responder))
    assert len(bars) == 1
    assert str(bars[0].open) == "137.69"
    assert str(bars[0].high) == "141.72"
    assert str(bars[0].low) == "134.57"
    assert str(bars[0].close) == "141.22"
