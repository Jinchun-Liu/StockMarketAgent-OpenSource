"""Native web calls use the same authorization and billing path as report generation."""

import asyncio
import json
from time import monotonic
from unittest.mock import AsyncMock

import httpx
import pytest
from tests.unit.test_v3_harness import PERMISSIONS, make_adapter, question, response

from stock_assistant.modules.research.v3_harness_runtime import Runtime
from stock_assistant.platform.llm.openai_responses import ProviderFailure, _parse_output


def _runtime(depth):
    req = question(as_of=None).model_copy(
        update={"source_policy": "authorized_all", "depth": depth}
    )
    grants = PERMISSIONS.model_copy(update={"allow_governed_web": True})
    return Runtime(req, grants, [], None, None, None, ())


def _result(count, slot):
    annotations = [
        dict(
            type="url_citation",
            title="行业线索",
            start_index=0,
            end_index=6,
            url=f"https://www.reuters.com/{path}?utm_source={slot}#fragment",
        )
        for path in ("shared", slot)
    ]
    return response(
        [
            *[dict(type="web_search_call", id=f"ws_{slot}_{i}") for i in range(count)],
            dict(
                type="message",
                content=[dict(type="output_text", text="客户需求回暖", annotations=annotations)],
            ),
        ]
    )


@pytest.mark.parametrize(
    "depth,rounds,limit", [("quick", 2, 3), ("standard", 4, 3), ("deep", 4, 5)]
)
async def test_concurrent_quadrants_have_independent_reservations(depth, rounds, limit):
    events = []
    prompts = []
    started = asyncio.Event()

    async def handler(request):
        payload = json.loads(request.content)
        assert payload["max_tool_calls"] == limit
        assert payload["tools"] == [{"type": "web_search"}] and not payload["store"]
        prompts.append(payload["instructions"])
        slot = len(prompts)
        if slot == rounds:
            assert [event for event, _ in events] == ["reserved"] * rounds
            started.set()
        await started.wait()
        return _result(limit, slot)

    adapter = make_adapter(handler, events)
    runtime = _runtime(depth)
    rows = await adapter.collect_web(runtime, monotonic() + 5)
    assert adapter.web_search_calls == rounds * limit
    assert adapter.rounds == rounds and not adapter.web_gaps
    assert [event for event, _ in events[rounds:]] == ["settled"] * rounds
    assert len({row.url for row in rows}) == len(rows) == rounds + 1
    assert rows[0].url == "https://www.reuters.com/shared"
    assert "historical_cycles" in rows[0].excerpt
    assert all("客户需求回暖" in row.excerpt and len(row.excerpt) <= 480 for row in rows)
    for name in (
        "historical_cycles",
        "recent_earnings_guidance",
        "ecosystem_capex_competition",
        "bear_thesis_macro_policy",
    ):
        assert sum(name in prompt for prompt in prompts) == 1
        assert any(name in row.excerpt for row in rows)


async def test_missing_budget_and_uncertain_delivery_keep_completed_quadrants():
    events = []

    async def handler(request):
        prompt = json.loads(request.content)["instructions"]
        if "recent_earnings_guidance" in prompt:
            raise httpx.ReadTimeout("ambiguous provider response")
        return _result(2, "cycle" if "historical_cycles" in prompt else "ecosystem")

    adapter = make_adapter(handler, events)
    adapter.reserve = AsyncMock(side_effect=["cycle", "recent", "ecosystem", ""])
    runtime = _runtime("standard")
    rows = await adapter.collect_web(runtime, monotonic() + 5)
    assert len(rows) == 3 and adapter.web_search_calls == 4
    assert sorted(event for event, _ in events) == ["hold", "settled", "settled"]
    assert ("hold", "recent") in events
    assert len(adapter.web_gaps) == 2 and runtime.gaps == adapter.web_gaps
    assert any("recent_earnings_guidance (AMBIGUOUS_HOLD)" in gap for gap in runtime.gaps)
    assert any("bear_thesis_macro_policy (budget)" in gap for gap in runtime.gaps)
    assert not await adapter.collect_web(runtime, monotonic() + 5)
    assert adapter.reserve.await_count == 4


async def test_incomplete_response_counts_paid_searches_without_exposing_its_metadata():
    def handler(request):
        if "historical_cycles" in json.loads(request.content)["instructions"]:
            return _result(2, "cycle")
        return httpx.Response(200, json={**_result(3, "failed").json(), "status": "incomplete"})

    events = []
    adapter = make_adapter(handler, events)
    rows = await adapter.collect_web(_runtime("quick"), monotonic() + 5)
    assert adapter.web_search_calls == 5
    assert len(rows) == 2 and all("failed" not in row.url for row in rows)
    assert len(adapter.web_gaps) == 1 and "incomplete" in adapter.web_gaps[0]
    assert [event for event, _ in events].count("settled") == 2


def test_over_limit_search_turn_rejected_before_accepting_any_citations():
    rows = []
    with pytest.raises(ProviderFailure, match="invalid_output"):
        _parse_output(_result(6, "deep").json(), rows, search_limit=5)
    assert not rows
