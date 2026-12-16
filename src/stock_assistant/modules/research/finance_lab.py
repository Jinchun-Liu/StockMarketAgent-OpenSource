"""Coordinate-preserving analysis of the existing bounded material extraction."""

import re
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal, localcontext
from statistics import median, stdev
from typing import Any
from uuid import UUID

from stock_assistant.common.errors import ApplicationError, ErrorCode
from stock_assistant.contracts import finance_v3 as f
from stock_assistant.contracts import research_v3 as v
from stock_assistant.modules.research.finance_math import FINANCE_CONTEXT, Fact, Traces, key, point
from stock_assistant.modules.research.finance_pages import page


def get_column_letter(index: int) -> str:
    prefix, letter = divmod(index - 1, 26)
    return (chr(64 + prefix) if prefix else "") + chr(65 + letter)


def invalid(location: str) -> ApplicationError:
    return ApplicationError(ErrorCode.UNPROCESSABLE, "LAB_INVALID " + location)


def _date(raw: str, fmt: str | None) -> date:
    if fmt == "excel" and raw.isdigit() and int(raw) > 60:
        return date(1899, 12, 30) + timedelta(days=int(raw))
    if fmt in ("iso", "excel"):
        return date.fromisoformat(raw.removesuffix(" 00:00:00"))
    pattern = {"ymd": "%Y-%m-%d", "dmy": "%d-%m-%Y", "mdy": "%m-%d-%Y"}[fmt or ""]
    return datetime.strptime(raw.replace("/", "-"), pattern).date()


def _number(raw: str, col: f.LabColumnV3) -> Decimal:
    if raw.endswith("%") and col.unit != "%":
        raise ValueError
    raw = raw.removesuffix("%").replace("\u2212", "-")
    if not re.fullmatch(r"[+-]?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?", raw):
        raise ValueError
    value = Decimal(raw.replace(",", ""))
    if len(value.as_tuple().digits) > 34 or abs(value.adjusted()) > 34:
        raise ValueError
    return value * col.multiplier


