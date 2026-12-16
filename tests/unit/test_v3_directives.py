"""PIT checkpoint ordering, redirect, method exclusions and material columns."""

from __future__ import annotations

import base64
import io
import json
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from openpyxl import Workbook
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen.canvas import Canvas

from stock_assistant.contracts import research_v3 as v
from stock_assistant.modules.research.v3_directive import resolve_directive
from stock_assistant.modules.research.v3_harness import run_research
from stock_assistant.modules.research.v3_harness_runtime import Call, Runtime
from stock_assistant.modules.research.v3_tools_materials import material_cells, parse_material

NOW = datetime(2026, 10, 29, 9, tzinfo=UTC)
GRANTS = v.V3PermissionSet(
    schema_version="3.0",
    allow_raw_disclosure_text=True,
    allow_external_model_export=False,
    allow_governed_web=False,
    enabled_plugin_ids=list(v.PLUGIN_IDS),
)


def question(q: str, *, peers: bool = False) -> v.ResearchRequestCreateV3:
    companies = ["demo-yuanchuan"]
    if peers:
        companies += ["demo-hanjiang", "demo-donghai"]
    return v.ResearchRequestCreateV3(
        schema_version="3.0",
        question=q,
        as_of=NOW,
        subjects=[
            v.ResearchSubjectRefV3(schema_version="3.0", kind="instrument", ref=s, display_name=s)
            for s in companies
        ],
    )


def test_n08_source_scope_and_emphasis_keep_cash_bridge_available():
    request = question(
        "远川制造今年前三季度利润增长\uff0c经营现金净流量为什么减少\uff1f"
        "只看正式披露\uff0c给我一页摘要\uff0c重点看回款。"
    )
    runtime = Runtime(request, GRANTS, [], None, None, None, ())
    directive = runtime.directive
    assert directive.restricted is False
    assert {"cash", "profit", "receivables"}.issubset(directive.active_requested_topics)
    assert runtime.allowed("calc_financial_metric") is True
    assert runtime.allowed("check_breakdown") is True
    assert runtime.allowed("read_evidence_table")
    assert directive.tables == {"income", "cash_flow", "bridge"}


@pytest.mark.parametrize(
    "source",
    [
        "只看披露",
        "只看公开公告",
        "只看公告",
        "只看财报",
        "只看所给附件",
        "只看材料",
        "只看所给资料",
        "仅看正式披露",
        "仅看附件",
        "仅看材料",
        "仅看资料",
    ],
)
def test_n08_source_constraint_is_not_a_redirect(source):
    directive = resolve_directive(f"利润和现金流\n{source}, 重点查回款")
    assert not directive.restricted
    assert directive.active_requested_topics == ("profit", "cash", "receivables")


@pytest.mark.parametrize("focus", ["重点看", "重点查", "着重看"])
def test_n08_emphasis_redirects_only_after_stop_or_supplement(focus):
    question_text = f"利润和现金流, {focus}回款"
    assert not resolve_directive(question_text).restricted
    for directive in (
        resolve_directive(question_text, supplement=True),
        resolve_directive(f"停止看利润, {focus}回款"),
    ):
        assert directive.restricted
        assert directive.active_requested_topics == ("receivables",)


@pytest.mark.parametrize("grant", ["demo-yuanchuan", "XSHE:000999"])
async def test_n08_subject_aliases_share_cache_and_cannot_expand_grant(grant):
    request = question("现金流")
    request.subjects[0].ref = grant
    runtime = Runtime(request, GRANTS, [], None, None, None, ())

    async def search(subject):
        return await runtime.invoke(
            Call(
                name="search_disclosures",
                arguments=json.dumps({"subject": subject}),
                call_id=subject,
            )
        )

    expected = await search(grant)
    assert expected["documents"]
    for alias in ("远川制造", "XSHE:000999", "000999", "demo-yuanchuan"):
        assert await search(alias) == expected
    for other in ("汉江机电", "XSHE:000998", "远", "远川和汉江", "XSHG:000999"):
        with pytest.raises(PermissionError, match="subject outside grant"):
            await search(other)
    assert runtime.calls == ["search_disclosures"]
    assert json.loads(runtime.manifest[0]["arguments"]) == {"subject": grant}
    runtime.subjects = ["demo-yuanchuan", "XSHE:000999"]
    with pytest.raises(PermissionError, match="subject outside grant"):
        await search("远川制造")


