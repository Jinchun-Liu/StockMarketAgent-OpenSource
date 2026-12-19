"""Per-revision US trading days shared by acquisition and immutable report playback."""

import base64
import json
import zlib
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncConnection

from stock_assistant.contracts import research_v3 as v
from stock_assistant.contracts.finance_v3 import AnalysisViewV3, PriceBarV3
from stock_assistant.modules.research.finance_math import SplitEvent, key
from stock_assistant.platform.db.v3_transactions import Lease, rows, write
from stock_assistant.platform.sources import us_eod_market as eod

_NEW_YORK = ZoneInfo("America/New_York")
_VALID_VIEWS = frozenset(item.value for item in AnalysisViewV3)
_META_KEYS = ("session_id", "version", "as_of", "data_authenticity")


@dataclass(frozen=True, slots=True)
class TraceCatalog:
    catalog_id: str
    sources: tuple[dict[str, Any], ...]
    index_by_eid: dict[str, int]
    meta: dict[str, Any]
    zdict: bytes
    raw_json: bytes


_TRACE_CATALOGS: OrderedDict[str, TraceCatalog] = OrderedDict()

_PT_KEY_SET = frozenset(
    (
        "schema_version",
        "label",
        "value",
        "unit",
        "period",
        "evidence_ids",
        "calculation_id",
        "chart_point_id",
        "is_missing",
        "is_corrected",
        "incomparable_reason",
        "series",
        "known_at",
    )
)
_SER_KEY_SET = frozenset(
    (
        "schema_version",
        "panel_id",
        "subject_ref",
        "metric_id",
        "label",
        "unit",
        "window",
        "plot",
        "role",
        "points",
    )
)
_DEFAULT_TRACE_SERIES = ("trace", "inputs", "计算输入", "source", "sample", "table", "value")
_PAGE_DEFAULTS: tuple[tuple[str, Any], ...] = (
    ("schema_version", "3.1"),
    ("view", "trace"),
    ("material_id", None),
    ("lab_binding_id", None),
    ("status", "ready"),
    ("market", None),
    ("stats", []),
    ("tables", []),
    ("columns", []),
    ("gaps", []),
)


def _remember_catalog(catalog: TraceCatalog) -> None:
    _TRACE_CATALOGS[catalog.catalog_id] = catalog
    _TRACE_CATALOGS.move_to_end(catalog.catalog_id)
    while len(_TRACE_CATALOGS) > 32:
        _TRACE_CATALOGS.popitem(last=False)


def has_catalog(catalog_id: str) -> bool:
    return catalog_id in _TRACE_CATALOGS


_ZDICT_PREAMBLE = (
    '{"view":"trace","calculation_id":"calc:'
    '{"view":"trace","calculation_id":"identity.v1:'
    '{"view":"trace","calculation_id":"projection.v1:'
    '","formula":"'
    " | HALF_EVEN(34) → "
    ' USD","_src_i":'
    ' %","_src_i":'
    ' 倍","_src_i":'
    ' 个","_src_i":'
    ' shares","_src_i":'
    '","_src_i":{"r":['
    ',"_ser_c":[["'
    '",0,[["c",'
    '",0,[['
    ',"close","USD","=",'
    ',"open","USD","=",'
    ',"high","USD","=",'
    ',"low","USD","=",'
    ',"volume","shares","=",'
    ',"diluted_shares","shares",'
    ',"revenue","USD","20'
    ',"net_income","USD","20'
    ',"gross_profit","USD","20'
    ',"operating_income","USD","20'
    ',"cfo","USD","20'
    ',"capex","USD","20'
    "ma20@1 mean(close[20]) | "
    "ma50@1 mean(close[50]) | "
    "ma60@1 mean(close[60]) | "
    "ma200@1 mean(close[200]) | "
    "volatility@1 stdev_s(ln(close_t/close_{t-1})[20])*sqrt(252) | "
    "drawdown@1 close/running_peak-1 | "
    "max_drawdown@1 min_t(close_t/max_{u<=t}(close_u)-1) | "
    "return_1d@1 close/prev_close-1 | "
    "close/prev_close-1 | "
    "market_cap@1 close*shares | "
    "pe_ttm@1 market_cap/ttm_net_income | "
    "ps_ttm@1 market_cap/ttm_revenue | "
    "projection.v1 valid positive daily multiples bar:"
    " day 2019-"
    " day 2020-"
    " day 2021-"
    " day 2022-"
    " day 2023-"
    " day 2024-"
    " day 2025-"
    " week 202"
).encode()


