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


async def test_market_series_adjustment_split_and_historical_as_of_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MarketSeriesV3 stamps adjustment='split' and blocks post-as_of split leakage."""
    monkeypatch.setenv("V3_DEV_MARKET_PRICE_ENABLED", "true")
    request, grants = _request(), _permissions()
    grants.enabled_plugin_ids.extend(["calc-visualization", "filings-disclosures"])
    sid = uuid4()
    session = MagicMock(request=request, as_of=AT, session_id=sid)
    lease = acquisition.Lease(session, MagicMock(permissions=grants, actor_id="owner"), {}, False)
    output = await run_research(request, grants, session_id=sid)

    # 1) Normal replay at capture date stamps adjustment == "split"
    monkeypatch.setattr(v3_snapshots, "write", AsyncMock())
    monkeypatch.setattr(v3_snapshots, "sealed", AsyncMock(return_value=[]))
    monkeypatch.setattr(v3_snapshots, "_lab", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        v3_eod, "rows", AsyncMock(return_value=[{"location_json": _bar().model_dump(mode="json")}])
    )
    prepared = await v3_snapshots.prepare(MagicMock(), lease, output.report, [])
    day_page = next(p for w, p in prepared if w == "day" and p.view == "market")
    assert day_page.market is not None
    assert day_page.market.adjustment == "split"

    # 2) Historical cutoff strictly earlier than sealed EOD series capture date fails closed!
    earlier_at = AT - timedelta(days=30)
    hist_req = request.model_copy(update={"as_of": earlier_at})
    hist_session = MagicMock(request=hist_req, as_of=earlier_at, session_id=sid)
    hist_lease = acquisition.Lease(
        hist_session, MagicMock(permissions=grants, actor_id="owner"), {}, False
    )
    replayed = await v3_eod.sealed(MagicMock(), hist_lease, earlier_at)
    assert not replayed
    assert getattr(replayed, "gap_reason", "") == "historical_split_series_unavailable"

    hist_output = await run_research(hist_req, grants, session_id=sid)
    hist_prepared = await v3_snapshots.prepare(MagicMock(), hist_lease, hist_output.report, [])
    hist_day_page = next(p for w, p in hist_prepared if w == "day" and p.view == "market")
    assert hist_day_page.market is None
    assert hist_day_page.gaps == ["historical_split_series_unavailable"]


async def test_snapshot_ram_and_db_payload_budget_8y_sec_and_1460_eod_bars(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """8Y SEC + 1,460 EOD bars must stay < 80 MiB peak tracemalloc and < 15 MiB persisted DB."""
    import tracemalloc
    from calendar import monthrange
    from datetime import date, time
    from zoneinfo import ZoneInfo

    import exchange_calendars

    from stock_assistant.contracts.finance_v3 import AnalysisPageV3
    from stock_assistant.modules.research.finance_math import Fact, key
    from stock_assistant.modules.research.v3_harness_finance import attach_finance, finance_evidence
    from stock_assistant.modules.research.v3_harness_report import publish
    from stock_assistant.modules.research.v3_harness_runtime import Runtime

    monkeypatch.setenv("V3_DEV_MARKET_PRICE_ENABLED", "true")
    ny = ZoneInfo("America/New_York")
    dates = [
        s.date()
        for s in exchange_calendars.get_calendar("XNYS").sessions_in_range(
            "2019-09-01", "2025-07-07"
        )
    ][-1460:]
    assert len(dates) == 1460
    cutoff = datetime.combine(dates[-1], time(16), ny).astimezone(UTC)

    bars = []
    for idx, d in enumerate(dates, 1):
        close = Decimal(80 + (idx % 90))
        stamp = datetime.combine(d, time(16), ny).astimezone(UTC)
        eid = "bar:" + key("us-eod-market.v1", "stooq", SUBJECT, d)
        bars.append(
            PriceBarV3(
                schema_version="3.1",
                day=d,
                open=close - Decimal(1),
                high=close + Decimal(2),
                low=close - Decimal(2),
                close=close,
                volume=Decimal(10_000_000 + idx * 100),
                known_at=stamp,
                calculation_id="bar.v1:" + key(eid),
                evidence_ids=[eid],
                event_ids=[],
                incomplete=False,
            )
        )

    facts: list[Fact] = []
    balances_set = {
        "cash",
        "inventory",
        "receivables",
        "equity",
        "liabilities",
        "liabilities_current",
        "liabilities_noncurrent",
        "assets",
    }
    for year in range(2017, 2026):
        for q in range(1, 5):
            if (year, q) > (2025, 2):
                break
            start = date(year, 1, 1)
            end = date(year, 3 * q, monthrange(year, 3 * q)[1])
            known = datetime(end.year, end.month, end.day, 20, tzinfo=UTC) + timedelta(days=25)
            if known > cutoff:
                continue
            flows = dict(
                revenue=5000 * q + (year - 2017) * 800,
                gross_profit=3500 * q + (year - 2017) * 600,
                cost_of_revenue=1500 * q + (year - 2017) * 200,
                net_income=1800 * q + (year - 2017) * 400,
                operating_income=2200 * q + (year - 2017) * 450,
                rd=700 * q,
                sga=250 * q,
                cfo=2100 * q + (year - 2017) * 400,
                capex=350 * q,
                diluted_shares=25000,
            )
            balances = dict(
                cash=15000,
                inventory=3000,
                receivables=6000,
                equity=45000,
                liabilities=20000,
                liabilities_current=10000,
                liabilities_noncurrent=10000,
                assets=65000,
            )
            for metric_name, val in (flows | balances).items():
                facts.append(
                    Fact(
                        SUBJECT,
                        metric_name,
                        Decimal(val * 1_000_000),
                        "shares" if metric_name == "diluted_shares" else "USD",
                        None if metric_name in balances_set else start,
                        end,
                        known,
                        "sec:" + key(year, q, metric_name),
                        disclosed_at=known,
                        chunk_id=uuid4(),
                        url=f"https://www.sec.gov/Archives/edgar/data/1045810/{year}{q}/report.htm",
                        locator=f"10-Q {year}Q{q} us-gaap:{metric_name}",
                        title=f"{SUBJECT} 10-Q",
                        document_key=f"1045810:{year}Q{q}",
                    )
                )

    request = _request().model_copy(update={"as_of": cutoff})
    grants = v.V3PermissionSet(
        schema_version="3.0",
        enabled_plugin_ids=list(v.PLUGIN_IDS),
        allow_governed_web=False,
        allow_raw_disclosure_text=True,
        allow_external_model_export=False,
    )
    sid = uuid4()
    rt = Runtime(request, grants, [], None, None, None, ())
    fin_rows = finance_evidence(facts, cutoff)
    attach_finance(rt, fin_rows, bars=bars, facts=facts)

    # Verify _middle and _middle_n only bind the 1-2 central order-statistic operand bars!
    middle_traces = [
        t for cid, t in rt.traces.items() if cid.startswith(("pe_middle:", "ps_middle:"))
    ]
    assert middle_traces and all(1 <= len(t.operand_evidence_ids) <= 2 for t in middle_traces)

    report = publish(rt, sid, 1, "deep history budget", "offline_deterministic", None)
    evidence = list(rt.evidence.values())
    session = MagicMock(request=request, as_of=cutoff, session_id=sid)
    lease = acquisition.Lease(session, MagicMock(permissions=grants, actor_id="owner"), {}, False)

    persisted_logical_bytes = 0
    persisted_payload_bytes = 0
    total_rows = 0
    compressed_traces = 0
    sampled_traces: list[str] = []
    catalog_rows: dict[str, str] = {}

    async def capture_write(_db, sql: str, **kwargs):
        nonlocal persisted_logical_bytes, persisted_payload_bytes, total_rows, compressed_traces
        if "INSERT INTO v3_analysis_snapshots" not in sql:
            return
        batch = json.loads(kwargs["j"])
        for row in batch:
            total_rows += 1
            persisted_logical_bytes += int(row["size"])
            raw = row["payload"]
            persisted_payload_bytes += len(raw.encode())
            if row["view"] == "trace" and row["w"] == "__catalog__":
                catalog_rows[row["r"]] = raw
            elif row["view"] == "trace":
                parsed = json.loads(raw)
                if "eod_trace_zlib_v1" in parsed:
                    compressed_traces += 1
                    if len(sampled_traces) < 8 or len(raw) > 500:
                        if len(sampled_traces) < 16:
                            sampled_traces.append(raw)

    monkeypatch.setattr(v3_snapshots, "write", capture_write)
    monkeypatch.setattr(v3_snapshots, "sealed", AsyncMock(return_value=facts))
    monkeypatch.setattr(v3_snapshots, "_lab", AsyncMock(return_value=[]))
    monkeypatch.setattr(v3_eod, "sealed", AsyncMock(return_value=eod.EodSeries(bars)))

    tracemalloc.start()
    base_current, _ = tracemalloc.get_traced_memory()
    tracemalloc.reset_peak()
    try:
        snapshots = await v3_snapshots.prepare(MagicMock(), lease, report, evidence)
        await v3_snapshots.save(MagicMock(), lease, report, snapshots)
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    peak_delta_mib = max(0, peak_bytes - base_current) / (1024 * 1024)
    payload_mib = persisted_payload_bytes / (1024 * 1024)
    logical_mib = persisted_logical_bytes / (1024 * 1024)

    assert total_rows > 15_000
    assert compressed_traces > 15_000
    assert len(catalog_rows) == 1
    assert peak_delta_mib < 80, f"Peak tracemalloc delta {peak_delta_mib:.2f} MiB >= 80 MiB"
    assert payload_mib < 15, f"Persisted payload {payload_mib:.2f} MiB >= 15 MiB"
    assert logical_mib < 15, f"Persisted logical_bytes {logical_mib:.2f} MiB >= 15 MiB"

    # Simulate cold API process: clear in-memory LRU, register persisted __catalog__ row, unpack!
    v3_eod._TRACE_CATALOGS.clear()
    for cid, cat_raw in catalog_rows.items():
        assert not v3_eod.has_catalog(cid)
        v3_eod.register_catalog(cid, json.loads(cat_raw))
        assert v3_eod.has_catalog(cid)

    assert sampled_traces
    for packed_json in sampled_traces:
        restored = AnalysisPageV3.model_validate(
            v3_eod.unpack_page(json.loads(packed_json)) | {"has_more": False, "next_cursor": None}
        )
        assert restored.view == "trace" and restored.calculation_id and restored.formula
