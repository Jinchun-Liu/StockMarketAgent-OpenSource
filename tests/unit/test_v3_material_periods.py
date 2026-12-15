"""N04A-09. A sequential reporting period cannot substitute for a missing YoY column."""

import base64
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from stock_assistant.contracts import research_v3 as v
from stock_assistant.modules.research.v3_harness import run_research
from stock_assistant.modules.research.v3_tools_materials import (
    material_cells,
    parse_material,
    select_period,
)


def table(headers: str, amounts: str) -> tuple[v.UserMaterialV3, str]:
    raw = f"单位: 百万元\n项目,{headers}\n经营现金流,{amounts}".encode()
    return parse_material(
        v.MaterialUploadRequestV3(
            schema_version="3.0",
            kind="csv",
            filename="periods.csv",
            content_base64=base64.b64encode(raw).decode(),
        )
    )


@pytest.mark.parametrize(
    ("headers", "values", "query", "expected", "amount"),
    [
        ("上期,本期", "110,72", "上期", "上期", 110),
        ("上期,本期", "110,72", "上季度", "上期", 110),
        ("上期,本期", "110,72", "上年同期", None, None),
        ("上期,本期", "110,72", "去年同期", None, None),
        ("2026Q1,2026Q2,2026Q3", "110,72,88", "上期", "2026Q2", 72),
        ("2026Q1,2026Q2,2026Q3", "110,72,88", "上季度", "2026Q2", 72),
        ("2026Q1,2026Q2,2026Q3", "110,72,88", "上年同期", None, None),
        ("2026Q1,2026Q2,2026Q3", "110,72,88", "去年同期", None, None),
        ("2025Q3,2026Q2,2026Q3", "110,72,88", "上年同期", "2025Q3", 110),
        ("2026Q3,2025Q3,2026Q2", "88,110,72", "去年同期", "2025Q3", 110),
        ("2026Q1,2025Q4", "88,72", "上季度", "2025Q4", 72),
        ("2025FY,2026Q2,2026Q3", "110,72,88", "去年", "2025FY", 110),
        ("2025Q3,2026Q2,2026Q3", "110,72,88", "上年", None, None),
    ],
)
async def test_attachment_relative_periods_through_harness(
    headers: str, values: str, query: str, expected: str | None, amount: int | None
) -> None:
    upload = table(headers, values)
    req = v.ResearchRequestCreateV3(
        schema_version="3.0",
        as_of=datetime(2026, 10, 29, tzinfo=UTC),
        source_policy="attachments_only",
        question=f"{query}经营现金流是多少?",
        material_refs=[upload[0].material_id],
    )
    grants = v.V3PermissionSet(
        schema_version="3.0",
        enabled_plugin_ids=list(v.PLUGIN_IDS),
        allow_raw_disclosure_text=True,
        allow_external_model_export=False,
        allow_governed_web=False,
    )
    output = await run_research(req, grants, session_id=uuid4(), materials=[upload])
    assert output.calls == ["read_material"]
    report = output.report
    if expected is None:
        assert report.completeness_status == "insufficient_evidence"
        assert not report.summary_30s.metrics and not output.evidence
        assert "72" not in report.summary_30s.core_answer
        assert "缺少" in "".join(report.gaps)
    else:
        (metric,) = report.summary_30s.metrics
        assert (metric.period, metric.value, metric.unit) == (expected, amount, "百万元")
        bound = output.evidence[metric.evidence_ids[0]]
        assert bound.table_preview
        assert bound.table_preview.highlighted_col_idx == headers.split(",").index(expected) + 2


@pytest.mark.parametrize(
    ("headers", "query", "expected"),
    [
        ("上年,上年同期,上期,本期", "去年同期", "上年同期"),
        ("上年,去年同期,上期,本期", "上年同期", "去年同期"),
        ("上年同期,本期", "上期", None),
        ("上年同期,本期", "去年", None),
        ("上年,上年同期,本期", "去年", "上年"),
        ("2025Q1-Q3,2025Q3,2026Q1-Q3", "上年同期", "2025Q1-Q3"),
        ("2025Q1-Q3,2025Q3,2026Q3", "上年同期", "2025Q3"),
        ("2025Q1-Q3,2026Q3", "上年同期", None),
        ("2025Q3,2026Q1-Q3", "上年同期", None),
        ("2025Q1-Q3,2026年前三季度", "去年同期", "2025Q1-Q3"),
        ("2025FY,2025Q4,2026FY", "上年同期", "2025FY"),
        ("2025FY,2026Q1", "上季度", None),
        ("2026Q1,2026Q3", "上季度", None),
        ("2025H1,2026H1", "去年同期", "2025H1"),
        ("2025Q1,2025Q1-Q3", "2025Q1", "2025Q1"),
    ],
)
def test_period_shapes_and_relative_headers(headers: str, query: str, expected: str | None) -> None:
    _, text = table(headers, ",".join("1" for _ in headers.split(",")))
    matches = select_period(material_cells(text), query + "经营现金流")
    assert [m.period for m in matches] == ([expected] if expected else [])


def test_missing_current_value_does_not_move_the_reference_period() -> None:
    _, text = table("2025Q2,2026Q2,2026Q3", "20,72,")
    assert not select_period(material_cells(text), "上年同期经营现金流")