def _make_catalog_zdict(sources: Sequence[dict[str, Any]]) -> bytes:
    tail = bytearray()
    seen_titles: set[str] = set()
    for s in sources:
        title = str(s.get("title", ""))
        if title and title not in seen_titles:
            seen_titles.add(title)
            subj = title.split()[0]
            token = f' | {subj} day 2024-","_ser_c":[["{subj}",0,[['.encode()
            if len(tail) + len(token) <= 4_096:
                tail.extend(token)
    tail.extend(_ZDICT_PREAMBLE)
    tail_bytes = bytes(tail[-8_192:])
    head_budget = 32_768 - len(tail_bytes)
    head = bytearray()
    for s in sources:
        eid = str(s.get("evidence_id", ""))
        if eid:
            token = (eid + ",").encode()
            if len(head) + len(token) > head_budget:
                break
            head.extend(token)
    head.extend(tail_bytes)
    return bytes(head)


def build_trace_catalog(
    sources: Sequence[dict[str, Any]],
    meta: dict[str, Any] | None = None,
) -> TraceCatalog | None:
    """Build a per-version source catalog ordered for contiguous series ranges."""
    if not sources:
        return None
    ordered = tuple(
        sorted(
            sources,
            key=lambda s: (
                str(s.get("kind", "")),
                str(s.get("known_at", "")),
                str(s.get("locator", "")),
                str(s.get("evidence_id", "")),
            ),
        )
    )
    clean_meta = {k: meta[k] for k in _META_KEYS if meta and k in meta}
    raw_json = json.dumps(
        {"sources": ordered, "meta": clean_meta}, ensure_ascii=False, separators=(",", ":")
    ).encode()
    catalog_id = key("eod-catalog.v1", sha256(raw_json).hexdigest())[:16]
    index_by_eid = {str(s["evidence_id"]): idx for idx, s in enumerate(ordered)}
    catalog = TraceCatalog(
        catalog_id=catalog_id,
        sources=ordered,
        index_by_eid=index_by_eid,
        meta=clean_meta,
        zdict=_make_catalog_zdict(ordered),
        raw_json=raw_json,
    )
    _remember_catalog(catalog)
    return catalog


def pack_catalog(catalog: TraceCatalog) -> str:
    compressed = zlib.compress(catalog.raw_json, level=6)
    return json.dumps({"eod_trace_catalog_v1": base64.b64encode(compressed).decode("ascii")})


def register_catalog(catalog_id: str, payload: dict[str, object]) -> None:
    encoded = payload.get("eod_trace_catalog_v1")
    if not isinstance(encoded, str):
        raise ValueError("invalid EOD trace catalog")
    stream = zlib.decompressobj()
    raw = stream.decompress(base64.b64decode(encoded, validate=True), 4_000_000)
    if not stream.eof or stream.unused_data or len(raw) >= 4_000_000:
        raise ValueError("invalid EOD trace catalog size")
    parsed = json.loads(raw)
    if isinstance(parsed, dict):
        sources_raw = parsed.get("sources")
        meta_raw = parsed.get("meta", {})
    else:
        sources_raw = parsed
        meta_raw = {}
    if (
        not isinstance(sources_raw, list)
        or not isinstance(meta_raw, dict)
        or any(
            not isinstance(item, dict) or not isinstance(item.get("evidence_id"), str)
            for item in sources_raw
        )
    ):
        raise ValueError("invalid EOD trace catalog payload")
    sources = tuple(sources_raw)
    index_by_eid = {str(s["evidence_id"]): idx for idx, s in enumerate(sources)}
    _remember_catalog(
        TraceCatalog(
            catalog_id=catalog_id,
            sources=sources,
            index_by_eid=index_by_eid,
            meta=dict(meta_raw),
            zdict=_make_catalog_zdict(sources),
            raw_json=raw,
        )
    )


