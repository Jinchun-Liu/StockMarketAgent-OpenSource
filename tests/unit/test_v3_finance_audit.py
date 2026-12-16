"""Regression checks for financial input, bounded transport and frozen pages."""

import gzip
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest

from stock_assistant.contracts import finance_v3 as f
from stock_assistant.contracts import research_v3 as v
from stock_assistant.modules.research import finance_lab, v3_catalog
from stock_assistant.modules.research.finance_pages import batches, page
from stock_assistant.platform.llm.openai_responses import _parse_output
from stock_assistant.platform.sources import sec_edgar as sec

AT = datetime(2025, 12, 1, tzinfo=UTC)


def test_directory_short_tickers_and_background():
    extra = tuple(
        v3_catalog.Issuer("XNYS:" + symbol, "0000000001", (symbol + " Corp",), AT)
        for symbol in ("AI", "IT", "ON", "A")
    )

    def resolve(q):
        return v3_catalog.resolve(v.ResolveQueryV3(schema_version="3.0", as_of=AT, q=q), extra)

    assert not resolve("it is on a roll").candidates
    assert resolve("AI 动态").candidates[0].ref == "XNYS:AI"
    assert resolve("on").candidates[0].ref == "XNYS:ON"
    assert len(resolve("XNYS:AI 与英伟达").candidates) == 2
    answer = v3_catalog.without_background(resolve("在当前利率与 AI 浪潮下你看好英伟达吗"))
    assert [c.ref for c in answer.candidates] == ["XNAS:NVDA"]
    assert not answer.needs_confirmation


@pytest.mark.parametrize("kind", ["web_search_preview_call", "web_search_call"])
def test_zero_width_citation(kind):
    web = []
    note = dict(
        type="url_citation",
        url="https://www.reuters.com/a",
        title=" " + ("文" * 700),
        start_index=2,
        end_index=2,
    )
    _parse_output(
        {
            "output": [
                dict(type=kind, id="search"),
                dict(
                    type="message",
                    content=[
                        dict(
                            type="output_text",
                            text="引用",
                            annotations=[
                                note,
                                dict(note, end_index=3, url="https://www.reuters.com/b"),
                            ],
                        )
                    ],
                ),
            ]
        },
        web,
    )
    assert len(web) == 1 and web[0].title == "文" * 512 and web[0].start == web[0].end == 2


class Compressed(httpx.AsyncByteStream):
    def __init__(self, body):
        self.body = gzip.compress(body, compresslevel=1)

    async def __aiter__(self):
        for i in range(0, len(self.body), 1024):
            yield self.body[i : i + 1024]


async def test_streamed_companyfacts_and_eastern_acceptance(monkeypatch):
    issuer = sec.resolve_issuer("NVDA", AT)
    acc = "0001045810-25-000001"
    row = dict(start="2024-01-01", end="2024-12-31", val=5000000, accn=acc, form="10-K")
    obj = {
        "cik": issuer.cik,
        "facts": {"us-gaap": {"Revenues": {"units": {"USD": [row]}}}},
        "padding": "x" * (20 * 1024**2),
    }
    response = httpx.Response(
        200, headers={"Content-Encoding": "gzip"}, stream=Compressed(json.dumps(obj).encode())
    )
    payload = json.loads(await sec._read_json_bytes(response))
    for stamp, hour in (
        ("20250220163000", 21),
        ("2025-07-20T16:30:00", 20),
        ("2025-07-20T16:30:00Z", 16),
    ):
        doc = dict(
            form="10-K",
            acceptanceDateTime=stamp,
            filingDate="2025-02-20",
            primaryDocument="report.htm",
        )
        (fact,) = sec.parse_companyfacts(issuer, {acc: doc}, payload, AT)
        assert (
            fact.known_at == fact.disclosed_at
            and fact.known_at.hour == hour
            and fact.fetched_at == AT
        )
    monkeypatch.setattr(sec, "_MAX_BYTES", 65536)
    with pytest.raises(ValueError, match="too large"):
        await sec._read_json_bytes(
            httpx.Response(
                200, headers={"Content-Encoding": "gzip"}, stream=Compressed(b"x" * 65537)
            )
        )