async def test_n04a06_calculation_cache_depends_on_restored_inputs():
    body = question("为什么经营现金流下降?")
    runtime = Runtime(body, GRANTS, [], None, None, None, ())
    calc = Call(name="calc_financial_metric", arguments="{}", call_id="c")
    assert not (await runtime.invoke(calc))["results"]
    for table in ("cash_flow", "income", "bridge"):
        await runtime.invoke(
            Call(
                name="read_evidence_table",
                arguments=json.dumps(
                    {"subject": "demo-yuanchuan", "document_id": "yc26r1", "table": table}
                ),
                call_id=table,
            )
        )
    assert len((await runtime.invoke(calc))["results"]) == 12
    assert len([k for k in runtime.cache if k.startswith("calc_financial_metric:")]) == 2
    restored = await run_research(
        body, GRANTS, session_id=uuid4(), checkpoint=runtime.state(), finish=True
    )
    assert len(restored.report.calculations) == 12
    assert restored.report.charts_3m[0].kind == "waterfall"


async def test_n04a06_replays_revision_chain_before_original_cells():
    body = question("比较更正前后的现金流变化")
    body.as_of = datetime(2026, 11, 4, tzinfo=UTC)
    result = await run_research(body, GRANTS, session_id=uuid4())
    checkpoint = json.loads(json.dumps(result.checkpoint, sort_keys=True))
    checkpoint["tool_manifest"].reverse()
    restored = await run_research(
        body, GRANTS, session_id=uuid4(), checkpoint=checkpoint, finish=True
    )
    assert {"yc26r1:cash", "yc26r2:cash"} <= set(restored.evidence)
    assert restored.report.calculations == result.report.calculations


async def test_n04a07_redirect_drops_market_and_prior_cash_claims():
    req = question("查市场结构和海外业务")
    req.source_policy = "authorized_all"
    req.allowed_sources = ["behavior-pressure", "synthetic-disclosures"]
    req.source_policy = "custom"
    reader = AsyncMock(return_value=None)
    old = await run_research(req, GRANTS, session_id=uuid4(), market_reader=reader)
    reader.assert_awaited_once()
    reader.reset_mock()
    restored = await run_research(
        req,
        GRANTS,
        session_id=uuid4(),
        market_reader=reader,
        checkpoint=old.checkpoint,
        finish=True,
    )
    reader.assert_awaited_once()
    assert restored.calls == ["get_market_snapshot"]
    reader.reset_mock()
    req.question += "\n停止看行情快照/海外业务, 改查国内存货"
    result = await run_research(
        req, GRANTS, session_id=uuid4(), checkpoint=old.checkpoint, market_reader=reader
    )
    reader.assert_not_awaited()
    assert set(result.evidence) == {"yc26r1:inventory", "yc26r1:prior_inventory"}
    assert not result.report.calculations and "国内存货" in result.report.summary_30s.core_answer
    assert "get_market_snapshot" not in result.calls
    req.question = "把票据和应收账款分开看"
    updated = await run_research(req, GRANTS, session_id=uuid4(), checkpoint=result.checkpoint)
    assert "check_breakdown" in updated.calls
    assert set(updated.evidence) == {"yc26r1:receivables", "yc26r1:prior_receivables"}
    assert "票据" in updated.report.summary_30s.core_answer
    assert "存货" not in updated.report.summary_30s.core_answer