def _compact_indices(indices: list[int]) -> dict[str, list[int]] | list[int]:
    if len(indices) >= 3 and all(indices[i] == indices[0] + i for i in range(1, len(indices))):
        return {"r": [indices[0], len(indices)]}
    return indices


def _expand_indices(raw: object, limit: int) -> list[int]:
    if isinstance(raw, dict) and isinstance(raw.get("r"), list) and len(raw["r"]) == 2:
        start, count = raw["r"]
        if (
            isinstance(start, int)
            and isinstance(count, int)
            and 0 <= start
            and 0 <= count <= 512
            and start + count <= limit
        ):
            return list(range(start, start + count))
        raise ValueError("invalid EOD trace source range")
    if (
        isinstance(raw, list)
        and len(raw) <= 512
        and all(isinstance(i, int) and 0 <= i < limit for i in raw)
    ):
        return list(raw)
    raise ValueError("invalid EOD trace source indices")


def _compact_with_catalog(data: dict[str, Any], catalog: TraceCatalog) -> dict[str, Any] | None:
    if "_src_i" in data or "_ser_c" in data or "_f0" in data or data.get("view") != "trace":
        return None
    sources = data.get("sources")
    series = data.get("series")
    if not isinstance(sources, list) or not isinstance(series, list):
        return None
    src_indices: list[int] = []
    for s in sources:
        if not isinstance(s, dict):
            return None
        eid = s.get("evidence_id")
        if not isinstance(eid, str) or eid not in catalog.index_by_eid:
            return None
        gidx = catalog.index_by_eid[eid]
        if catalog.sources[gidx] != s:
            return None
        src_indices.append(gidx)

    page_cid = data.get("calculation_id")
    ser_compact: list[list[Any]] = []
    for sr in series:
        if (
            not isinstance(sr, dict)
            or frozenset(sr) != _SER_KEY_SET
            or sr.get("schema_version") != "3.1"
            or not isinstance(sr.get("points"), list)
        ):
            return None
        pts = sr["points"]
        base_idx = 0
        if pts and isinstance(pts[0], dict):
            first_cpid = pts[0].get("chart_point_id")
            if isinstance(first_cpid, str) and first_cpid.startswith("input:"):
                parts = first_cpid.split(":", 2)
                if len(parts) == 3 and parts[1].isdigit():
                    base_idx = int(parts[1])
        subject_ref = sr["subject_ref"]
        compact_pts: list[Any] = []
        prev_lu: tuple[str | None, str | None] = (None, None)
        for i, pt in enumerate(pts):
            if not isinstance(pt, dict) or frozenset(pt) != _PT_KEY_SET:
                return None
            eids = pt.get("evidence_ids")
            cpid = pt.get("chart_point_id")
            cid = pt.get("calculation_id")
            period = pt.get("period")
            label = pt.get("label")
            unit = pt.get("unit")
            val = pt.get("value")
            if (
                pt.get("schema_version") == "3.0"
                and pt.get("is_missing") is False
                and pt.get("incomparable_reason") is None
                and pt.get("series") == subject_ref
                and isinstance(pt.get("is_corrected"), bool)
                and isinstance(eids, list)
                and len(eids) == 1
                and isinstance(eids[0], str)
                and eids[0] in catalog.index_by_eid
                and isinstance(cpid, str)
                and isinstance(cid, str)
                and isinstance(period, str)
                and isinstance(label, str)
                and isinstance(unit, str)
                and isinstance(val, str)
            ):
                eid0 = eids[0]
                gidx = catalog.index_by_eid[eid0]
                csrc = catalog.sources[gidx]
                if pt.get("known_at") == csrc.get("known_at"):
                    same_loc = period == csrc.get("locator")
                    corr = bool(pt["is_corrected"])
                    aligned_src = i < len(src_indices) and gidx == src_indices[i]
                    start_obj: str | None
                    if "/" in period:
                        start_obj, end_str = period.split("/", 1)
                    else:
                        start_obj, end_str = None, period
                    ident = key(eid0, label, start_obj, end_str, val, unit)
                    if cpid == f"input:{base_idx + i}:{ident}" and cid == f"identity.v1:{ident}":
                        if (label, unit) == prev_lu and same_loc and not corr:
                            if aligned_src:
                                compact_pts.append(val)
                            else:
                                compact_pts.append([gidx, val])
                        elif same_loc and not corr and aligned_src:
                            prev_lu = (label, unit)
                            compact_pts.append([label, unit, val])
                        else:
                            prev_lu = (label, unit)
                            compact_pts.append(
                                [
                                    gidx,
                                    label,
                                    unit,
                                    "=" if same_loc else period,
                                    val,
                                    1 if corr else 0,
                                ]
                            )
                        continue
                    if (
                        not corr
                        and cpid == f"input:{base_idx + i}:{key(eid0)}"
                        and label not in ("=", "+=")
                        and cid != "="
                    ):
                        l_enc = (
                            "="
                            if label == eid0
                            else ("+=" if label == "统计贡献值 " + eid0 else label)
                        )
                        cid_enc = "=" if isinstance(page_cid, str) and cid == page_cid else cid
                        compact_pts.append(
                            [
                                "c",
                                gidx,
                                l_enc,
                                unit,
                                "=" if same_loc else period,
                                val,
                                cid_enc,
                            ]
                        )
                        continue
            compact_pts.append(pt)

        header = (
            sr["panel_id"],
            sr["metric_id"],
            sr["label"],
            sr["unit"],
            sr["window"],
            sr["plot"],
            sr["role"],
        )
        if header == _DEFAULT_TRACE_SERIES:
            ser_compact.append([subject_ref, base_idx, compact_pts])
        else:
            ser_compact.append(
                [
                    sr["panel_id"],
                    subject_ref,
                    sr["metric_id"],
                    sr["label"],
                    sr["unit"],
                    sr["window"],
                    sr["plot"],
                    sr["role"],
                    base_idx,
                    compact_pts,
                ]
            )

    defaults = dict(_PAGE_DEFAULTS)
    out: dict[str, Any] = {}
    for k, val in data.items():
        if k in ("sources", "series"):
            continue
        if k in defaults and val == defaults[k]:
            continue
        if k in catalog.meta and val == catalog.meta[k]:
            continue
        out[k] = val
    if src_indices and isinstance(out.get("formula"), str):
        eid_first = str(catalog.sources[src_indices[0]]["evidence_id"])
        f_str = out["formula"]
        if eid_first and "$0" not in f_str and eid_first in f_str:
            out["formula"] = f_str.replace(eid_first, "$0")
            out["_f0"] = 1
    out["_src_i"] = _compact_indices(src_indices)
    out["_ser_c"] = ser_compact
    return out


