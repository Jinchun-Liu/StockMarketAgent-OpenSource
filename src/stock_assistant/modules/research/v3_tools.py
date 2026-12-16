"""Deterministic financial tools shared by the live and replay research runtimes."""

from __future__ import annotations

import ast
import hashlib
import math
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from fractions import Fraction
from functools import cache

from stock_assistant.contracts import research_v3 as v
from stock_assistant.modules.research import v3_catalog
from stock_assistant.modules.research.v3_corpus import (
    DisclosurePageV3,
    SyntheticDisclosureV3,
    load_disclosures,
    visible_disclosures,
)

UNITS = {"亿元": 100_000_000, "百万元": 1_000_000, "万元": 10_000, "元": 1}
# Former names in the local synthetic directory are lookup aliases only.
_FORMER_NAMES = {"demo-yuanchuan": ("远川机械",), "demo-hanjiang": ("汉江电机",)}


def _aliases(doc: SyntheticDisclosureV3) -> tuple[str, ...]:
    return (
        doc.ticker,
        doc.company_id,
        doc.display_name,
        doc.ticker.split(":")[-1],
        *doc.aliases,
        *_FORMER_NAMES.get(doc.company_id, ()),
    )


def resolve_scope(
    q: str,
    as_of: datetime,
    *,
    for_follow_up: bool = False,
    extra: tuple[v3_catalog.Issuer, ...] = (),
) -> v.InputResolutionResultV3:
    result = v3_catalog.resolve(
        v.ResolveQueryV3(schema_version="3.0", q=q, as_of=as_of), extra, for_follow_up=for_follow_up
    )
    if any(c.data_authenticity == "dev_only_unverified" for c in result.candidates):
        return result
    return resolve_input(q, as_of)


def resolve_input(q: str, as_of: datetime) -> v.InputResolutionResultV3:
    if as_of.utcoffset() is None:
        raise ValueError("as_of must be aware")
    current = as_of.astimezone(timezone(timedelta(hours=8)))
    quarter = (current.month - 1) // 3
    periods = {
        "今年前三季度": f"{current.year}Q1-Q3",
        "去年前三季度": f"{current.year - 1}Q1-Q3",
        "上季度": f"{current.year - int(quarter == 0)}Q{quarter or 4}",
        "本季度": f"{current.year}Q{quarter + 1}",
        "去年": f"{current.year - 1}FY",
        "今年": f"{current.year}FY",
    }
    hints = []
    for match in re.finditer("|".join((*periods, *UNITS)), q):
        token = match.group()
        hints.append(
            v.PeriodAndUnitHintV3(
                schema_version="3.0",
                original_text=token,
                resolved_period=periods.get(token),
                unit=token if token in UNITS else None,
                multiplier=Decimal(UNITS[token]) if token in UNITS else None,
            )
        )
    candidates = []
    phrase = q.strip().casefold()
    partial = False
    for doc in {d.company_id: d for d in load_disclosures()}.values():
        names = _aliases(doc)
        alias = next((n for n in names if n.casefold() in phrase), None)
        if not alias and phrase and any(n.casefold().startswith(phrase) for n in names):
            alias = q.strip()
            partial = True
        if alias:
            candidates.append(
                v.InstrumentResolveCandidateV3(
                    schema_version="3.0",
                    ref=doc.company_id,
                    display_name=doc.display_name,
                    ticker=doc.ticker,
                    kind="instrument",
                    matched_alias=alias,
                    data_authenticity=doc.data_authenticity,
                )
            )
    return v.InputResolutionResultV3(
        schema_version="3.0",
        as_of=as_of,
        candidates=candidates,
        hints=hints,
        needs_confirmation=partial or not candidates or len(candidates) > 3,
    )


def _visible(
    subject: str, as_of: datetime, allowed_sources: Sequence[str]
) -> list[SyntheticDisclosureV3]:
    return [
        d
        for d in visible_disclosures(as_of)
        if (d.source_id in allowed_sources or d.document_id in allowed_sources)
        and subject.casefold() in {a.casefold() for a in _aliases(d)}
    ]


def lookup_document(
    subject: str,
    as_of: datetime,
    period: str | None = None,
    *,
    allowed_sources: Sequence[str] = ("synthetic-disclosures",),
) -> SyntheticDisclosureV3 | None:
    return max(
        (d for d in _visible(subject, as_of, allowed_sources) if period in (None, d.period)),
        key=lambda d: (d.period_end, d.known_at),
        default=None,
    )


def _grams(text: str) -> Counter[str]:
    text = re.sub(r"\s+", "", text.casefold().replace("经营现金流", "经营活动现金流量净额"))
    return Counter([*text, *(text[i : i + 2] for i in range(len(text) - 1))])