def test_lab_pairwise_histogram_and_duplicate_dates():
    mid = uuid4()
    material = v.UserMaterialV3(
        schema_version="3.0",
        material_id=mid,
        kind="csv",
        display_name="table.csv",
        size_bytes=200,
        status="ready",
        skipped_ranges=[],
        low_confidence_cells=[],
        expires_at=AT + timedelta(days=1),
    )
    body = f.LabPreviewV3.model_validate(
        dict(
            schema_version="3.1",
            mode="confirm",
            table_id="data",
            subject_ref=None,
            currency=None,
            timezone=None,
            adjustment=None,
            date_format="iso",
            columns=[
                dict(
                    schema_version="3.1",
                    column_id=cid,
                    label="day" if cid == "A" else cid.lower(),
                    role="date" if cid == "A" else "value",
                    unit="USD",
                    multiplier="1",
                )
                for cid in "ABCD"
            ],
        )
    )
    rows = ["data!A1\tday\tb\tc\td"] + [
        f"data!A{i}\t2024-01-01\t{x}\t{y}\t7"
        for i, (x, y) in enumerate([(0, 4), (1, 2), (2, 0), (1, "")], 2)
    ]
    result = finance_lab.analyze(material, "\n".join(rows), body, AT, uuid4(), {}, preview=False)
    series = [s for part in result for s in part.series]
    hist = {s.metric_id: s.points for s in series if s.plot == "histogram"}
    assert [p.value for p in hist["B"]] == [1, 3] and [p.value for p in hist["D"]] == [4]
    matrix = {s.metric_id: s.points for s in series if s.plot == "heatmap"}
    assert (
        matrix["B"][1].value == -1 and matrix["B"][2].incomparable_reason == "insufficient_samples"
    )
    assert [(p.series, p.period) for row in matrix.values() for p in row] == [
        (y, x) for y in "bcd" for x in "bcd"
    ]
    assert matrix["C"][0].value == matrix["B"][1].value
    assert [str(p.value) for p in result[0].stats[0].items[:5]] == [
        "4",
        "0",
        "1.00",
        "1.00",
        "0.8165",
    ]
    assert len({s.metric_id for s in series if s.panel_id == "lab_trend"}) == 12


def test_dynamic_page_budgets_preserve_all_points():
    sources = {}
    series = []
    for i in range(9):
        points = []
        for j in range(160):
            ref = f"sec:{i}-{j}"
            sources[ref] = f.AnalysisSourceV3(
                schema_version="3.1",
                evidence_id=ref,
                source_id="sec-edgar",
                kind="official_filing",
                title="中文" * 250,
                url=None,
                locator="表" * 500,
                disclosed_at=AT,
                retrieved_at=AT,
                known_at=AT,
            )
            points.append(
                v.ChartDataPointV3(
                    schema_version="3.0",
                    label="x",
                    unit="USD",
                    period=str(j),
                    value=Decimal(j),
                    chart_point_id=ref,
                    evidence_ids=[ref],
                    known_at=AT,
                    calculation_id="calc:" + ref,
                )
            )
        series.append(
            f.MetricSeriesV3(
                schema_version="3.1",
                panel_id="income",
                metric_id=str(i),
                subject_ref="NVDA",
                window=f.WindowV3.FY,
                plot="line",
                role="value",
                points=points,
                label="x",
                unit="USD",
            )
        )
    seen = []
    for data, refs in batches(series, sources, []):
        result = page(
            "fundamentals",
            AT,
            "dev_only_unverified",
            sid=uuid4(),
            version=1,
            series=data,
            sources=refs,
        )
        assert len(result.model_dump_json().encode()) < 1000000 and len(refs) <= 512
        seen.extend(p.chart_point_id for s in data for p in s.points)
    assert seen == list(sources)
    for s in series:
        for p in s.points:
            p.evidence_ids = [next(iter(sources))]
    counts = [sum(len(s.points) for s in data) for data, _ in batches(series, sources, [])]
    assert counts == [960, 480]


def test_event_limit_is_applied_before_daily_and_weekly_validation():
    from stock_assistant.modules.research.finance_market import market, synthetic_bars

    subject = "demo-yuanchuan"
    prices = synthetic_bars(subject, AT)
    events = {f"sec:{i}": prices[0].known_at for i in range(22)}
    for window in (f.WindowV3.DAY, f.WindowV3.WEEK):
        candles, _, _ = market(
            subject,
            prices[:5],
            window,
            {},
            as_of=AT,
            currency="CNY",
            timezone="Asia/Shanghai",
            events=events,
        )
        assert len(candles[0].event_ids) == 16


@pytest.mark.parametrize(
    ("phrase", "refs", "confirm"),
    [
        ("宏观经济下对比英伟达和 AMD", ["XNAS:NVDA", "XNAS:AMD"], False),
        ("NVID", ["XNAS:NVDA"], True),
        (
            "对比 603986.SH 与 AMD 的 artificial intelligence 业务",
            ["XSHG:603986", "XNAS:AMD"],
            False,
        ),
    ],
)
def test_round2_continuation_only_uses_instrument_matches(phrase, refs, confirm):
    from stock_assistant.modules.research.v3_tools import resolve_scope

    result = resolve_scope(phrase, AT, for_follow_up=True)
    assert [item.ref for item in result.candidates] == refs
    assert result.needs_confirmation is confirm