def _expand_with_catalog(data: dict[str, Any], catalog: TraceCatalog) -> dict[str, Any]:
    if "_src_i" not in data or "_ser_c" not in data:
        return data
    n_cat = len(catalog.sources)
    src_indices = _expand_indices(data.pop("_src_i"), n_cat)
    ser_compact = data.pop("_ser_c")
    if not isinstance(ser_compact, list) or len(ser_compact) > 48:
        raise ValueError("invalid EOD trace series")

    sources = [dict(catalog.sources[idx]) for idx in src_indices]
    if data.pop("_f0", None) == 1:
        if not sources or not isinstance(data.get("formula"), str):
            raise ValueError("invalid EOD trace formula reference")
        data["formula"] = data["formula"].replace("$0", str(sources[0]["evidence_id"]))
    page_cid = data.get("calculation_id")
    series: list[dict[str, Any]] = []
    for sr in ser_compact:
        if not isinstance(sr, list) or len(sr) not in (3, 10):
            raise ValueError("invalid EOD trace series entry")
        if len(sr) == 3:
            subject_ref, base_idx, pts_raw = sr
            panel_id, metric_id, label, unit, window, plot, role = _DEFAULT_TRACE_SERIES
        else:
            (
                panel_id,
                subject_ref,
                metric_id,
                label,
                unit,
                window,
                plot,
                role,
                base_idx,
                pts_raw,
            ) = sr
        if (
            not isinstance(subject_ref, str)
            or not isinstance(base_idx, int)
            or not isinstance(pts_raw, list)
            or len(pts_raw) > 1024
        ):
            raise ValueError("invalid EOD trace points")
        points: list[dict[str, Any]] = []
        prev_label: str | None = None
        prev_unit: str | None = None
        for i, raw_pt in enumerate(pts_raw):
            if isinstance(raw_pt, dict):
                points.append(raw_pt)
                continue
            if isinstance(raw_pt, str):
                if prev_label is None or prev_unit is None or i >= len(src_indices):
                    raise ValueError("invalid EOD trace point shorthand")
                gidx = src_indices[i]
                val = raw_pt
                plabel, punit = prev_label, prev_unit
                p_enc = "="
                corr = False
            elif isinstance(raw_pt, list) and len(raw_pt) == 3:
                if i >= len(src_indices):
                    raise ValueError("invalid EOD trace point shorthand")
                plabel, punit, val = raw_pt
                if not isinstance(plabel, str) or not isinstance(punit, str):
                    raise ValueError("invalid EOD trace point metadata")
                gidx = src_indices[i]
                prev_label, prev_unit = plabel, punit
                p_enc = "="
                corr = False
            elif isinstance(raw_pt, list) and len(raw_pt) == 7 and raw_pt[0] == "c":
                _, gidx, l_enc, punit, p_enc, val, cid_enc = raw_pt
                if (
                    not isinstance(gidx, int)
                    or not (0 <= gidx < n_cat)
                    or not isinstance(l_enc, str)
                    or not isinstance(punit, str)
                    or not isinstance(p_enc, str)
                    or not isinstance(val, str)
                    or not isinstance(cid_enc, str)
                ):
                    raise ValueError("invalid EOD trace calc point")
                csrc = catalog.sources[gidx]
                eid = str(csrc["evidence_id"])
                plabel = eid if l_enc == "=" else ("统计贡献值 " + eid if l_enc == "+=" else l_enc)
                rcid = str(page_cid) if cid_enc == "=" and isinstance(page_cid, str) else cid_enc
                period = str(csrc["locator"]) if p_enc == "=" else p_enc
                points.append(
                    {
                        "schema_version": "3.0",
                        "label": plabel,
                        "value": val,
                        "unit": punit,
                        "period": period,
                        "evidence_ids": [eid],
                        "calculation_id": rcid,
                        "chart_point_id": f"input:{base_idx + i}:{key(eid)}",
                        "is_missing": False,
                        "is_corrected": False,
                        "incomparable_reason": None,
                        "series": subject_ref,
                        "known_at": csrc["known_at"],
                    }
                )
                continue
            elif isinstance(raw_pt, list) and len(raw_pt) == 2:
                gidx, val = raw_pt
                if prev_label is None or prev_unit is None:
                    raise ValueError("invalid EOD trace point delta")
                plabel, punit = prev_label, prev_unit
                p_enc = "="
                corr = False
            elif isinstance(raw_pt, list) and len(raw_pt) == 6:
                gidx, plabel, punit, p_enc, val, corr_raw = raw_pt
                if (
                    not isinstance(plabel, str)
                    or not isinstance(punit, str)
                    or not isinstance(p_enc, str)
                ):
                    raise ValueError("invalid EOD trace point metadata")
                prev_label, prev_unit = plabel, punit
                corr = bool(corr_raw)
            else:
                raise ValueError("invalid EOD trace point")
            if not isinstance(gidx, int) or not (0 <= gidx < n_cat) or not isinstance(val, str):
                raise ValueError("invalid EOD trace point reference")
            csrc = catalog.sources[gidx]
            eid = str(csrc["evidence_id"])
            period = str(csrc["locator"]) if p_enc == "=" else p_enc
            start_obj: str | None
            if "/" in period:
                start_obj, end_str = period.split("/", 1)
            else:
                start_obj, end_str = None, period
            ident = key(eid, plabel, start_obj, end_str, val, punit)
            points.append(
                {
                    "schema_version": "3.0",
                    "label": plabel,
                    "value": val,
                    "unit": punit,
                    "period": period,
                    "evidence_ids": [eid],
                    "calculation_id": f"identity.v1:{ident}",
                    "chart_point_id": f"input:{base_idx + i}:{ident}",
                    "is_missing": False,
                    "is_corrected": corr,
                    "incomparable_reason": None,
                    "series": subject_ref,
                    "known_at": csrc["known_at"],
                }
            )
        series.append(
            {
                "schema_version": "3.1",
                "panel_id": panel_id,
                "subject_ref": subject_ref,
                "metric_id": metric_id,
                "label": label,
                "unit": unit,
                "window": window,
                "plot": plot,
                "role": role,
                "points": points,
            }
        )

    for k in _META_KEYS:
        if k not in data and k in catalog.meta:
            data[k] = catalog.meta[k]
    for k, default_val in _PAGE_DEFAULTS:
        if k not in data:
            data[k] = [] if isinstance(default_val, list) else default_val
    data["series"] = series
    data["sources"] = sources
    return data