def _vector(grams: Counter[str]) -> Counter[int]:
    result: Counter[int] = Counter()
    for token, count in grams.items():
        result[int.from_bytes(hashlib.blake2s(token.encode(), digest_size=2).digest()) % 512] += (
            count
        )
    return result


@cache
def _index(doc: SyntheticDisclosureV3) -> tuple[Counter[str], Counter[int]]:
    grams = _grams(
        " ".join(
            [
                doc.title,
                doc.period,
                doc.revision_note or "",
                *(p.section for p in doc.pages),
                *(c.label for p in doc.pages for c in p.cells),
            ]
        )
    )
    return grams, _vector(grams)


def search_disclosures(
    subject: str,
    as_of: datetime,
    query: str = "",
    *,
    allowed_sources: Sequence[str] = ("synthetic-disclosures",),
) -> list[SyntheticDisclosureV3]:
    """Select the rights/PIT slice before computing either ranking."""
    docs = _visible(subject, as_of, allowed_sources)
    docs.sort(key=lambda d: d.period_end, reverse=True)
    if not query:
        return docs
    words = _grams(query)
    vector = _vector(words)

    def cosine(doc: SyntheticDisclosureV3) -> float:
        other = _index(doc)[1]
        return sum(vector[k] * other[k] for k in vector) / (
            math.hypot(*vector.values()) * math.hypot(*other.values()) or 1
        )

    lexical = sorted(docs, key=lambda d: sum((words & _index(d)[0]).values()), reverse=True)
    dense = sorted(docs, key=cosine, reverse=True)
    ranks: dict[str, float] = {d.document_id: 0.0 for d in docs}
    for ranking in (lexical, dense):
        for rank, item in enumerate(ranking, 1):
            ranks[item.document_id] += 1 / (60 + rank)
    return sorted(docs, key=lambda d: ranks[d.document_id], reverse=True)


def _continues(previous: DisclosurePageV3, first: DisclosurePageV3, page: DisclosurePageV3) -> bool:
    return (
        page.page_no == previous.page_no + 1
        and page.table_id == first.table_id
        and page.section == first.section
        and (not page.header or page.header == first.header)
        and (not page.unit or page.unit == first.unit)
        and {(c.col_idx, c.period) for c in first.cells}
        == {(c.col_idx, c.period) for c in page.cells}
    )


def read_evidence_table(
    document: SyntheticDisclosureV3, evidence_id: str
) -> v.MergedTablePreviewV3:
    """Merge only within one document (fixed subject, revision, currency and scope)."""
    groups: list[list[DisclosurePageV3]] = []
    for page in document.pages:
        if groups and _continues(groups[-1][-1], groups[-1][0], page):
            groups[-1].append(page)
        else:
            groups.append([page])
    for group in groups:
        first = group[0]
        cells = []
        highlight = None
        row = 0
        for page in group:
            for local in sorted({c.row_idx for c in page.cells}):
                values = [c for c in page.cells if c.row_idx == local]
                cells.append(
                    v.MergedTableCellV3(
                        schema_version="3.0",
                        row_idx=row,
                        col_idx=0,
                        page=page.page_no,
                        text=values[0].label,
                    )
                )
                for cell in values:
                    if cell.evidence_id in (evidence_id, f"{document.document_id}:{evidence_id}"):
                        highlight = (row, cell.col_idx)
                    cells.append(
                        v.MergedTableCellV3(
                            schema_version="3.0",
                            row_idx=row,
                            col_idx=cell.col_idx,
                            page=page.page_no,
                            text=str(cell.value),
                            evidence_id=cell.evidence_id,
                        )
                    )
                row += 1
        if highlight is not None:
            return v.MergedTablePreviewV3(
                schema_version="3.0",
                title=first.section,
                inherited_header_rows=[list(first.header)] if first.header else [],
                inherited_unit=first.unit or "未标明",
                first_page=first.page_no,
                last_page=group[-1].page_no,
                cells=cells,
                highlighted_row_idx=highlight[0],
                highlighted_col_idx=highlight[1],
            )
    raise KeyError(evidence_id)


def get_revision_chain(
    document: SyntheticDisclosureV3, as_of: datetime, key: str = "cash"
) -> list[v.RevisionChainEntryV3]:
    revisions = sorted(
        (
            d
            for d in load_disclosures()
            if d.document_key == document.document_key
            and d.variant == document.variant
            and max(d.known_at, d.disclosed_at) <= as_of
        ),
        key=lambda d: d.revision_no,
    )
    previous = None
    result = []
    for doc in revisions:
        current = doc.cell(key).value
        result.append(
            v.RevisionChainEntryV3(
                schema_version="3.0",
                revision_no=doc.revision_no,
                disclosed_at=doc.disclosed_at,
                known_at=doc.known_at,
                summary_of_change=doc.revision_note or "首次披露",
                previous_value=previous,
                corrected_value=current,
            )
        )
        previous = current
    return result


