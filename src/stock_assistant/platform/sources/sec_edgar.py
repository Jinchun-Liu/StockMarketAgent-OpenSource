"""SEC EDGAR development-only metadata connector and PIT XBRL normalization."""

import asyncio
import hashlib
import json
import os
import re
import unicodedata
import zlib
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx
from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import AsyncEngine

from stock_assistant.common.time import utc_now
from stock_assistant.config.yaml_config import load_versioned_config
from stock_assistant.contracts import ingestion as i
from stock_assistant.contracts.common import OperationContext
from stock_assistant.modules.research.finance_math import Fact, key
from stock_assistant.modules.research.v3_catalog import SEEDS, Issuer
from stock_assistant.platform.db.v3_transactions import rows, write
from stock_assistant.ports.ingestion import RightsPolicyPort, SourceRegistryPort

PARSER = "sec.v4"
FACTS = TypeAdapter(list[Fact])
ISSUERS = TypeAdapter(list[Issuer])
TAGS = {
    "revenue": (
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "Revenues",
        "SalesRevenueNet",
    ),
    "gross_profit": ("GrossProfit",),
    "net_income": ("NetIncomeLoss",),
    "cfo": ("NetCashProvidedByUsedInOperatingActivities",),
    "capex": (
        "PaymentsToAcquirePropertyPlantAndEquipment",
        "PaymentsToAcquirePropertyPlantAndEquipmentAndIntangibleAssets",
        "PaymentsToAcquireProductiveAssets",
    ),
    "operating_income": ("OperatingIncomeLoss",),
    "cost_of_revenue": ("CostOfRevenue", "CostOfGoodsAndServicesSold"),
    "assets": ("Assets",),
    "liabilities": ("Liabilities",),
    "equity": ("StockholdersEquity",),
    "liabilities_current": ("LiabilitiesCurrent",),
    "liabilities_noncurrent": ("LiabilitiesNoncurrent",),
    "liabilities_and_equity": ("LiabilitiesAndStockholdersEquity",),
    "cash": (
        "CashCashEquivalentsAndShortTermInvestments",
        "CashAndCashEquivalentsAtCarryingValue",
        "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
    ),
    "short_term_investments": (
        "MarketableSecuritiesCurrent",
        "ShortTermInvestments",
        "AvailableForSaleSecuritiesDebtSecuritiesCurrent",
    ),
    "inventory": ("InventoryNet", "Inventories"),
    "receivables": (
        "AccountsReceivableNetCurrent",
        "ReceivablesNetCurrent",
        "AccountsNotesAndLoansReceivableNetCurrent",
    ),
    "diluted_shares": (
        "WeightedAverageNumberOfDilutedSharesOutstanding",
        "WeightedAverageNumberOfShareOutstandingBasicAndDiluted",
        "WeightedAverageNumberOfSharesOutstandingBasic",
    ),
    "common_shares": ("CommonStockSharesOutstanding",),
    "eps_diluted": ("EarningsPerShareDiluted", "EarningsPerShareBasicAndDiluted"),
    "depreciation": (
        "DepreciationDepletionAndAmortization",
        "DepreciationAndAmortization",
        "Depreciation",
    ),
    "investing_cf": ("NetCashProvidedByUsedInInvestingActivities",),
    "financing_cf": ("NetCashProvidedByUsedInFinancingActivities",),
    "rd": ("ResearchAndDevelopmentExpense",),
    "sga": ("SellingGeneralAndAdministrativeExpense",),
}
IFRS = {
    "revenue": ("Revenue",),
    "gross_profit": ("GrossProfit",),
    "net_income": ("ProfitLoss",),
    "operating_income": ("ProfitLossFromOperatingActivities",),
    "cost_of_revenue": ("CostOfSales",),
    "cfo": ("CashFlowsFromUsedInOperatingActivities",),
    "assets": ("Assets",),
    "liabilities": ("Liabilities",),
    "equity": ("Equity",),
    "cash": ("CashAndCashEquivalents",),
    "liabilities_current": ("CurrentLiabilities",),
    "liabilities_noncurrent": ("NoncurrentLiabilities",),
    "liabilities_and_equity": ("EquityAndLiabilities",),
    "inventory": ("Inventories",),
    "receivables": ("TradeAndOtherCurrentReceivables", "CurrentTradeReceivables"),
    "rd": ("ResearchAndDevelopmentExpense",),
    "sga": ("SellingGeneralAndAdministrativeExpense",),
    "depreciation": ("DepreciationAndAmortisationExpense", "DepreciationExpense"),
    "diluted_shares": ("AdjustedWeightedAverageShares", "WeightedAverageShares"),
    "common_shares": ("NumberOfSharesOutstanding",),
    "eps_diluted": ("DilutedEarningsLossPerShare",),
    "capex": ("PurchaseOfPropertyPlantAndEquipment",),
}
DEI_TAGS = {"common_shares": ("EntityCommonStockSharesOutstanding",)}
BALANCES = {
    "assets",
    "liabilities",
    "liabilities_current",
    "liabilities_noncurrent",
    "liabilities_and_equity",
    "equity",
    "cash",
    "short_term_investments",
    "inventory",
    "receivables",
    "common_shares",
}