def pack_trace(payload: str, *, catalog: TraceCatalog | None = None) -> str:
    """Compress repeated full leaf metadata only at the database boundary."""
    if catalog is not None:
        parsed = json.loads(payload)
        compact = _compact_with_catalog(parsed, catalog) if isinstance(parsed, dict) else None
        if compact is not None:
            raw_bytes = json.dumps(compact, ensure_ascii=False, separators=(",", ":")).encode()
            comp = zlib.compressobj(level=9, zdict=catalog.zdict)
            compressed = comp.compress(raw_bytes) + comp.flush()
            return json.dumps(
                {
                    "eod_trace_zlib_v1": base64.b64encode(compressed).decode("ascii"),
                    "catalog_id": catalog.catalog_id,
                },
                separators=(",", ":"),
            )
    compressed = zlib.compress(payload.encode(), level=6)
    return json.dumps(
        {"eod_trace_zlib_v1": base64.b64encode(compressed).decode("ascii")},
        separators=(",", ":"),
    )


def dump_splits(splits: Sequence[SplitEvent]) -> list[dict[str, str]]:
    return [
        {
            "day": item.day.isoformat(),
            "numerator": str(item.numerator),
            "denominator": str(item.denominator),
        }
        for item in splits
    ]


def parse_splits(raw: object, cutoff_day: date | None = None) -> tuple[SplitEvent, ...]:
    if not isinstance(raw, list):
        return ()
    by_day: dict[date, SplitEvent] = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            day = date.fromisoformat(str(item["day"]))
            num = Decimal(str(item["numerator"]))
            den = Decimal(str(item["denominator"]))
        except (KeyError, ValueError, TypeError, InvalidOperation):
            continue
        if num <= 0 or den <= 0 or num == den:
            continue
        if cutoff_day is not None and day > cutoff_day:
            continue
        by_day[day] = SplitEvent(day, num, den)
    return tuple(by_day[d] for d in sorted(by_day))


