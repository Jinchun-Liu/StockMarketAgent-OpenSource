"""SEC v4 unit, exact source and fiscal-boundary regressions (synthetic disclosures)."""

from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import Mock

import pytest

from stock_assistant.contracts.finance_v3 import WindowV3
from stock_assistant.modules.research.finance_math import Fact, Traces
from stock_assistant.modules.research.finance_metrics import fundamentals
from stock_assistant.platform.sources import sec_edgar as sec

_AT = datetime(2026, 12, 1, tzinfo=UTC)
_SUBJECT = "XNAS:NVDA"
_START = date(2024, 1, 29)
_END = date(2025, 1, 26)


def test_sec_units_priorities_dei_and_legacy_replay() -> None:
    issuer = sec.resolve_issuer(_SUBJECT, _AT)
    assert issuer
    acc = "0001045810-25-000003"
    index = {acc: {"form": "10-K", "filingDate": "2025-02-20", "primaryDocument": "test.htm"}}

    def item(unit: str, value: str, *, instant: bool = False) -> dict[str, object]:
        raw = {"end": str(_END), "val": value, "form": "10-K", "accn": acc}
        if not instant:
            raw["start"] = str(_START)
        return {"units": {unit: [raw]}}

    concepts = {
        "WeightedAverageNumberOfDilutedSharesOutstanding": item("shares", "300"),
        "WeightedAverageNumberOfSharesOutstandingBasic": item("shares", "280"),
        "EarningsPerShareDiluted": item("USD/shares", "1.23"),
        "CommonStockSharesOutstanding": item("shares", "290", instant=True),
        "InventoryNet": item("USD", "456", instant=True),
        "ResearchAndDevelopmentExpense": item("USD", "123"),
        "Revenues": item("shares", "100"),
        "Liabilities": item("USD/shares", "10", instant=True),
        "CashAndCashEquivalentsAtCarryingValue": item("USD", "26", instant=True),
        "CashCashEquivalentsAndShortTermInvestments": item("USD", "38", instant=True),
    }
    payload = {
        "cik": issuer.cik,
        "facts": {
            "us-gaap": concepts,
            "dei": {"EntityCommonStockSharesOutstanding": item("shares", "291", instant=True)},
            "ifrs-full": {"Inventories": item("EUR", "398", instant=True)},
        },
    }
    facts = sec.parse_companyfacts(issuer, index, payload, _AT)
    assert {(f.basis, f.metric_id, f.unit, str(f.value)) for f in facts} == {
        ("us-gaap", "diluted_shares", "shares", "300"),
        ("us-gaap", "eps_diluted", "USD/shares", "1.23"),
        ("us-gaap", "common_shares", "shares", "290"),
        ("us-gaap", "inventory", "USD", "456"),
        ("us-gaap", "rd", "USD", "123"),
        ("us-gaap", "cash", "USD", "38"),
        ("dei", "common_shares", "shares", "291"),
        ("ifrs-full", "inventory", "EUR", "398"),
    }
    legacy = sec.FACTS.dump_json([facts[0]], exclude={"__all__": {"fetched_at"}})
    assert sec.FACTS.validate_json(legacy) == [replace(facts[0], fetched_at=None)]


def _fact(metric: str, value: int, end: date, *, instant: bool = False) -> Fact:
    return Fact(
        _SUBJECT,
        metric,
        Decimal(value) * 1_000_000,
        "USD",
        None if instant else _START,
        end,
        _AT,
        f"sec:{metric}:{end}",
        document_key=f"test:{end}",
    )


def test_fy_less_nine_months_uses_matching_metric_and_ordered_inputs() -> None:
    ends = [date(2024, 4, 28), date(2024, 7, 28), date(2024, 10, 27), _END]
    amounts = {
        "revenue": 100,
        "net_income": 12,
        "gross_profit": 60,
        "operating_income": 20,
        "rd": 5,
        "cfo": 15,
        "capex": 4,
    }
    facts = [
        _fact(name, amount * i, end)
        for i, end in enumerate(ends, 1)
        for name, amount in amounts.items()
    ]
    # A different nine-month endpoint for another metric must not shadow Oct 27.
    facts.append(_fact("sga", 8, date(2024, 10, 31)))
    traces: Traces = {}
    for window, multiple in ((WindowV3.QUARTER, 1), (WindowV3.TTM, 4)):
        series, gaps = fundamentals(facts, [_SUBJECT], window, traces)
        points = {s.metric_id: s.points[-1] for s in series if s.role == "value"}
        assert "insufficient_quarters" not in gaps
        for name, amount in (amounts | {"fcf": 11}).items():
            assert points[name].value == amount * multiple
        assert points["operating_margin"].value == 20
        assert points["rd_ratio"].value == 5
        if window == WindowV3.QUARTER:
            q4 = points["fcf"]
            assert q4.period == "2024-10-28/2025-01-26" and q4.calculation_id
            trace = traces[q4.calculation_id]
            assert "((x-x)-(x-x))/1000000" in trace.formula
            assert [p.value for p in trace.inputs] == [60000000, 45000000, 16000000, 12000000]