def _matches_unit(metric: str, unit: str) -> bool:
    if metric in {"diluted_shares", "common_shares"}:
        return unit == "shares"
    pattern = "[A-Z]{3}/shares" if metric == "eps_diluted" else "[A-Z]{3}"
    return re.fullmatch(pattern, unit) is not None


_MAX_BYTES = 40 * 1024 * 1024


async def _read_json_bytes(response: httpx.Response) -> bytes:
    encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
    if encoding not in {"identity", "gzip"}:
        raise ValueError("unsupported encoding")
    # Buffered transports have already applied HTTP content decoding.
    if response.is_stream_consumed:
        if len(response.content) > _MAX_BYTES:
            raise ValueError("SEC response too large")
        return response.content
    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS) if encoding == "gzip" else None
    body = bytearray()
    try:
        async for block in response.aiter_raw(65536):
            while block:
                part = (
                    decoder.decompress(block, min(65536, _MAX_BYTES + 1 - len(body)))
                    if decoder
                    else block
                )
                if len(body) + len(part) > _MAX_BYTES:
                    raise ValueError("SEC response too large")
                body.extend(part)
                block = decoder.unconsumed_tail if decoder else b""
                if decoder and decoder.unused_data:
                    raise ValueError("unexpected gzip trailer")
    except zlib.error as exc:
        raise ValueError("invalid gzip") from exc
    if decoder and not decoder.eof:
        raise ValueError("truncated gzip")
    return bytes(body)


def parse_tickers(payload: dict[str, Any], known_at: datetime) -> tuple[Issuer, ...]:
    found = {}
    for row in payload["data"]:
        item = dict(zip(payload["fields"], row, strict=True))
        exchange = {"Nasdaq": "XNAS", "NYSE": "XNYS"}.get(item.get("exchange", ""))
        ticker = str(item.get("ticker", "")).strip().upper()
        cik = str(item.get("cik", ""))
        name = str(item.get("name", "")).strip()
        if (
            exchange
            and re.fullmatch(r"[A-Z][A-Z0-9.-]{0,15}", ticker)
            and re.fullmatch(r"[0-9]{1,10}", cik)
            and int(cik)
            and name
        ):
            ref = f"{exchange}:{ticker}"
            found[ref, cik] = Issuer(ref, cik.zfill(10), (name[:256],), known_at)
    return tuple(found.values())


def resolve_issuer(query: str, at: datetime, extra: tuple[Issuer, ...] = ()) -> Issuer | None:
    token = unicodedata.normalize("NFKC", query).strip().casefold()
    matches = {
        (x.ref, x.cik): x
        for x in (*extra, *SEEDS)
        if x.known_at <= at
        and (not x.valid_until or x.valid_until > at)
        and token in {t.casefold() for t in (x.ref, x.ref.split(":")[1], *x.aliases)}
    }
    return next(iter(matches.values())) if len(matches) == 1 else None


def filings(payload: dict[str, Any]) -> dict[str, dict[str, str]]:
    recent = payload.get("filings", {}).get("recent", payload)
    result = {}
    for idx, acc in enumerate(recent.get("accessionNumber", [])):
        if not re.fullmatch(r"\d{10}-\d{2}-\d{6}", acc):
            continue
        record = {
            k: str(recent[k][idx])
            for k in ("form", "primaryDocument", "acceptanceDateTime", "filingDate")
            if idx < len(recent.get(k, []))
        }
        if record.get("form", "").removesuffix("/A") in {
            "10-K",
            "10-Q",
            "20-F",
            "6-K",
        } and re.fullmatch(
            r"[\w-][\w.-]*\.html?", record.get("primaryDocument", ""), re.ASCII | re.I
        ):
            result[acc] = record
    return result