def unpack_page(payload: dict[str, object]) -> dict[str, object]:
    if "eod_trace_zlib_v1" not in payload:
        return payload
    encoded = payload["eod_trace_zlib_v1"]
    if not isinstance(encoded, str):
        raise ValueError("invalid EOD trace")
    catalog_id = payload.get("catalog_id")
    cat: TraceCatalog | None = None
    if catalog_id is not None:
        if not isinstance(catalog_id, str) or catalog_id not in _TRACE_CATALOGS:
            raise ValueError("missing EOD trace catalog")
        cat = _TRACE_CATALOGS[catalog_id]
        stream = zlib.decompressobj(zdict=cat.zdict)
    else:
        stream = zlib.decompressobj()
    raw = stream.decompress(base64.b64decode(encoded, validate=True), 1_000_000)
    if not stream.eof or stream.unused_data or len(raw) >= 1_000_000:
        raise ValueError("invalid EOD trace size")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("invalid EOD trace payload")
    if cat is not None:
        data = _expand_with_catalog(data, cat)
    if data.get("view") not in _VALID_VIEWS:
        raise ValueError("invalid EOD trace payload")
    return dict(data)


def subject_for(request: v.ResearchRequestCreateV3, grants: v.V3PermissionSet) -> str:
    if (
        not request.subjects
        or not request.subjects[0].ref.startswith(("XNAS:", "XNYS:"))
        or "financials-market" not in grants.enabled_plugin_ids
        or request.source_policy in {"official_disclosures_only", "attachments_only"}
        or (
            request.source_policy == "custom"
            and not {eod.SOURCE_ID, "financials-market", "sec-edgar"}.intersection(
                request.allowed_sources
            )
        )
        or not eod.us_eod_enabled()
    ):
        return ""
    return request.subjects[0].ref