def drilldown(evidence_id: str, as_of: datetime, *, allow_raw: bool) -> v.EvidenceDrilldownV3:
    source, _, key = evidence_id.partition(":")
    for doc in load_disclosures():
        if doc.document_id != source or max(doc.disclosed_at, doc.known_at) > as_of:
            continue
        cell = doc.cell(key)
        table = read_evidence_table(doc, evidence_id)
        return v.EvidenceDrilldownV3(
            schema_version="3.0",
            evidence_id=evidence_id,
            document_key=doc.document_key,
            document_version=doc.document_id,
            section_path=table.title.split(" / "),
            as_of=as_of,
            page=next(c.page for c in table.cells if c.evidence_id == evidence_id),
            redacted=not allow_raw,
            redaction_reason=None if allow_raw else "原文展示权限已关闭",
            excerpt=f"{cell.label} {cell.value} {table.inherited_unit}" if allow_raw else None,
            table_preview=table if allow_raw else None,
            revision_chain=get_revision_chain(doc, as_of, key),
        )
    raise KeyError(evidence_id)


@dataclass(frozen=True)
class Operand:
    value: Decimal
    unit: str = "百万元"
    currency: str = "CNY"
    scope: str = "consolidated"
    verified: bool = True


def _fraction(value: Decimal | Fraction | int) -> Fraction:
    if isinstance(value, Decimal):
        if (
            not value.is_finite()
            or abs(value.adjusted()) > 100
            or len(value.as_tuple().digits) > 100
        ):
            raise ValueError("out-of-range decimal")
    elif type(value) not in (Fraction, int):
        raise ValueError("inexact operand")
    result = Fraction(value)
    if max(result.numerator.bit_length(), result.denominator.bit_length()) > 4096:
        raise ValueError("calculation precision limit")
    return result


def calc_financial_metric(
    expression: str,
    operands: Mapping[str, Decimal | Fraction | int | Operand],
    *,
    unit: str = "百万元",
) -> Fraction:
    """Evaluate only names, exact base-ten literals, unary signs and four arithmetic ops."""
    if len(expression) > 500 or not operands or len(operands) > 64 or unit not in UNITS:
        raise ValueError("invalid expression size or target unit")
    amounts = {}
    dimensions = set()
    for name, value in operands.items():
        if isinstance(value, Operand):
            if not value.verified or value.unit not in UNITS:
                raise ValueError("unverified value or unknown unit")
            dimensions.add((value.scope, value.currency))
            amounts[name] = _fraction(value.value) * UNITS[value.unit] / UNITS[unit]
        else:
            amounts[name] = _fraction(value)
    if len(dimensions) > 1:
        raise ValueError("incompatible currency or scope")
    try:
        tree = ast.parse(expression, mode="eval")
    except (SyntaxError, RecursionError) as exc:
        raise ValueError("invalid expression") from exc
    if sum(1 for _ in ast.walk(tree)) > 128:
        raise ValueError("expression too complex")

    def visit(node: ast.expr) -> Fraction:
        if isinstance(node, ast.Name) and node.id in amounts:
            return amounts[node.id]
        if isinstance(node, ast.Constant) and type(node.value) in (float, int):
            token = ast.get_source_segment(expression, node) or ""
            if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", token):
                return _fraction(Decimal(token))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            value = visit(node.operand)
            return -value if isinstance(node.op, ast.USub) else value
        if isinstance(node, ast.BinOp):
            a, b = visit(node.left), visit(node.right)
            if isinstance(node.op, ast.Add):
                return _fraction(a + b)
            if isinstance(node.op, ast.Sub):
                return _fraction(a - b)
            if isinstance(node.op, ast.Mult):
                return _fraction(a * b)
            if isinstance(node.op, ast.Div):
                if not b:
                    raise ValueError("division by zero")
                return _fraction(a / b)
        raise ValueError("unsupported operator or unbound name")

    return visit(tree.body)


@dataclass(frozen=True)
class FinancialWindow:
    quarters: tuple[str, ...]
    evidence_ids: tuple[str, ...]
    result: Fraction
    unit: str