def _annual_coverage(index: dict[str, dict[str, str]]) -> int:
    return len(
        {
            doc["filingDate"][:4]
            for doc in index.values()
            if doc.get("filingDate") and doc["form"] in {"10-K", "20-F"}
        }
    )


def _history_files(
    payload: dict[str, Any], cik: str, recent: dict[str, dict[str, str]], at: datetime
) -> list[str]:
    """Keep only SEC-named pages overlapping the eight-year filing window."""
    cutoff = at.date() - timedelta(days=8 * 366)
    filing_dates = [doc["filingDate"] for doc in recent.values() if doc.get("filingDate")]
    if filing_dates and min(filing_dates) <= cutoff.isoformat():
        return []
    pages: dict[str, date] = {}
    files = payload.get("filings", {}).get("files")
    if not isinstance(files, list):
        return []
    for page in files:
        if not isinstance(page, dict):
            continue
        name = str(page.get("name"))
        if not re.fullmatch(rf"CIK{cik}-submissions-[0-9]{{3}}\.json", name):
            continue
        try:
            first = date.fromisoformat(page["filingFrom"])
            last = date.fromisoformat(page["filingTo"])
        except (KeyError, ValueError, TypeError):
            continue
        if first <= last and last >= cutoff and first <= at.date():
            pages[name] = last
    return sorted(pages, key=lambda name: (pages[name], name), reverse=True)[:4]


def parse_companyfacts(
    issuer: Issuer, index: dict[str, dict[str, str]], payload: dict[str, Any], seen: datetime
) -> list[Fact]:
    """Use actual durations for comparative and 53-week periods, ignoring frame/fy."""
    if str(payload["cik"]).zfill(10) != issuer.cik or seen.utcoffset() is None:
        raise ValueError("invalid filing identity")
    selected: dict[tuple[object, ...], tuple[int, list[Fact]]] = {}
    for taxonomy, mapping in (("us-gaap", TAGS), ("ifrs-full", IFRS), ("dei", DEI_TAGS)):
        concepts = payload["facts"].get(taxonomy, {})
        for metric, tags in mapping.items():
            for priority, tag in enumerate(tags):
                for unit, items in concepts.get(tag, {}).get("units", {}).items():
                    if not _matches_unit(metric, unit):
                        continue
                    for raw in items:
                        acc = raw.get("accn")
                        if acc not in index or raw.get("segment") or raw.get("dimensions"):
                            continue
                        doc = index[acc]
                        form = doc["form"]
                        if raw.get("form") != form:
                            continue
                        try:
                            start = date.fromisoformat(raw["start"]) if raw.get("start") else None
                            end = date.fromisoformat(raw["end"])
                            if (start is None) != (metric in BALANCES) or end > seen.date():
                                continue
                            if start and not any(
                                abs((end - start).days + 1 - 91 * n) <= 15 for n in range(1, 5)
                            ):
                                continue
                            amount = Decimal(str(raw["val"]))
                            if not amount.is_finite() or abs(amount.adjusted()) > 34:
                                continue
                            stamp = doc.get("acceptanceDateTime")
                            if stamp and re.fullmatch(r"\d{14}", stamp):
                                disclosed = datetime.strptime(stamp, "%Y%m%d%H%M%S")
                            else:
                                disclosed = datetime.fromisoformat(stamp) if stamp else seen
                            if disclosed.utcoffset() is None:
                                disclosed = disclosed.replace(tzinfo=ZoneInfo("America/New_York"))
                            disclosed = disclosed.astimezone(UTC)
                            if (
                                disclosed > seen
                                or date.fromisoformat(raw.get("filed") or doc["filingDate"])
                                > seen.date()
                            ):
                                continue
                        except (InvalidOperation, KeyError, ValueError, TypeError):
                            continue
                        coord = (issuer.ref, issuer.cik, acc, taxonomy, metric, unit, start, end)
                        eid = "sec:" + key(*coord, tag, amount)
                        filename = doc["primaryDocument"]
                        base = f"https://www.sec.gov/Archives/edgar/data/{int(issuer.cik)}"
                        url = f"{base}/{acc.replace('-', '')}/{filename}"
                        fact = Fact(
                            issuer.ref,
                            metric,
                            amount,
                            unit,
                            start,
                            end,
                            disclosed,
                            eid,
                            form.endswith("/A"),
                            taxonomy,
                            UUID(key(PARSER, eid)),
                            disclosed.astimezone(UTC),
                            url,
                            f"{form} {acc} {taxonomy}:{tag} {unit} {start or ''}/{end}",
                            f"{issuer.ref} {form}",
                            f"{issuer.cik}:{acc}",
                            fetched_at=seen,
                        )
                        rank, existing = selected.setdefault(coord, (priority, []))
                        if rank == priority and fact not in existing:
                            existing.append(fact)
    return [f for _, group in selected.values() for f in group]