def chunk_id(ref: str, rights: str) -> UUID:
    return UUID(key(eod.PARSER, rights, ref))


async def store(
    db: AsyncConnection, subject: str, bars: list[PriceBarV3], rights: str
) -> list[str]:
    """A correction gets a new coordinate. Unchanged days cost no new chunks."""
    splits_raw = dump_splits(getattr(bars, "splits", ()))
    captured = getattr(bars, "captured_day", None) or (bars[-1].day if bars else None)
    items = [
        dict(
            cid=str(chunk_id(bar.evidence_ids[0], rights)),
            day=bar.day.isoformat(),
            stamp=bar.known_at.isoformat(),
            bar=bar.model_dump(mode="json"),
        )
        for bar in bars
    ]
    # Serialize reuse against expiry until the same transaction seals the run.
    await write(db, "SELECT pg_advisory_xact_lock(hashtextextended('us-eod-market',0))")
    await write(
        db,
        """WITH days AS (
            SELECT * FROM jsonb_to_recordset(CAST(:items AS jsonb))
            x(cid uuid, day date, stamp timestamptz, bar jsonb)
        ), inserted AS (
            INSERT INTO v3_canonical_disclosures
            (disclosure_id,source_id,document_key,revision_no,parser_version,disclosed_at,known_at,
             period_start,period_end,object_ref,rights_ref,logical_bytes)
            SELECT cid,:src,cid::text,1,:parser,stamp,stamp,day,day,:subject,:rights,
                   octet_length(bar::text)
            FROM days ORDER BY day ON CONFLICT DO NOTHING RETURNING disclosure_id
        )
        INSERT INTO v3_canonical_disclosure_chunks
        (chunk_id,disclosure_id,chunk_no,location_json,text_content)
        SELECT cid,cid,0,
               jsonb_build_object(
                   'bar',bar,'retained_at',now(),
                   'splits',CAST(:splits AS jsonb),
                   'captured_day',CAST(:captured AS text)
               ),''
        FROM days JOIN inserted ON disclosure_id=cid""",
        items=json.dumps(items),
        splits=json.dumps(splits_raw),
        captured=captured.isoformat() if captured else None,
        src=eod.SOURCE_ID,
        parser=eod.PARSER,
        subject=subject,
        rights=rights,
    )
    return [str(item["cid"]) for item in items]