def period_metric(
    cumulative: Mapping[str, tuple[str, Operand]],
    period: str,
    operation: str,
    *,
    unit: str = "百万元",
) -> FinancialWindow:
    """Input is keyed by fiscal quarter (YYYYQ1..4), values are YTD flows."""
    if not re.fullmatch(r"\d{4}Q[1-4]", period):
        raise ValueError("expected a fiscal quarter")
    index = int(period[:4]) * 4 + int(period[-1]) - 1
    windows = {"single": (0,), "yoy": (0, 4), "qoq": (0, 1), "ttm": (3, 2, 1, 0)}
    if operation not in windows:
        raise ValueError("invalid window")
    names = []
    expressions = []
    ids = []
    operands = {}
    for lag in windows[operation]:
        year, q = divmod(index - lag, 4)
        name = f"{year}Q{q + 1}"
        names.append(name)
        keys = [name] if q == 0 else [name, f"{year}Q{q}"]
        for key in keys:
            if key not in cumulative:
                raise ValueError(f"missing period {key}")
            evidence, value = cumulative[key]
            if not evidence:
                raise ValueError("missing citation")
            if key not in operands:
                ids.append(evidence)
            operands[key] = value
        expressions.append("(" + "-".join("q" + k for k in keys) + ")")
    if operation in {"yoy", "qoq"}:
        current, base = expressions
        expression = f"({current}/{base}-1)*100"
    else:
        expression = "+".join(expressions)
    result = calc_financial_metric(expression, {"q" + k: v for k, v in operands.items()}, unit=unit)
    return FinancialWindow(
        tuple(names), tuple(ids), result, "%" if operation in {"yoy", "qoq"} else unit
    )


def build_chart(
    kind: v.ChartKindV3,
    title: str,
    points: list[v.ChartDataPointV3],
    *,
    sample_size: int | None = None,
    market_structure: bool = False,
    alternative: str = "口径变化或未披露项目也可能影响比较。",
) -> v.ControlledChartSpecV3:
    if not points or len({p.unit for p in points}) != 1:
        raise ValueError("empty or mixed-unit chart")
    if any(p.value is not None and p.incomparable_reason for p in points):
        raise ValueError("incomparable point must be a gap")
    residual = None
    if kind == "waterfall":
        values = [Fraction(p.value) for p in points if p.value is not None]
        if len(values) < 2 or len(values) != len(points):
            raise ValueError("incomplete waterfall")
        remaining = values[-1] - sum(values[:-1])
        residual = Decimal(remaining.numerator) / Decimal(remaining.denominator)
    if kind == "event_timeline":
        if any(p.known_at is None for p in points):
            raise ValueError("event missing first known time")
        points = sorted(points, key=lambda p: p.known_at.timestamp() if p.known_at else 0)
    if kind == "calibration" and sample_size is None:
        raise ValueError("explicit calibration sample size required")
    unit = points[0].unit
    columns = {
        "label": "项目",
        "period": "期间",
        "series": "系列",
        "value": "数值",
        "status": "状态",
        "known_at": "首次可知",
    }
    fingerprint = hashlib.sha256(
        (kind + title + "".join(p.model_dump_json() for p in points)).encode()
    )
    return v.ControlledChartSpecV3(
        schema_version="3.0",
        chart_id=fingerprint.hexdigest()[:24],
        kind=kind,
        takeaway=title,
        unit=unit,
        source="各数据点绑定的证据及复算记录",
        points=points,
        columns=[
            v.AccessibleTableColumnV3(
                schema_version="3.0", key=k, label=label, unit=unit if k == "value" else None
            )
            for k, label in columns.items()
        ],
        rows=[
            v.AccessibleTableRowV3(
                schema_version="3.0",
                chart_point_id=p.chart_point_id,
                cells={
                    "label": p.label,
                    "period": p.period,
                    "series": p.series,
                    "value": str(p.value) if p.value is not None else None,
                    "status": p.incomparable_reason
                    or ("缺失" if p.is_missing else "更正" if p.is_corrected else "已核对"),
                    "known_at": p.known_at.isoformat() if p.known_at else None,
                },
            )
            for p in points
        ],
        support=f"依据 {len(points)} 个逐项标注的数据点。"
        + (f"未解释差额 {residual} {unit}。" if residual else ""),
        alternative_explanation=alternative,
        residual_delta=residual,
        sample_size=sample_size,
        market_structure=market_structure,
        suppress_historical_band=sample_size is not None and sample_size < 50,
    )


def character_vector(text: str) -> list[float]:
    """Storage representation of the 512-bin character/bigram index."""
    bins = _vector(_grams(text))
    norm = math.hypot(*bins.values()) or 1.0
    return [bins[i] / norm for i in range(512)]