class SecPolicy:
    """The local registry profile only authorizes private development metadata."""

    def __init__(self) -> None:
        config = load_versioned_config("configs/sources.yaml")
        row = next(x for x in config.data["sources"] if x["id"] == "sec-edgar")
        rights = row["data_rights"]
        self.digest = hashlib.sha256(
            json.dumps(row, sort_keys=True, default=str).encode()
        ).hexdigest()
        self.enabled = bool(
            row["enabled"]
            and row["dev_live"]["release_tier"] == "dev_only"
            and row["dev_live"]["runtime_mode"] == "dev_live"
            and "official_filing" in row["capabilities"]
            and "noncommercial_private_research_preview" in rights["permitted_uses"]
            and {"fetch", "retain", "display"} <= set(rights["permitted_operations"])
            and rights["cache_allowed"] == "allowlisted_metadata_only"
            and not rights["expiry"]
        )
        self.descriptor = i.SourceDescriptor(
            schema_version="1.0",
            source_id="sec-edgar",
            display_name="SEC EDGAR",
            adapter_version=PARSER,
            source_tier=i.SourceTier.REGULATOR,
            enabled=self.enabled,
            authority=row["authority"],
            rights_registry_id=self.digest,
            capabilities=[
                i.SourceCapability(
                    capability="official_filing",
                    content_tier=i.ContentTier.REGULATOR,
                    fact_eligibility=i.FactEligibility.COMPANY_FACT,
                )
            ],
        )

    async def get_source(self, request: i.SourceRegistryLookup) -> i.SourceRegistryLookupResult:
        found = request.source_id == "sec-edgar"
        return i.SourceRegistryLookupResult(
            schema_version="1.0",
            found=found,
            source=self.descriptor if found else None,
            as_of=request.context.as_of,
        )

    async def list_sources(self, request: i.SourceRegistryQuery) -> i.SourceRegistryResult:
        return i.SourceRegistryResult(
            schema_version="1.0",
            sources=[self.descriptor] if self.enabled or request.include_disabled else [],
            as_of=request.context.as_of,
        )

    async def authorize(self, check: i.RightsCheck) -> i.RightsDecision:
        ok = (
            self.enabled
            and check.source_id == "sec-edgar"
            and check.rights_snapshot_hash == self.digest
            and check.content_category == "official_filing"
            and check.operation
            in {
                i.RightsOperation.FETCH,
                i.RightsOperation.CACHE_METADATA,
                i.RightsOperation.RETAIN,
                i.RightsOperation.DERIVE,
            }
            and check.permitted_use
            in {i.RightsPermittedUse.DISPLAY, i.RightsPermittedUse.NON_DISPLAY}
        )
        return i.RightsDecision(
            allowed=ok,
            reason_code="DEV_METADATA_ALLOWED" if ok else "RIGHTS_BLOCKED",
            decided_at=utc_now(),
            rights_snapshot_hash=self.digest,
        )