@pytest.mark.parametrize(
    ("instruction", "metric", "value"),
    [
        ("停止调查经营现金流\uff0c改查净利润", "profit", "120"),
        ("别看合并净利润, 改为经营现金流", "cash", "72"),
        ("不看收入和回款, 只看存货", "inventory", "存货"),
        ("暂停看市场结构/海外业务, 重点查应付", "payables", "应付"),
        ("别看库存, 改为应收", "receivables", "应收"),
        ("停止看现金流, 改查营收", "revenue", None),
        ("停止现金流, 只看海外收入", "overseas", None),
        ("停止应收, 只看票据", "bills", None),
        ("不看现金流, 只看经营现金流", "cash", None),
    ],
)
async def test_n04a07_metric_redirect_scopes_all_plans(instruction, metric, value):
    req = question("远川为什么利润上涨经营现金流下降?")
    old = await run_research(req, GRANTS, session_id=uuid4())
    assert old.report.charts_3m[0].kind == "waterfall"
    req.question += "\n" + instruction
    for strategy in ("fixed", "dynamic"):
        result = await run_research(
            req, GRANTS, session_id=uuid4(), checkpoint=old.checkpoint, strategy=strategy
        )
        assert "calc_financial_metric" not in result.calls
        assert not result.report.calculations and result.report.charts_3m[0].kind != "waterfall"
        if value is None:
            assert (
                not result.evidence and result.report.completeness_status == "insufficient_evidence"
            )
            continue
        assert value in result.report.summary_30s.core_answer
        assert set(result.evidence) == {"yc26r1:" + metric, "yc26r1:prior_" + metric}
        for item in result.evidence.values():
            assert item.table_preview
            assert all(
                not c.evidence_id or c.evidence_id in result.evidence
                for c in item.table_preview.cells
            )
        if metric == "profit":
            assert "合并净利润" in result.report.summary_30s.core_answer
            for text in ("经营现金", "现金流", "72百万元", "-38百万元", "-55百万元", "60%"):
                assert text not in result.report.summary_30s.core_answer
            assert result.checkpoint["directive"] == {
                "excluded_topics": ["cash"],
                "active_requested_topics": ["profit"],
            }


async def test_n04a07_markerless_supplement_retains_scope_on_retry():
    req = question("净利润是多少")
    req.method_preferences.required = ["financial-data"]
    original = await run_research(
        req, GRANTS, session_id=uuid4(), checkpoint={"instruction": req.question}
    )
    for checkpoint in (original.checkpoint, json.loads(json.dumps(original.checkpoint))):
        assert checkpoint["instruction"] == req.question
        retry = await run_research(
            req, GRANTS, session_id=uuid4(), checkpoint=checkpoint, strategy="fixed"
        )
        assert set(retry.evidence) == {"yc26r1:profit", "yc26r1:prior_profit"}
        assert not retry.report.calculations and "现金" not in retry.report.model_dump_json()


async def test_n04a07_live_tool_denied_before_cache_lookup():
    r = Runtime(question("停止经营现金流, 改查合并净利润"), GRANTS, [], None, None, None, ())
    for name, args in [
        (
            "read_evidence_table",
            {"document_id": "yc26r1", "subject": "demo-yuanchuan", "table": "cash_flow"},
        ),
        (
            "get_period_metric",
            {
                "subject": "demo-yuanchuan",
                "metric": "cash",
                "period": "latest",
                "window": "cumulative",
            },
        ),
        ("calc_financial_metric", {}),
        ("get_market_snapshot", {"subject": "demo-yuanchuan"}),
    ]:
        body = json.dumps(args, separators=(",", ":"))
        r.cache[name + ":" + body] = {"unsafe": True}
        with pytest.raises(PermissionError):
            await r.invoke(Call(name=name, arguments=body, call_id="stale"))
    assert not r.evidence and not r.calls


