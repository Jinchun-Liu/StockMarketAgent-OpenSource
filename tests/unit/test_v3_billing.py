"""Paid transport fault boundaries. No network request leaves the mock transport."""

from decimal import Decimal
from time import monotonic
from unittest.mock import AsyncMock

import httpx
import pytest

from stock_assistant.platform.llm.openai_responses import (
    OpenAIResponsesAdapter,
    PriceTable,
    ProviderFailure,
)


def adapter() -> OpenAIResponsesAdapter:
    return OpenAIResponsesAdapter(
        api_key="mocked",
        prices=PriceTable("test", Decimal(2), Decimal(5), Decimal(1)),
        reserve=AsyncMock(side_effect=["first", "second", "third"]),
        settle=AsyncMock(),
        hold=AsyncMock(),
    )


@pytest.mark.parametrize("details", [{}, {"cached_tokens": 1}, {"cached_tokens": -1}, []])
async def test_confirmed_overrun_settles_exactly_and_malformed_usage_holds(details):
    model = adapter()
    usage = {"input_tokens": 100_000, "output_tokens": 2, "input_tokens_details": details}
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"usage": usage}))
    async with httpx.AsyncClient(transport=transport) as client:
        if not isinstance(details, dict) or details.get("cached_tokens", 0) < 0:
            with pytest.raises(ProviderFailure, match="AMBIGUOUS_HOLD"):
                await model._send(client, AsyncMock(), {}, monotonic() + 5)
            model.hold.assert_awaited_once_with("first")
            model.settle.assert_not_awaited()
            return
        await model._send(client, AsyncMock(), {}, monotonic() + 5)
    actual = Decimal("0.200009") if details else Decimal("0.200010")
    assert actual > model.reserve.await_args.args[0]
    model.settle.assert_awaited_once_with("first", actual)
    model.hold.assert_not_awaited()


@pytest.mark.parametrize("error", [httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout])
async def test_n04a01_provably_unsent_releases_before_retry(error, monkeypatch):
    waits = AsyncMock()
    monkeypatch.setattr("stock_assistant.platform.llm.openai_responses.asyncio.sleep", waits)
    model = adapter()
    calls = []

    def send(request):
        calls.append(request)
        if len(calls) == 1:
            raise error("not transmitted")
        return httpx.Response(200, json={"usage": {"input_tokens": 10, "output_tokens": 2}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
        await model._send(client, AsyncMock(), {"input": "test"}, monotonic() + 5)
    assert model.retries == 1 and len(calls) == 2
    waits.assert_awaited_once_with(0.5)
    model.hold.assert_not_awaited()
    assert [c.args for c in model.settle.await_args_list] == [
        ("first", Decimal(0)),
        ("second", Decimal("0.00003")),
    ]


@pytest.mark.parametrize(
    "error",
    [
        httpx.ReadError,
        httpx.RemoteProtocolError,
        httpx.WriteError,
        ConnectionResetError,
        TimeoutError,
        httpx.ReadTimeout,
        httpx.WriteTimeout,
    ],
)
async def test_n04a01_uncertain_delivery_holds_without_reissue(error, monkeypatch):
    waits = AsyncMock()
    monkeypatch.setattr("stock_assistant.platform.llm.openai_responses.asyncio.sleep", waits)
    model = adapter()
    received = []

    def send(request):
        received.append(request.content)
        raise error("response lost after acceptance")

    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
        with pytest.raises(ProviderFailure, match="AMBIGUOUS_HOLD"):
            await model._send(client, AsyncMock(), {"input": "test"}, monotonic() + 5)
    assert model.retries == 0 and len(received) == 1
    waits.assert_not_awaited()
    model.reserve.assert_awaited_once()
    model.hold.assert_awaited_once_with("first")
    model.settle.assert_not_awaited()


@pytest.mark.parametrize("cached", [None, False, "1", 1.5])
async def test_nullable_cache_only_accepts_null_as_zero(cached):
    model = adapter()
    assert (model.timeout, model.max_output_tokens) == (220.0, 12288)
    usage = {
        "input_tokens": 100,
        "output_tokens": 2,
        "input_tokens_details": {"cached_tokens": cached},
    }
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"usage": usage}))
    async with httpx.AsyncClient(transport=transport) as client:
        if cached is None:
            await model._send(client, AsyncMock(), {}, monotonic() + 5)
            model.settle.assert_awaited_once_with("first", Decimal("0.000210"))
            model.hold.assert_not_awaited()
        else:
            with pytest.raises(ProviderFailure, match="AMBIGUOUS_HOLD"):
                await model._send(client, AsyncMock(), {}, monotonic() + 5)
            model.hold.assert_awaited_once_with("first")