class SecEdgar:
    def __init__(
        self,
        engine: AsyncEngine,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        registry: SourceRegistryPort | None = None,
        policy: RightsPolicyPort | None = None,
    ) -> None:
        self.engine = engine
        self.transport = transport
        local = SecPolicy()
        self.descriptor = local.descriptor
        self.registry = registry or local
        self.policy = policy or local
        self.rights = local.digest

    async def permitted(self, ctx: OperationContext) -> bool:
        item = await self.registry.get_source(
            i.SourceRegistryLookup(schema_version="1.0", context=ctx, source_id="sec-edgar")
        )
        if item.source != self.descriptor or not self.descriptor.enabled:
            return False
        for op in (
            i.RightsOperation.FETCH,
            i.RightsOperation.RETAIN,
            i.RightsOperation.CACHE_METADATA,
            i.RightsOperation.DERIVE,
        ):
            result = await self.policy.authorize(
                i.RightsCheck(
                    context=ctx,
                    source_id="sec-edgar",
                    operation=op,
                    rights_snapshot_hash=self.rights,
                    content_category="official_filing",
                    permitted_use=i.RightsPermittedUse.DISPLAY,
                )
            )
            if not result.allowed or result.rights_snapshot_hash != self.rights:
                return False
        return True

    async def directory(self, at: datetime) -> tuple[Issuer, ...]:
        if not await self.permitted(OperationContext(schema_version="1.0", as_of=at)):
            return ()
        async with self.engine.connect() as db:
            data = await rows(
                db,
                """SELECT payload_json FROM v3_sec_cache WHERE resource_kind='tickers'
                AND resource_key='exchange' AND parser_version=:p AND rights_ref=:r AND
                expires_at>now()""",
                p=PARSER,
                r=self.rights,
            )
        return tuple(ISSUERS.validate_python(data[0]["payload_json"])) if data else ()

    async def _get(self, url: str, headers: dict[str, str]) -> tuple[httpx.Response, bytes]:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(25, connect=3), transport=self.transport, trust_env=False
        ) as client:
            for attempt in range(2):
                await asyncio.sleep(0.5)
                try:
                    async with client.stream("GET", url, headers=headers) as response:
                        if response.status_code == 304:
                            return response, b""
                        if not attempt and response.status_code in {429, 500, 502, 503, 504}:
                            delay = response.headers.get("Retry-After", "1")
                            if delay.isdigit() and int(delay) <= 3:
                                await asyncio.sleep(int(delay))
                                continue
                        response.raise_for_status()
                        return response, await _read_json_bytes(response)
                except (httpx.TimeoutException, httpx.NetworkError):
                    if attempt:
                        raise
        raise ValueError("SEC unavailable")

    async def _cached(
        self,
        kind: str,
        resource: str,
        url: str,
        normalize: Callable[[dict[str, Any], datetime], Any],
    ) -> Any:
        agent = os.getenv("SEC_EDGAR_USER_AGENT", "").strip()
        if not re.fullmatch(r"[ -~]+ [^\s@]+@[^\s@]+\.[^\s@]+", agent):
            raise ValueError("SEC user agent unavailable")
        args = dict(k=kind, x=resource, p=PARSER, r=self.rights)
        async with self.engine.connect() as conn:
            db = await conn.execution_options(isolation_level="AUTOCOMMIT")
            # Session lock serializes outbound starts and same-key refreshes across workers.
            await write(db, "SELECT pg_advisory_lock(hashtextextended('sec-edgar',0))")
            try:
                data = await rows(
                    db,
                    """SELECT *,expires_at>now() AS fresh FROM v3_sec_cache
                    WHERE resource_kind=:k AND resource_key=:x AND parser_version=:p AND
                    rights_ref=:r""",
                    **args,
                )
                old = data[0] if data else None
                if old and old["fresh"]:
                    return old["payload_json"]
                headers = {"User-Agent": agent, "Accept-Encoding": "gzip, identity"}
                if old and old["etag"]:
                    headers["If-None-Match"] = old["etag"]
                if old and old["last_modified"]:
                    headers["If-Modified-Since"] = old["last_modified"]
                response, body = await self._get(url, headers)
                now = utc_now()
                if old and response.status_code == 304:
                    value = old["payload_json"]
                else:
                    value = normalize(json.loads(body, parse_float=Decimal), now)
                ttl = timedelta(minutes=15) if kind == "submissions" else timedelta(days=1)
                await write(
                    db,
                    """INSERT INTO v3_sec_cache(resource_kind,resource_key,parser_version,
                    rights_ref,payload_json, etag, last_modified, fetched_at, expires_at)
                    VALUES(:k,:x,:p,:r, CAST(:j AS jsonb),:e,:m,:at,:end)
                    ON CONFLICT(resource_kind,resource_key,parser_version,rights_ref) DO UPDATE SET
                    payload_json=excluded.payload_json, etag=excluded.etag,
                    last_modified=excluded.last_modified,
                    fetched_at=excluded.fetched_at,expires_at=excluded.expires_at""",
                    **args,
                    j=json.dumps(value),
                    e=response.headers.get("etag", headers.get("If-None-Match")),
                    m=response.headers.get("last-modified", headers.get("If-Modified-Since")),
                    at=now,
                    end=now + ttl,
                )
                return value
            finally:
                await write(db, "SELECT pg_advisory_unlock(hashtextextended('sec-edgar',0))")

    async def refresh_directory(self) -> tuple[Issuer, ...]:
        if not await self.permitted(OperationContext(schema_version="1.0", as_of=utc_now())):
            return ()
        data = await self._cached(
            "tickers",
            "exchange",
            "https://www.sec.gov/files/company_tickers_exchange.json",
            lambda obj, at: ISSUERS.dump_python(list(parse_tickers(obj, at)), mode="json"),
        )
        return tuple(ISSUERS.validate_python(data))

    async def collect(self, issuer: Issuer) -> list[Fact]:
        if not await self.permitted(
            OperationContext(schema_version="1.0", as_of=utc_now())
        ) or not re.fullmatch("[0-9]{10}", issuer.cik):
            return []
        cik = issuer.cik

        def index_data(obj: dict[str, Any], at: datetime) -> dict[str, Any]:
            if str(obj["cik"]).zfill(10) != cik:
                raise ValueError("wrong CIK")
            recent = filings(obj)
            return {"recent": recent, "files": _history_files(obj, cik, recent, at)}

        base = "https://data.sec.gov/submissions/"
        manifest = await self._cached(
            "submissions", f"CIK{cik}.json", f"{base}CIK{cik}.json", index_data
        )
        index = dict(manifest["recent"])
        # The archive is optional. Bound its share of the acquisition deadline,
        # retaining recent and already completed pages on a slow or broken archive.
        try:
            async with asyncio.timeout(6):
                for name in manifest["files"]:
                    if _annual_coverage(index) >= 8:
                        break
                    archived = await self._cached(
                        "submissions", name, base + name, lambda obj, at: filings(obj)
                    )
                    index = archived | index
        except (TimeoutError, httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            pass
        if not index:
            return []
        resource = issuer.ref + ":" + cik + ":" + key(json.dumps(index, sort_keys=True))
        data = await self._cached(
            "facts",
            resource,
            f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json",
            lambda obj, at: FACTS.dump_python(
                parse_companyfacts(issuer, index, obj, at), mode="json"
            ),
        )
        return FACTS.validate_python(data)

    async def fetch(self, request: i.FetchRequest) -> i.FetchBatch:
        if (
            request.source_id != "sec-edgar"
            or request.rights_snapshot_hash != self.rights
            or request.capability != "official_filing"
            or not await self.permitted(request.context)
        ):
            raise PermissionError("SEC rights blocked")
        started = utc_now()
        records = []
        for ref in request.instrument_ids:
            issuer = resolve_issuer(
                ref, request.context.as_of, await self.directory(request.context.as_of)
            )
            if issuer and os.getenv("SEC_EDGAR_USER_AGENT"):
                for fact in await self.collect(issuer):
                    if (request.until and fact.known_at > request.until) or (
                        request.since and fact.known_at < request.since
                    ):
                        continue
                    records.append(
                        i.SourceRecord(
                            source_id="sec-edgar",
                            external_id=fact.evidence_id,
                            capability=request.capability,
                            record_type="official_filing",
                            source_tier=i.SourceTier.REGULATOR,
                            content_tier=i.ContentTier.REGULATOR,
                            fact_eligibility=i.FactEligibility.COMPANY_FACT,
                            authority=self.descriptor.authority,
                            title=fact.title,
                            canonical_url=fact.url,
                            published_at=fact.disclosed_at,
                            first_seen_at=fact.fetched_at or fact.known_at,
                            fetched_at=utc_now(),
                            payload={"locator": fact.locator, "value": str(fact.value)},
                            payload_owner="sec-edgar",
                            payload_namespace="sec.xbrl",
                            rights_snapshot_hash=self.rights,
                        )
                    )
        start = int(request.cursor or 0)
        end = start + request.limit
        return i.FetchBatch(
            schema_version="1.0",
            source_id="sec-edgar",
            records=records[start:end],
            exhausted=end >= len(records),
            next_cursor=str(end) if end < len(records) else None,
            started_at=started,
            completed_at=utc_now(),
            rights_snapshot_hash=self.rights,
        )
