"""Offline cross-cycle filing and sealed close verification."""

import json
from calendar import monthrange
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

from stock_assistant.contracts import research_v3 as v
from stock_assistant.contracts.finance_v3 import PriceBarV3
from stock_assistant.modules.research.finance_math import Fact, key
from stock_assistant.modules.research.v3_evidence import validate_bindings
from stock_assistant.modules.research.v3_harness_finance import attach_finance, finance_evidence
from stock_assistant.modules.research.v3_harness_report import publish
from stock_assistant.modules.research.v3_harness_runtime import DraftClaim, Runtime
from stock_assistant.modules.research.v3_live_report import _verify

SUBJECT = "XNAS:TEST"
NOW = datetime(2026, 2, 2, 22, tzinfo=UTC)


def _runtime():
    request = v.ResearchRequestCreateV3(
        schema_version="3.0",
        question="分析财务趋势与估值",
        as_of=NOW,
        source_policy="authorized_all",
        subjects=[
            v.ResearchSubjectRefV3(
                schema_version="3.0", ref=SUBJECT, display_name="Test", kind="instrument"
            )
        ],
    )
    permissions = v.V3PermissionSet(
        schema_version="3.0",
        enabled_plugin_ids=list(v.PLUGIN_IDS),
        allow_governed_web=True,
        allow_raw_disclosure_text=True,
        allow_external_model_export=True,
    )
    return Runtime(request, permissions, [], None, None, None, ())


def _facts():
    facts = []
    for year in range(2017, 2026):
        for q in range(1, 5):
            start = date(year, 1, 1)
            end = date(year, 3 * q, monthrange(year, 3 * q)[1])
            known = datetime.combine(end + timedelta(days=30), datetime.min.time(), tzinfo=UTC)
            amounts = dict(
                revenue=100 * q,
                gross_profit=70 * q,
                net_income=20 * q,
                operating_income=40 * q,
                rd=10 * q,
                sga=2 * q,
                cfo=25 * q,
                capex=5 * q,
                diluted_shares=10,
            )
            balances = dict(
                cash=300, inventory=1, receivables=10, equity=400, liabilities=100, assets=500
            )
            for metric, amount in (amounts | balances).items():
                facts.append(
                    Fact(
                        SUBJECT,
                        metric,
                        Decimal(amount * 1_000_000),
                        "shares" if metric == "diluted_shares" else "USD",
                        None if metric in balances else start,
                        end,
                        known,
                        "sec:" + key(year, q, metric),
                    )
                )
    return facts


def _bars():
    result = []
    for days in range(1875, -1, -1):
        d = NOW.date() - timedelta(days=days)
        if d.weekday() >= 5:
            continue
        p = Decimal(200 - days // 30)
        result.append(
            PriceBarV3(
                schema_version="3.1",
                day=d,
                open=p,
                high=p,
                low=p,
                close=p,
                volume=Decimal(100),
                known_at=datetime(d.year, d.month, d.day, 21, tzinfo=UTC),
                evidence_ids=["bar:" + key(d)],
                calculation_id="price:" + key(d),
                event_ids=[],
                incomplete=False,
            )
        )
    return result[-1320:]


def test_deep_history_and_pit_market_claims():
    runtime = _runtime()
    facts = _facts()
    rows = finance_evidence(facts, NOW)
    bars = _bars()
    web = [
        rows[0].model_copy(
            update={"evidence_id": "web:" + key(i), "excerpt": f"[quadrant{i % 4}]" + "背景" * 220}
        )
        for i in range(64)
    ]
    attach_finance(runtime, [*rows, *web], bars=bars, facts=facts)
    context = runtime.finance_context
    assert len(json.dumps(context, ensure_ascii=False).encode()) <= 48 * 1024
    assert {x["title"][:11] for x in context if x["kind"] == "governed_web"} == {
        f"[quadrant{i}]" for i in range(4)
    }
    periods = {x["period"] for x in context if "revenue" in x}
    assert all(f"{year}-01-01至{year}-12-31" in periods for year in range(2018, 2026))
    assert all(
        f"{year}-{m:02d}-01至{year}-{m + 2:02d}-{monthrange(year, m + 2)[1]}" in periods
        for year in range(2022, 2026)
        for m in (1, 4, 7, 10)
    )
    assert "TTM 2025-01-01至2025-12-31" in periods
    milestones = {x["metric_id"]: x for x in context if x["kind"] == "calculation"}
    assert {
        "close",
        "high_5y",
        "low_5y",
        "return_3m",
        "return_1y",
        "return_3y",
        "return_5y",
        "max_drawdown",
        "drawdown",
        "market_cap",
        "pe_ttm",
        "ps_ttm",
        "pe_percentile_5y",
        "ps_percentile_5y",
        "pe_median_5y",
        "ps_median_5y",
    } <= milestones.keys()
    assert Decimal(milestones["pe_ttm"]["value"]) == 25
    assert Decimal(milestones["ps_ttm"]["value"]) == 5
    for i, row in enumerate(milestones.values()):
        text = f"5Y 研究, {row['label']}为{row['value']}{row['unit']}。"
        claim = DraftClaim(
            section="valuation_boundary",
            category="calculation",
            plain_text=text,
            professional_text=text,
            direction="neutral",
            alternative_explanation=None,
            citations=row["citations"].split(","),
            calculation_id=row["calculation_id"],
        )
        verified = _verify(runtime, claim, i)
        assert verified is not None, row
        assert set(verified[0].evidence_ids) <= runtime.evidence.keys()
        if row["metric_id"].endswith("_percentile_5y"):
            assert len(verified[0].evidence_ids) > 1200
            assert (
                _verify(runtime, claim.model_copy(update={"plain_text": "历史分位 999%"}), i)
                is None
            )
            assert (
                _verify(runtime, claim.model_copy(update={"citations": ["@fabrication"]}), i)
                is None
            )
    report = publish(runtime, uuid4(), 1, "test", "live_astra", None)
    validate_bindings(report, runtime.evidence.keys())
    points = report.charts_3m[0].points
    assert [p.period for p in points] == [
        f"{year}-01-01至{year}-12-31" for year in range(2018, 2026)
    ]