def analyze(
    material: v.UserMaterialV3,
    text: str,
    body: f.LabPreviewV3,
    at: datetime,
    binding: UUID | None,
    traces: Traces,
    *,
    preview: bool = True,
) -> list[f.AnalysisPageV3]:
    if (
        material.status == "failed"
        or material.kind not in {"csv", "xlsx", "pdf"}
        or any("含不可信指令" in x for x in material.skipped_ranges)
    ):
        raise invalid("table_unavailable")
    sheets: dict[str, list[tuple[str, list[str]]]] = defaultdict(list)
    for line in text.splitlines():
        loc, *cells = line.split("\t")
        sheet, _, row = loc.rpartition("!A")
        if material.kind == "pdf":
            sheet, _, row = loc.partition(":")
            cells = cells[0].split()
            if not sheets.get(sheet) and (not cells or cells[0] not in ("项目", "科目", "Item")):
                continue
        if sheet and row.isdigit():
            sheets[sheet].append((row, cells))
    if not sheets or len(sheets) > 64:
        raise invalid("table_coordinates")
    table = body.table_id or next(iter(sheets))
    if table not in sheets:
        raise invalid("table_id")
    (_, labels), *rows = sheets[table]
    if not 1 <= len(labels) <= 64 or any(len(r) > len(labels) for _, r in rows):
        raise invalid("table_width")
    mid = material.material_id
    columns = [
        f.LabColumnV3(
            schema_version="3.1",
            column_id=get_column_letter(i),
            label=(name or get_column_letter(i))[:256],
            role="ignore",
            unit=None,
            multiplier=Decimal(1),
        )
        for i, name in enumerate(labels, 1)
    ]
    common: dict[str, Any] = dict(material_id=mid, lab_binding_id=binding, tables=list(sheets))
    if body.mode == "inspect":
        warnings = []
        for i, col in enumerate(columns):
            samples = [r[i] if i < len(r) else "" for _, r in rows]
            for tag, pattern in (
                ("missing", r"^$"),
                ("percent", "%"),
                ("thousands", ","),
                ("negative", r"^[-\u2212]"),
                ("date_format", r"\d[/-]\d"),
            ):
                if any(re.search(pattern, x) for x in samples):
                    warnings.append(f"{tag} {col.column_id}")
        return [
            page("lab", at, "dev_only_unverified", **common, columns=columns, gaps=warnings[:32])
        ]
    mapping = {col.column_id: col for col in body.columns}
    if mapping.keys() != {c.column_id for c in columns} or any(
        mapping[c.column_id].label != c.label for c in columns
    ):
        raise invalid("column_id")
    columns = [mapping[c.column_id] for c in columns]
    numeric = [c for c in columns if c.role not in ("ignore", "category", "date")]
    if len(numeric) > 16:
        raise invalid("numeric_columns")
    prices = any(c.role == "open" for c in columns)
    dated = any(c.role == "date" for c in columns)
    subject = body.subject_ref or str(mid)
    values: dict[str, dict[str, Decimal]] = defaultdict(dict)
    dates: dict[str, date] = {}
    categories: dict[str, str] = {}
    bars: dict[str, f.PriceBarV3] = {}
    refs: dict[str, f.AnalysisSourceV3] = {}

    def source(location: str) -> str:
        ref = "mat:" + key(mid, binding, table, location)
        refs[ref] = f.AnalysisSourceV3(
            schema_version="3.1",
            evidence_id=ref,
            source_id="user-material",
            kind="user_material",
            title=material.display_name[:512],
            url=None,
            locator=f"{table}!{location}",
            disclosed_at=None,
            retrieved_at=at,
            known_at=at,
        )
        return ref

    seen: set[date] = set()
    with localcontext(FINANCE_CONTEXT):
        for number, cells in rows:
            candle: dict[str, Decimal] = {}
            for i, col in enumerate(columns):
                raw = cells[i] if i < len(cells) else ""
                try:
                    if col.role == "date":
                        dates[number] = _date(raw, body.date_format)
                        if prices and (dates[number] in seen or dates[number] > at.date()):
                            raise ValueError
                        seen.add(dates[number])
                    elif col.role == "category":
                        categories[number] = raw
                    elif col.role != "ignore" and (raw or prices):
                        amount = _number(raw, col)
                        values[col.column_id][number] = amount
                        candle[col.role] = amount
                except (ValueError, OverflowError, ArithmeticError) as exc:
                    raise invalid(f"{table}!{col.column_id}{number}") from exc
            if prices:
                try:
                    bars[number] = f.PriceBarV3.model_validate(
                        dict(
                            schema_version="3.1",
                            day=dates[number],
                            known_at=at,
                            calculation_id="bar:" + key(binding, number),
                            evidence_ids=[source(number)],
                            event_ids=[],
                            incomplete=False,
                            **{k: v for k, v in candle.items() if k != "value"},
                        )
                    )
                except ValueError as exc:
                    raise invalid(f"{table}!{number} OHLCV") from exc
        order = sorted((n for n, _ in rows), key=lambda n: (dates.get(n, date.min), int(n)))
        stats = []
        for col in numeric:
            cid = col.column_id
            data = values[cid]
            nums = list(data.values())
            n = len(nums)
            change = None
            if dated and n and len(seen) == len(rows):
                by_day = {dates[k]: val for k, val in data.items()}
                last = max(by_day)
                prior = next(
                    (
                        x
                        for x in by_day
                        if (x.year + 1, x.month, x.day) == (last.year, last.month, last.day)
                    ),
                    None,
                )
                if prior and by_day[prior] > 0:
                    change = (by_day[last] / by_day[prior] - 1) * 100
            measures = [
                Decimal(n),
                Decimal(len(rows) - n),
                sum(nums, Decimal(0)) / n if n else None,
                Decimal(median(nums)) if n else None,
                Decimal(stdev(nums)) if n > 1 else None,
                min(nums, default=None),
                max(nums, default=None),
                change,
            ]
            items = []
            for name, val in zip(f.STAT_KEYS, measures, strict=True):
                pos = (
                    ",".join(cid + k for k, x in data.items() if x == val)
                    if name in ("minimum", "maximum")
                    else ""
                )
                location = pos if pos and len(pos) < 400 else f"{cid} {name} n={n}"
                ref = source(location)
                unit = (
                    "count"
                    if name in ("n", "missing")
                    else "%"
                    if name == "yoy"
                    else col.unit or "value"
                )
                items.append(
                    point(
                        traces,
                        subject=subject,
                        window="sample",
                        panel="lab_stats",
                        metric=cid,
                        label=name,
                        unit=unit,
                        period=table,
                        value=val,
                        facts=[
                            Fact(subject, cid, val or Decimal(0), unit, None, at.date(), at, ref)
                        ],
                        formula=f"{name}@1 {table}!{cid} multiplier={col.multiplier}",
                        group=name,
                        reason="insufficient_samples",
                    )
                )
            stats.append(f.StatSummaryV3(schema_version="3.1", column_id=cid, items=items))
        pages = []
        limit = 20 if preview else min(128, 360 // (len(numeric) + int(prices)))
        for start in range(0, 1 if preview else max(1, len(order)), limit):
            keys = order[start : start + limit]
            series = []
            for col in numeric:
                points = []
                for row in keys:
                    cid = col.column_id
                    value = values[cid].get(row)
                    period = str(dates[row]) if dated else (categories.get(row) or row)[:256]
                    unit = col.unit or "value"
                    points.append(
                        point(
                            traces,
                            subject=subject,
                            window="sample",
                            panel="lab",
                            metric=cid,
                            label=col.label,
                            unit=unit,
                            period=period,
                            value=value,
                            group=row,
                            facts=[
                                Fact(
                                    subject,
                                    cid,
                                    value or Decimal(0),
                                    unit,
                                    None,
                                    dates.get(row, at.date()),
                                    at,
                                    source(cid + row),
                                )
                            ],
                            formula=f"scale@1 {table}!{cid}{row} \u00d7 {col.multiplier}",
                            reason="missing",
                        )
                    )
                if points:
                    series.append(
                        f.MetricSeriesV3(
                            schema_version="3.1",
                            panel_id="lab_trend" if dated else "lab_category",
                            subject_ref=subject,
                            metric_id=cid,
                            label=col.label,
                            unit=col.unit or "value",
                            window=f.WindowV3.SAMPLE,
                            plot="line" if dated else "bar",
                            role="value",
                            points=points,
                        )
                    )
            market = None
            if prices and keys:
                market = f.MarketSeriesV3(
                    schema_version="3.1",
                    subject_ref=subject,
                    source_id="user-material",
                    currency=body.currency or "",
                    timezone=body.timezone or "",
                    interval="day",
                    adjustment=body.adjustment or "raw",
                    adjustment_version=str(binding),
                    bars=[bars[k] for k in keys],
                )
            used = {eid for s in series for p in s.points for eid in p.evidence_ids}
            used.update(eid for stat in stats for p in stat.items for eid in p.evidence_ids)
            used.update(eid for k in keys if k in bars for eid in bars[k].evidence_ids)
            gaps = ["preview_truncated"] if preview and len(order) > 20 else []
            pages.append(
                page(
                    "lab",
                    at,
                    "dev_only_unverified",
                    **common,
                    columns=columns,
                    series=series,
                    market=market,
                    stats=stats,
                    sources=[refs[k] for k in sorted(used)],
                    status="partial" if gaps else "ready",
                    gaps=gaps,
                )
            )
        return pages