async def purge_orphans(db: AsyncConnection) -> None:
    """Expire only unreferenced public cache entries, measured from capture, not trade date."""
    await write(db, "SELECT pg_advisory_xact_lock(hashtextextended('us-eod-market',0))")
    await write(
        db,
        """DELETE FROM v3_canonical_disclosures d USING v3_canonical_disclosure_chunks c
        WHERE d.disclosure_id=c.disclosure_id AND d.source_id=:src
        AND CAST(c.location_json->>'retained_at' AS timestamptz)<=now()-interval '30 days'
        AND NOT EXISTS (SELECT FROM v3_session_evidence_bindings b WHERE b.chunk_id=c.chunk_id)
        AND NOT EXISTS (SELECT FROM v3_finance_runs r WHERE
            r.acquired_refs_json ? CAST(c.chunk_id AS text))""",
        src=eod.SOURCE_ID,
    )


def _opt_date(raw: object) -> date | None:
    if isinstance(raw, date):
        return raw
    if isinstance(raw, str) and raw:
        try:
            return date.fromisoformat(raw)
        except ValueError:
            return None
    return None


async def sealed(db: AsyncConnection, lease: Lease, at: datetime) -> list[PriceBarV3]:
    subject = subject_for(lease.session.request, lease.principal.permissions)
    if not subject:
        return eod.EodSeries(gap_reason="market_display_not_granted")
    records = await rows(
        db,
        """SELECT matched.location_json->'bar' AS location_json,
                  matched.location_json->'splits' AS splits_json,
                  matched.location_json->>'captured_day' AS captured_day,
                  r.source_plan_json AS plan_json
        FROM v3_finance_runs r
        LEFT JOIN LATERAL (
            SELECT c.location_json, d.period_end
            FROM jsonb_array_elements_text(r.acquired_refs_json) a(id)
            JOIN v3_canonical_disclosure_chunks c ON c.chunk_id=CAST(a.id AS uuid)
            JOIN v3_canonical_disclosures d USING(disclosure_id)
            WHERE d.source_id=:src AND d.object_ref=:subject AND d.rights_ref=:rights
        ) matched ON true
        WHERE r.owner_actor_id=:o AND r.session_id=:s AND r.phase='frozen'
        ORDER BY matched.period_end""",
        o=lease.principal.actor_id,
        s=lease.session.session_id,
        src=eod.SOURCE_ID,
        subject=subject,
        at=at,
        rights=eod.rights_ref(),
    )
    if not records:
        return eod.EodSeries()
    plan_raw = records[0].get("plan_json")
    plan = plan_raw if isinstance(plan_raw, dict) else {}
    if plan.get("market_gap") == "historical_split_series_unavailable":
        return eod.EodSeries(gap_reason="historical_split_series_unavailable")
    all_bars = [
        PriceBarV3.model_validate(row["location_json"])
        for row in records
        if row.get("location_json") is not None
    ]
    max_captured = max((b.day for b in all_bars), default=None)
    for candidate in (
        _opt_date(plan.get("market_captured_day")),
        *(_opt_date(row.get("captured_day")) for row in records),
    ):
        if candidate is not None and (max_captured is None or candidate > max_captured):
            max_captured = candidate
    cutoff_ny_day = at.astimezone(_NEW_YORK).date()
    unadjusted = bool(plan.get("market_post_cutoff_unadjusted"))
    if (
        max_captured is not None
        and (cutoff_ny_day < max_captured or at.date() < max_captured)
        and not unadjusted
    ):
        return eod.EodSeries(gap_reason="historical_split_series_unavailable")
    visible = [bar for bar in all_bars if bar.known_at <= at]
    raw_splits = plan.get("market_splits") or next(
        (row.get("splits_json") for row in records if row.get("splits_json") is not None),
        None,
    )
    splits = parse_splits(raw_splits, cutoff_ny_day)
    return eod.EodSeries(
        visible,
        splits=splits,
        captured_day=max_captured,
        post_cutoff_unadjusted=unadjusted,
    )