def test_liabilities_precedence_same_filing_and_historical_gap() -> None:
    previous = replace(_fact("revenue", 10, date(2024, 1, 28)), start=date(2023, 1, 30))
    facts = [previous, _fact("revenue", 11, _END)]
    facts.extend(
        _fact(name, amount, _END, instant=True)
        for name, amount in (("assets", 100), ("equity", 40), ("inventory", 9))
    )

    def check(amount: int, formula: str, labels: list[str]) -> None:
        traces: Traces = {}
        series, gaps = fundamentals(facts, [_SUBJECT], WindowV3.FY, traces)
        assert "source_unavailable inventory" not in gaps
        assert "source_unavailable liabilities" not in gaps
        assert "source_unavailable cash" in gaps
        before, current = next(
            s.points
            for s in series
            if s.panel_id == "balance" and s.metric_id == "liabilities" and s.role == "value"
        )
        assert before.is_missing and current.value == amount and current.calculation_id
        trace = traces[current.calculation_id]
        assert f" {formula}/1000000" in trace.formula
        assert [p.label for p in trace.inputs] == labels

    check(60, "(x-x)", ["assets", "equity"])
    facts.extend(
        [
            _fact("liabilities_current", 12, _END, instant=True),
            replace(_fact("liabilities_noncurrent", 34, _END, instant=True), document_key="other"),
        ]
    )
    check(60, "(x-x)", ["assets", "equity"])
    facts[-1] = replace(facts[-1], document_key=facts[-2].document_key)
    check(46, "(x+x)", ["liabilities_current", "liabilities_noncurrent"])
    facts.append(_fact("liabilities", 52, _END, instant=True))
    check(52, "x", ["liabilities"])


def test_bilingual_seed_identity_and_listing_cutoff() -> None:
    for name, ticker, cik in (
        ("拼多多", "XNAS:PDD", "0001737806"),
        ("阿里巴巴", "XNYS:BABA", "0001577552"),
        ("Palantir", "XNAS:PLTR", "0001321655"),
        ("礼来", "XNYS:LLY", "0000059478"),
    ):
        issuer = sec.resolve_issuer(name, _AT)
        assert issuer and issuer.cik == cik and issuer.ref == ticker
        assert issuer == sec.resolve_issuer(ticker, _AT)
    assert sec.resolve_issuer("安谋", datetime(2022, 1, 1, tzinfo=UTC)) is None


@pytest.mark.parametrize("case", ["needed", "timeout", "complete", "no_files", "invalid", "one"])
async def test_bounded_sec_archives_preserve_recent(
    case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    issuer = sec.resolve_issuer(_SUBJECT, _AT)
    assert issuer
    client = sec.SecEdgar(Mock())
    prefix = f"CIK{issuer.cik}"
    names = [f"{prefix}-submissions-{i:03d}.json" for i in range(1, 7)]
    requests: list[str] = []

    def filing(year: int) -> dict[str, str]:
        return {
            "accessionNumber": f"{issuer.cik}-{year % 100:02d}-000001",
            "form": "10-K",
            "primaryDocument": "test.htm",
            "filingDate": f"{year}-02-28",
        }

    def index(years: list[int]) -> dict[str, list[str]]:
        return {key: [filing(year)[key] for year in years] for key in filing(2026)}

    async def cached(kind, resource, url, normalize):
        if kind == "facts":
            observations = [
                {
                    "accn": filing(y)["accessionNumber"],
                    "form": "10-K",
                    "start": f"{y - 1}-01-01",
                    "end": f"{y - 1}-12-31",
                    "val": y,
                }
                for y in range(2019, 2027)
            ]
            facts = {"us-gaap": {"Revenues": {"units": {"USD": observations}}}}
            return normalize({"cik": issuer.cik, "facts": facts}, _AT)
        if url == f"https://data.sec.gov/submissions/{prefix}.json":
            years = list(range(2019, 2027)) if case == "complete" else [2026]
            files = [
                {"name": name, "filingFrom": "2020-01-01", "filingTo": "2025-12-31"}
                for name in [
                    "../" + names[0],
                    "CIK0000000001-submissions-001.json",
                    names[0] + "?x",
                ]
            ]
            if case != "invalid":
                files.extend(
                    {
                        "name": name,
                        "filingFrom": f"{2025 - i}-01-01",
                        "filingTo": f"{2025 - i}-12-31",
                    }
                    for i, name in enumerate(names)
                )
            return normalize(
                {
                    "cik": issuer.cik,
                    "filings": {
                        "recent": index(years),
                        "files": files if case != "no_files" else [],
                    },
                },
                _AT,
            )
        assert kind == "submissions" and url == "https://data.sec.gov/submissions/" + resource
        requests.append(resource)
        if case == "timeout":
            raise TimeoutError
        if case == "one":
            return normalize(index(list(range(2019, 2026))), _AT)
        return normalize(index([2025 - names.index(resource)]), _AT)

    monkeypatch.setattr(client, "_cached", cached)
    result = await client.collect(issuer)
    assert requests == {"needed": names[:4], "timeout": names[:1], "one": names[:1]}.get(case, [])
    assert len(result) == {"needed": 5, "complete": 8, "one": 8}.get(case, 1)
    assert result[-1].value == 2026