@pytest.mark.parametrize("alias", ["industry-funnel", "peer-comparison", "peer_comparison"])
async def test_n04a08_peer_chart_requires_enabled_method_and_receipt(alias: str):
    req = question("同行经营现金流比较", peers=True)
    normal = await run_research(req, GRANTS, session_id=uuid4())
    assert normal.report.charts_3m[0].kind == "horizontal_peer"
    unfinished = dict(normal.checkpoint)
    unfinished["tool_manifest"] = [
        x for x in unfinished["tool_manifest"] if x["name"] != "compare_peers"
    ]
    partial = await run_research(
        req, GRANTS, session_id=uuid4(), checkpoint=unfinished, finish=True
    )
    assert partial.evidence and all(c.kind != "horizontal_peer" for c in partial.report.charts_3m)
    req.method_preferences.excluded = [alias]
    output = await run_research(req, GRANTS, session_id=uuid4(), checkpoint=normal.checkpoint)
    assert "compare_peers" not in output.calls
    assert not output.report.calculations
    assert len(output.report.charts_3m) == 3
    for chart in output.report.charts_3m:
        assert chart.kind == "line_bar" and len(chart.points) == 1
    assert any(
        m.method_id == "industry-funnel" and m.skipped_reason and not m.verified
        for m in output.report.methods_ledger
    )
    assert "独立披露" in output.report.summary_30s.core_answer


def upload(kind: v.MaterialKindV3, raw: bytes) -> tuple[v.UserMaterialV3, str]:
    return parse_material(
        v.MaterialUploadRequestV3(
            schema_version="3.0",
            kind=kind,
            filename="input." + kind,
            content_base64=base64.b64encode(raw).decode(),
        )
    )


async def attachment(q: str, item: tuple[v.UserMaterialV3, str]):
    req = question(q)
    req.source_policy = "attachments_only"
    req.material_refs = [item[0].material_id]
    return await run_research(req, GRANTS, session_id=uuid4(), materials=[item])


@pytest.mark.parametrize(
    ("header", "query", "value", "column"),
    [
        ("上期,本期", "本期", 72, 3),
        ("上期,本期", "上期", 110, 2),
        ("2025Q1-Q3,2026Q1-Q3", "2025Q1-Q3", 110, 2),
        ("2025Q1-Q3,2026Q1-Q3", "本期", 72, 3),
    ],
)
async def test_n04a09_csv_uses_period_and_coordinates(header, query, value, column):
    item = upload("csv", f"单位: 百万元\n项目,{header}\n经营现金流,110,72".encode())
    result = await attachment(query + "经营现金流是多少?", item)
    assert result.calls == ["read_material"]
    metric = result.report.summary_30s.metrics[0]
    assert metric.value == value and metric.unit == "百万元"
    assert metric.period == header.split(",")[column - 2]
    e = result.evidence[metric.evidence_ids[0]]
    assert e.section_path[0] == ("CSV!B3" if column == 2 else "CSV!C3")
    assert (e.table_preview.highlighted_row_idx, e.table_preview.highlighted_col_idx) == (3, column)


async def test_n04a09_ambiguous_columns_produce_gap():
    result = await attachment(
        "本期经营现金流是多少", upload("csv", "经营现金流,110,72,百万元".encode())
    )
    assert not result.report.summary_30s.metrics and not result.evidence
    assert result.report.completeness_status == "insufficient_evidence"
    assert "歧义" in "".join(result.report.gaps)


async def test_n04a09_xlsx_and_cross_page_pdf_headers():
    book = Workbook()
    sheet = book.active
    sheet.title = "财务"
    sheet.append(["单位: 百万元"])
    sheet.append(["项目", "本期", "上期"])
    sheet.append(["经营现金流", 72, 110])
    stream = io.BytesIO()
    book.save(stream)
    result = await attachment("上期经营现金流", upload("xlsx", stream.getvalue()))
    assert result.report.summary_30s.metrics[0].value == Decimal("110")
    assert next(iter(result.evidence.values())).section_path[0] == "财务!C3"
    stream = io.BytesIO()
    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    pdf = Canvas(stream)
    for lines in (["单位 百万元", "项目 上期 本期", "净利润 100 120"], ["经营现金流 110 72"]):
        pdf.setFont("STSong-Light", 12)
        for i, line in enumerate(lines):
            pdf.drawString(60, 720 - i * 25, line)
        pdf.showPage()
    pdf.save()
    item = upload("pdf", stream.getvalue())
    cells = material_cells(item[1])
    assert cells[-1].page == 2 and cells[-1].period == "本期" and cells[-1].column == 3
    result = await attachment("本期经营现金流", item)
    assert result.report.summary_30s.metrics[0].value == 72
    assert next(iter(result.evidence.values())).page == 2
