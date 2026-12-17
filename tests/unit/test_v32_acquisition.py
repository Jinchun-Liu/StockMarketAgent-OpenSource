"""Exercise the paid-search fence and market ownership without live providers."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from stock_assistant.contracts import research_v3 as v
from stock_assistant.contracts.finance_v3 import PriceBarV3
from stock_assistant.modules.research.v3_harness import run_research
from stock_assistant.platform.db import v3_acquisition as acquisition
from stock_assistant.platform.db import v3_eod, v3_snapshots
from stock_assistant.platform.sources import us_eod_market as eod

AT = datetime(2025, 1, 3, 21, tzinfo=UTC)
SUBJECT = "XNAS:NVDA"


def _request():
    return v.ResearchRequestCreateV3(
        schema_version="3.0",
        question="英伟达历史估值",
        source_policy="authorized_all",
        as_of=AT,
        subjects=[
            v.ResearchSubjectRefV3(
                schema_version="3.0", kind="instrument", ref=SUBJECT, display_name="英伟达"
            )
        ],
    )


def _permissions():
    return v.V3PermissionSet(
        schema_version="3.0",
        allow_external_model_export=False,
        allow_governed_web=False,
        allow_raw_disclosure_text=False,
        enabled_plugin_ids=["financials-market", "report-delivery"],
    )


def _bar():
    return PriceBarV3(
        schema_version="3.1",
        day=AT.date(),
        known_at=AT,
        open=Decimal(10),
        high=Decimal(12),
        low=Decimal(9),
        close=Decimal(11),
        volume=Decimal(200),
        incomplete=False,
        evidence_ids=["bar:daily"],
        calculation_id="bar:close",
        event_ids=[],
    )


def test_market_requires_first_us_subject_opt_in_plugin_and_source_policy(monkeypatch):
    request, grants = _request(), _permissions()
    monkeypatch.delenv("V3_DEV_MARKET_PRICE_ENABLED", raising=False)
    assert not v3_eod.subject_for(request, grants)
    monkeypatch.setenv("V3_DEV_MARKET_PRICE_ENABLED", "yes")
    assert v3_eod.subject_for(request, grants) == SUBJECT
    for policy in ("official_disclosures_only", "attachments_only"):
        assert not v3_eod.subject_for(request.model_copy(update={"source_policy": policy}), grants)
    for source in ("us-eod-market", "financials-market", "sec-edgar", "governed-web"):
        custom = request.model_copy(update={"source_policy": "custom", "allowed_sources": [source]})
        assert bool(v3_eod.subject_for(custom, grants)) == (source != "governed-web")
    assert not v3_eod.subject_for(request, grants.model_copy(update={"enabled_plugin_ids": []}))
    other = request.subjects[0].model_copy(update={"ref": "XSHG:603986"})
    assert not v3_eod.subject_for(
        request.model_copy(update={"subjects": [other, *request.subjects]}), grants
    )


@pytest.mark.parametrize("failure", [False, True])
async def test_market_only_collects_once_and_replays_frozen_coordinates(monkeypatch, failure):
    monkeypatch.setenv("V3_DEV_MARKET_PRICE_ENABLED", "true")
    request, grants = _request(), _permissions()
    sid = uuid4()
    lease = acquisition.Lease(MagicMock(), MagicMock(), {}, False)
    lease.principal.permissions = grants
    lease.principal.actor_id = "owner"
    lease.session.session_id = sid
    lease.session.request = request
    lease.session.as_of = AT
    lease.session.latest_report_version = None
    lease.session.model_copy.return_value = lease.session
    lease.session.model_mode = "offline_deterministic"
    call = MagicMock(principal=lease.principal, lab_binding_id=None)
    write = AsyncMock()
    monkeypatch.setattr(acquisition, "write", write)
    monkeypatch.setattr(acquisition, "session_access", AsyncMock(return_value=grants))
    monkeypatch.setattr(acquisition, "fence", AsyncMock())
    one = AsyncMock(return_value={"frozen_at": AT})
    monkeypatch.setattr(acquisition, "one", one)
    engine = MagicMock()
    await acquisition.start_finance(MagicMock(), call, sid, request, AT, True, False)
    start = write.await_args.kwargs
    assert start["phase"] == "collecting"
    plan = json.loads(start["j"])
    assert plan["market"] == SUBJECT and not plan["sec"]
    run = {"phase": "collecting", "source_plan_json": plan, "search_calls": 0}
    monkeypatch.setattr(acquisition, "rows", AsyncMock(return_value=[run]))
    fetch = AsyncMock(side_effect=TimeoutError if failure else None, return_value=[_bar()])
    monkeypatch.setattr(eod, "fetch_us_eod", fetch)
    store = AsyncMock()
    monkeypatch.setattr(v3_eod, "write", store)
    frozen, facts, gaps, web = await acquisition.freeze(engine, lease)
    assert not facts and not web
    sealed = one.await_args.kwargs
    refs = json.loads(sealed["refs"])
    if failure:
        assert not refs and "source_unavailable us-eod-market" in gaps
        store.assert_not_called()
    else:
        assert refs == [str(v3_eod.chunk_id("bar:daily", eod.rights_ref()))] and not gaps
        raw = json.loads(store.await_args.kwargs["items"])[0]
        assert raw["cid"] == refs[0]
        query = AsyncMock(return_value=[{"location_json": raw["bar"]}])
        monkeypatch.setattr(v3_eod, "rows", query)
        assert await v3_eod.sealed(MagicMock(), frozen, AT) == [_bar()]
        assert query.await_args.kwargs["s"] == sid
        assert query.await_args.kwargs["rights"] == eod.rights_ref()
    run.update(phase="frozen", source_plan_json=json.loads(sealed["plan"]))
    assert (await acquisition.freeze(engine, frozen))[2] == gaps
    fetch.assert_awaited_once_with(SUBJECT, AT)


def test_eod_trace_storage_is_lossless_bounded_and_legacy_compatible():
    original = {"view": "trace", "formula": "价格", "inputs": ["bar:daily"] * 100}
    assert v3_eod.unpack_page(original) == original
    packed = v3_eod.pack_trace(json.dumps(original, ensure_ascii=False))
    assert v3_eod.unpack_page(json.loads(packed)) == original
    with pytest.raises(ValueError, match="size"):
        v3_eod.unpack_page(json.loads(v3_eod.pack_trace("a" * 1_000_000)))


async def test_large_child_calculation_keeps_full_trace_across_snapshot_pages(monkeypatch):
    request, grants = _request(), _permissions()
    grants.enabled_plugin_ids.extend(["calc-visualization", "filings-disclosures"])
    sid = uuid4()
    session = MagicMock(request=request, as_of=AT, session_id=sid)
    lease = acquisition.Lease(session, MagicMock(permissions=grants, actor_id="owner"), {}, False)
    output = await run_research(request, grants, session_id=sid)
    bars = []
    for i in range(515):
        at = AT - timedelta(days=514 - i)
        bars.append(
            _bar().model_copy(
                update={
                    "day": at.date(),
                    "known_at": at,
                    "evidence_ids": [f"bar:{i}"],
                    "calculation_id": f"close:{i}",
                }
            )
        )
    refs = [bar.evidence_ids[0] for bar in bars]
    child = v.CalculationTraceV3(
        schema_version="3.0",
        calculation_id="sample_count",
        operator="sum",
        operands=[Decimal(1)] * len(bars),
        operand_evidence_ids=refs,
        unit="个",
        period=str(AT.date()),
        scope="valid observations",
        result=Decimal(len(bars)),
    )
    parent = v.CalculationTraceV3(
        schema_version="3.0",
        calculation_id="percentile",
        operator="ratio",
        operands=[Decimal(len(bars))] * 2,
        operand_evidence_ids=["sample_count"] * 2,
        unit="%",
        period=child.period,
        scope="consolidated",
        result=Decimal(100),
    )
    output.report.calculations.extend([child, parent])
    evidence = [
        v.EvidenceDrilldownV3(
            schema_version="3.0",
            evidence_id=ref,
            document_key=SUBJECT,
            document_version=eod.PARSER,
            section_path=[SUBJECT, str(bar.day)],
            as_of=AT,
            redacted=False,
            revision_chain=[],
        )
        for ref, bar in zip(refs, bars, strict=True)
    ]
    monkeypatch.setattr(v3_snapshots, "write", AsyncMock())
    monkeypatch.setattr(v3_snapshots, "sealed", AsyncMock(return_value=[]))
    monkeypatch.setattr(v3_snapshots, "_lab", AsyncMock(return_value=[]))
    monkeypatch.setattr(v3_eod, "sealed", AsyncMock(return_value=bars))
    monkeypatch.setattr(v3_snapshots.finance_market, "market", lambda *a, **kw: (bars, [], []))
    pages = await v3_snapshots.prepare(MagicMock(), lease, output.report, evidence)
    assert all(
        len(p.sources) < 512 and len(p.model_dump_json().encode()) < 1_000_000 for _, p in pages
    )
    assert [len(p.market.bars) for w, p in pages if w == "day" and p.market] == [96] * 5 + [35]
    assert {
        s.evidence_id for _, p in pages if p.calculation_id == "sample_count" for s in p.sources
    } == set(refs)
    top = next(p for _, p in pages if p.calculation_id == "percentile")
    assert all(p.calculation_id == "sample_count" for p in top.series[0].points)
