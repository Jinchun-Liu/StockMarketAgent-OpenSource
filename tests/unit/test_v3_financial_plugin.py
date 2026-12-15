"""P0 financials-market dispatch through the same audited harness as research jobs."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from stock_assistant.contracts import research_v3 as v
from stock_assistant.contracts.behavior import (
    BehaviorComputeRequest,
    PressureClusterName,
    PressureMode,
)
from stock_assistant.contracts.common import MutationContext
from stock_assistant.modules.behavior import compose_behavior_pressure
from stock_assistant.modules.research.v3_harness import run_research
from stock_assistant.platform.v3_market import market_snapshot

NOW = datetime(2026, 10, 29, 7, tzinfo=UTC)


def request(question: str, *, market: bool = False) -> v.ResearchRequestCreateV3:
    return v.ResearchRequestCreateV3(
        schema_version="3.0",
        question=question,
        as_of=NOW,
        subjects=[
            v.ResearchSubjectRefV3(
                schema_version="3.0",
                kind="instrument",
                ref="XSHG:603986" if market else "demo-yuanchuan",
                display_name="测试标的" if market else "远川制造",
            )
        ],
        source_policy="custom",
        allowed_sources=["behavior-pressure" if market else "yc26r1"],
    )


def permissions() -> v.V3PermissionSet:
    return v.V3PermissionSet(
        schema_version="3.0",
        allow_raw_disclosure_text=True,
        allow_external_model_export=False,
        allow_governed_web=False,
        enabled_plugin_ids=list(v.PLUGIN_IDS),
    )


@pytest.mark.parametrize(
    ("q", "value"),
    [
        ("2026Q3累计金额经营现金流", 72),
        ("2026Q3净利润累计金额", 120),
        ("2026Q3累计金额净利润同比变动", 20),
    ],
)
async def test_period_values_and_trace(q: str, value: int) -> None:
    result = await run_research(request(q), permissions(), session_id=uuid4())
    assert result.calls == ["get_period_metric"]
    metric = result.report.summary_30s.metrics[0]
    assert metric.value == value and metric.evidence_ids
    assert any(m.verified and m.method_id == "financial-data" for m in result.report.methods_ledger)
    assert all(e.document_version == "yc26r1" for e in result.evidence.values())


async def test_period_no_ytd_substitution_and_revocation() -> None:
    body = request("远川第三季度单季经营现金流")
    result = await run_research(body, permissions(), session_id=uuid4())
    assert "上半年" in result.report.summary_30s.core_answer
    assert "累计" in result.report.summary_30s.metrics[0].period
    grants = permissions()
    grants.enabled_plugin_ids.remove("financials-market")
    blocked = await run_research(body, grants, session_id=uuid4(), checkpoint=result.checkpoint)
    assert not blocked.evidence and not blocked.calls


async def test_market_snapshot_and_pit_gap() -> None:
    compute = BehaviorComputeRequest(
        schema_version="1.0",
        context=MutationContext(
            schema_version="1.0",
            as_of=NOW,
            requested_at=NOW,
            idempotency_key="market-run-plugin-0001",
        ),
        mode=PressureMode.POST_CLOSE,
        window_start=NOW - timedelta(days=20),
        window_end=NOW,
        diagnostic_semantics_hash="a" * 64,
        data_manifest_hash="b" * 64,
        rights_snapshot_hash="c" * 64,
    )
    score = compose_behavior_pressure(
        cluster_scores=dict.fromkeys(PressureClusterName, 50),
        reference_raw_totals=[50] * 1000,
        reference_population_hash="d" * 64,
    )
    data = market_snapshot(
        compute.instrument_id, NOW, allow_derived=True, request=compute, score=score, known_at=NOW
    )
    assert data
    reader = AsyncMock(return_value=data)
    body = request("市场结构及历史可比区间", market=True)
    result = await run_research(body, permissions(), session_id=uuid4(), market_reader=reader)
    reader.assert_awaited_once_with("XSHG:603986", NOW)
    assert result.calls == ["get_market_snapshot"]
    assert result.report.summary_30s.metrics[0].value == data.score
    chart = result.report.charts_3m[0]
    assert chart.market_structure and chart.sample_size == 0 and chart.suppress_historical_band
    assert next(iter(result.evidence.values())).redacted
    body.as_of = NOW - timedelta(seconds=1)
    earlier = await run_research(body, permissions(), session_id=uuid4(), market_reader=reader)
    assert not earlier.evidence and earlier.report.completeness_status == "insufficient_evidence"
    reader.reset_mock()
    blocked = await run_research(
        request("市场结构"), permissions(), session_id=uuid4(), market_reader=reader
    )
    reader.assert_not_awaited()
    assert not blocked.evidence
