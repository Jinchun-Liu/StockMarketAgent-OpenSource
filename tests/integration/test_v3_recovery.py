"""Regression coverage for ordered PostgreSQL JSONB checkpoints and redirection."""

from typing import Any

import pytest
from tests.integration.test_v3_storage import call, claim, operation, question
from tests.integration.test_v3_storage import repo as repo

from stock_assistant.contracts import research_v3 as v
from stock_assistant.modules.research.v3_harness import run_research
from stock_assistant.platform.db.research_v3 import PostgresResearchV3

pytestmark = pytest.mark.integration


async def test_n04a06_jsonb_crash_retry_preserves_twelve_calculations(repo: PostgresResearchV3):
    payload = question()
    payload.question = "利润增长, 为什么经营现金流下降?"
    request = call(payload)
    sid = (await repo.enqueue(request)).session_id
    lease = await claim(repo)
    expected = await run_research(payload, request.principal.permissions, session_id=sid)
    assert len(expected.report.calculations) == 12

    async def crash_after_checkpoint(tool: str, state: dict[str, Any]) -> None:
        await repo.checkpoint(lease, state, "tool_completed", "snapshot")
        if tool == "calc_financial_metric":
            raise ConnectionAbortedError("worker crash after commit")

    with pytest.raises(ConnectionAbortedError):
        await run_research(
            payload, request.principal.permissions, session_id=sid, after=crash_after_checkpoint
        )
    await repo.fail(lease, "worker_crash")
    await repo.operate_session(operation(sid, 1, "retry"))
    retry = await claim(repo)
    manifest = retry.checkpoint["tool_manifest"]
    assert [entry["seq"] for entry in manifest] == list(range(1, len(manifest) + 1))
    assert [entry["name"] for entry in manifest] == expected.calls
    assert manifest[-1]["input_revisions"] == {ref: "yc26r1" for ref in expected.evidence}
    # The durable state alone must suffice even without another planning turn.
    recovered = await run_research(
        payload,
        request.principal.permissions,
        session_id=sid,
        checkpoint=retry.checkpoint,
        finish=True,
    )
    assert recovered.report.calculations == expected.report.calculations
    assert recovered.report.charts_3m[0].kind == "waterfall"
    assert recovered.report.charts_3m[0].points == expected.report.charts_3m[0].points
    result = await run_research(
        payload, request.principal.permissions, session_id=sid, checkpoint=retry.checkpoint
    )
    assert result.report == expected.report
    await repo.publish(retry, result.report, list(result.evidence.values()))


async def test_n04a07_jsonb_supplement_discards_superseded_state(repo: PostgresResearchV3):
    payload = question()
    payload.question = "查看市场结构及海外业务"
    request = call(payload)
    sid = (await repo.enqueue(request)).session_id
    lease = await claim(repo)
    await repo.checkpoint(
        lease,
        {
            "active_seconds": 4.5,
            "tool_results": {"get_market_snapshot:{}": {}},
            "evidence_ids": ["behavior:stale"],
            "calls": ["get_market_snapshot"],
            "tool_manifest": [{"seq": 1, "name": "get_market_snapshot", "arguments": "{}"}],
        },
        "tool_completed",
        "previous",
    )
    redirect = "停止看行情快照/海外业务, 改查国内存货"
    await repo.operate_session(operation(sid, 1, "supplement", redirect))
    current = await claim(repo)
    assert current.session.request.question == redirect
    assert current.checkpoint["active_seconds"] == 4.5
    assert (
        not {"tool_results", "tool_manifest", "evidence_ids", "calls"} & current.checkpoint.keys()
    )
    output = await run_research(
        current.session.request,
        request.principal.permissions,
        session_id=sid,
        checkpoint=current.checkpoint,
    )
    assert "get_market_snapshot" not in output.calls
    assert "国内存货" in output.report.summary_30s.core_answer
    assert set(output.evidence) == {"yc26r1:inventory", "yc26r1:prior_inventory"}
    await repo.publish(current, output.report, list(output.evidence.values()))
    item = await repo.read_evidence(
        call(
            v.EvidenceQueryV3(schema_version="3.0", session_id=sid, evidence_id="yc26r1:inventory")
        )
    )
    assert item.table_preview
    assert all(
        not c.evidence_id or c.evidence_id in output.evidence for c in item.table_preview.cells
    )


async def test_n04a07_jsonb_profit_redirect_excludes_prior_cash_bridge(repo: PostgresResearchV3):
    payload = question()
    payload.question = "远川为什么经营现金流下降?"
    req = call(payload)
    sid = (await repo.enqueue(req)).session_id
    previous = await claim(repo)
    prior = await run_research(payload, req.principal.permissions, session_id=sid)
    assert prior.report.charts_3m[0].kind == "waterfall"
    await repo.checkpoint(previous, prior.checkpoint, "tool_completed", "superseded")
    await repo.operate_session(
        operation(sid, 1, "supplement", "停止调查经营现金流\uff0c改查净利润")
    )
    lease = await claim(repo)
    assert lease.checkpoint["directive"] == {
        "excluded_topics": ["cash"],
        "active_requested_topics": ["profit"],
    }
    assert "tool_manifest" not in lease.checkpoint
    result = await run_research(
        lease.session.request,
        req.principal.permissions,
        session_id=sid,
        checkpoint=lease.checkpoint,
    )
    assert set(result.evidence) == {"yc26r1:profit", "yc26r1:prior_profit"}
    assert not result.report.calculations and result.report.charts_3m[0].kind == "line_bar"
    answer = result.report.summary_30s.core_answer
    assert "合并净利润" in answer and "120百万元" in answer
    assert "现金" not in result.report.model_dump_json()
    assert all(k not in answer for k in ["现金流", "72", "-38", "-55", "60%"])
    await repo.publish(lease, result.report, list(result.evidence.values()))
