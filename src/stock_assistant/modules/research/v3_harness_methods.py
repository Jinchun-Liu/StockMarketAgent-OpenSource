"""V3 method catalogue. Legacy identifiers resolve before any permission decision."""

from functools import cache

from stock_assistant.contracts import research_v3 as v
from stock_assistant.modules.research.v3_catalog import methods as method_catalog

CASH = "financial-data"
READ = "investment-checklist"
PEER = "industry-funnel"
REVISION = "news-pulse"
ALIASES = {
    "cash-flow-earnings-quality": CASH,
    "cash-flow-and-earnings-quality": CASH,
    "cashflow-quality": CASH,
    "cash-flow-quality": CASH,
    "盈利质量分析": CASH,
    "现金流与盈利质量": CASH,
    "earnings-review": CASH,
    "earnings-team": CASH,
    "peer-comparison": PEER,
    "revision-chain": REVISION,
    "filings-reading": READ,
}


def canonical(name: str) -> str:
    name = name.strip().casefold().replace("_", "-")
    return ALIASES.get(name, name)


@cache
def _catalog() -> v.MethodCatalogV3:
    return method_catalog()


class Methods:
    def __init__(self, preferences: v.MethodPreferencesV3) -> None:
        self.required = {canonical(x) for x in preferences.required}
        self.excluded = {canonical(x) for x in preferences.excluded}
        self.allowed = {
            m.method_id: m
            for m in _catalog().items
            if m.tool_status == "available"
            and m.method_id not in self.excluded
            and (preferences.auto_enabled or m.method_id in self.required)
        }
        self.loaded: set[str] = set()
        self.results: dict[str, list[str]] = {}
        self.links: dict[str, list[str]] = {}

    def load(self, key: str) -> v.MethodDetailSpecV3:
        if key not in self.allowed:
            raise PermissionError("method not enabled")
        self.loaded.add(key)
        return self.allowed[key].detail

    def ledger(self, gaps: list[str]) -> list[v.MethodExecutionLedgerItemV3]:
        entries = []
        for key in sorted(self.loaded | self.required | self.excluded):
            refs = self.results.get(key, [])
            links = self.links.get(key, [])
            if key in self.required and not links:
                gaps.append(f"必用方法 {key} 不可用或资料不全, 请补充授权的可比报表及明细。")
            entries.append(
                v.MethodExecutionLedgerItemV3(
                    schema_version="3.0",
                    method_id=key,
                    version=self.allowed[key].version if key in self.allowed else "3.0",
                    loaded=key in self.loaded,
                    invoked=bool(refs),
                    verified=bool(refs and links),
                    tool_result_refs=sorted(refs),
                    bound_refs=links,
                    skipped_reason="本次禁用"
                    if key in self.excluded
                    else "方法不可用"
                    if key not in self.allowed
                    else None,
                )
            )
        return entries
