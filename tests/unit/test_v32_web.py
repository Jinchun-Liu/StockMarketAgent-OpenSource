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


async def test_four_quadrant_stale_lease_and_closed_client_leave_zero_reserved_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When Q1 triggers StaleLease mid-flight, 0 reservations remain in RESERVED."""
    from decimal import Decimal
    from unittest.mock import MagicMock
    from uuid import uuid4

    from stock_assistant.platform.db import v3_worker
    from stock_assistant.platform.db.research_v3 import StaleLease
    from stock_assistant.platform.llm.openai_responses import OpenAIResponsesAdapter, PriceTable

    prices = PriceTable(
        "astra-6.3-units-v1",
        Decimal("2.50"),
        Decimal("10.00"),
        Decimal("0.50"),
    )

    # Case A: Exact Audit [P1-1] reproduction via v3_worker._planner where repo.checkpoint
    # raises StaleLease on Quadrant 1's settlement while Quadrants 2..4 are in flight.
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-offline-only")
    ledger_a: dict[str, str] = {}
    q1_settled = asyncio.Event()

    repo = MagicMock()

    async def reserve_budget(_lease, key, _amount):
        ledger_a[key] = "RESERVED"
        return True

    async def budget(_owner, _sid):
        return MagicMock(warning_80pct=False)

    async def settle_budget(_lease, key, amount):
        assert key in ledger_a
        ledger_a[key] = f"SETTLED({amount})"

    async def hold_budget(_lease, key):
        assert key in ledger_a
        ledger_a[key] = "AMBIGUOUS_HOLD"

    settle_checkpoints = 0

    async def checkpoint(_lease, _data, kind, _summary):
        nonlocal settle_checkpoints
        if kind == "status_changed":
            settle_checkpoints += 1
            if settle_checkpoints == 1:
                q1_settled.set()
                raise StaleLease("session paused while sibling quadrants in flight")

    repo.reserve_budget = AsyncMock(side_effect=reserve_budget)
    repo.budget = AsyncMock(side_effect=budget)
    repo.settle_budget = AsyncMock(side_effect=settle_budget)
    repo.hold_ambiguous_budget = AsyncMock(side_effect=hold_budget)
    repo.checkpoint = AsyncMock(side_effect=checkpoint)

    req = question(as_of=None).model_copy(
        update={"source_policy": "authorized_all", "depth": "standard"}
    )
    grants = PERMISSIONS.model_copy(update={"allow_governed_web": True})
    lease = MagicMock()
    lease.principal.actor_id = "owner"
    lease.session.session_id = uuid4()
    lease.session.run_id = uuid4()
    lease.session.model_mode = "live_astra"
    lease.session.request = req
    lease.checkpoint = {
        "price_table_version": "astra-6.3-units-v1",
        "model_id": "gpt-6.3-astra",
        "effort": "high",
    }

    planner = await v3_worker._planner(repo, lease, grants)
    assert isinstance(planner, OpenAIResponsesAdapter)

    async def transport_a(request: httpx.Request) -> httpx.Response:
        prompt = json.loads(request.content)["instructions"]
        if "historical_cycles" not in prompt:
            await q1_settled.wait()
            await asyncio.sleep(0.01)
        return _result(2, "q")

    planner.transport = httpx.MockTransport(transport_a)
    citations = await planner.collect_web(
        Runtime(req, grants, [], None, None, None, ()), monotonic() + 5
    )
    assert len(ledger_a) == 4
    assert "RESERVED" not in ledger_a.values()
    assert all(val.startswith("SETTLED(") for val in ledger_a.values())
    assert citations

    # Case B: Unhandled StaleLease raised inside Q4 (after all 4 quadrants reserved) while
    # sibling tasks are inside client.post / RuntimeError -> AsyncClient waits for cancellation
    # & reconciliation before closing, leaving 0 RESERVED entries!
    ledger_b: dict[str, str] = {}
    in_post = asyncio.Event()

    async def reserve_b(_amount: Decimal) -> str:
        cid = f"res_{len(ledger_b) + 1}"
        ledger_b[cid] = "RESERVED"
        return cid

    async def settle_b(cid: str, amount: Decimal) -> None:
        ledger_b[cid] = f"SETTLED({amount})"

    async def hold_b(cid: str) -> None:
        ledger_b[cid] = "AMBIGUOUS_HOLD"

    post_slot = 0

    async def transport_b(_request: httpx.Request) -> httpx.Response:
        nonlocal post_slot
        post_slot += 1
        slot = post_slot
        if slot == 1:
            in_post.set()
            await asyncio.sleep(10)
        if slot == 2:
            raise RuntimeError("Cannot send a request, as the client has been closed.")
        if slot == 3:
            return _result(2, "ok")
        await in_post.wait()
        raise StaleLease("fenced out mid-quadrant")

    adapter_b = OpenAIResponsesAdapter(
        api_key="sk-test-offline-only",
        reserve=reserve_b,
        settle=settle_b,
        hold=hold_b,
        prices=prices,
        transport=httpx.MockTransport(transport_b),
    )
    rt_b = Runtime(req, grants, [], None, None, None, ())
    with pytest.raises(StaleLease):
        await adapter_b.collect_web(rt_b, monotonic() + 5)
    assert len(ledger_b) == 4
    assert "RESERVED" not in ledger_b.values()
    assert "SETTLED(0)" in ledger_b.values()
    assert "AMBIGUOUS_HOLD" in ledger_b.values()


def test_clean_web_fragment_strips_markdown_links_and_table_noise() -> None:
    from stock_assistant.platform.llm.openai_responses import _clean_web_fragment

    dirty = (
        "## 二、 为什么长期看好? |---|---| **关税侵蚀利润:** "
        "资本开支仍重点投入GPU ([nvidianews.nvidia.com](https://nvidianews.nvidia.com/foo) "
        "详见 ([investing.com]("
    )
    cleaned = _clean_web_fragment(dirty)
    assert "([" not in cleaned
    assert "https://" not in cleaned
    assert "|---|" not in cleaned
    assert "##" not in cleaned
    assert "**" not in cleaned
    assert "资本开支仍重点投入GPU" in cleaned
