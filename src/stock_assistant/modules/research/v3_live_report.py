"""Validate both readings of each live claim against the same frozen operands."""

import re
import unicodedata
from decimal import ROUND_HALF_EVEN, ROUND_HALF_UP, Decimal, InvalidOperation, localcontext

from stock_assistant.contracts import research_v3 as v
from stock_assistant.modules.research.v3_evidence import resolve_leaves
from stock_assistant.modules.research.v3_harness_runtime import DraftClaim, ReportDraft, Runtime

FALLBACK = "部分模型自由陈述因数值或引用未通过复核已回退为工具精确值"
_TITLES = {
    "thesis": "核心判断与成立前提",
    "bull_drivers": "看多驱动与财务印证",
    "bear_risks": "看空反证与潜在风险",
    "financial_quality": "财务质量与复算",
    "valuation_boundary": "估值边界与跟踪条件",
    "catalysts": "催化因素与跟踪条件",
    "open": "证据缺口与待验证假设",
}
_DISCLAIMER = re.compile(
    r"不构成(?:任何)?(?:买入|卖出)(?:或卖出)?建议|不设(?:定)?目标价|\bsell-(?:through|side)\b", re.I
)
_BANNED = re.compile(
    r"买入|卖出|加仓|减仓|建仓|清仓|满仓|抄底|目标价|稳赚|保本|保证收益|必涨|翻倍收益|强烈推荐"
    r"|(?:建议|立即|现在)(?:购买|买进|卖掉|做多|做空)|(?<![a-z])(?:buy|sell|target\s*price|guaranteed\s*returns?)(?![a-z])",
    re.I,
)
_PERIOD = re.compile(
    r"(?<![\d.])(?:3M|[135]Y)(?![a-z\d])|"
    r"(?<![\d.$])(?:(?:\d{4}\s*年\s*)?\d{1,2}\s*月(?:\s*\d{1,2}\s*日)?"
    r"|(?:前|近|过去|未来|连续)\s*\d+\s*个?(?:月|季度|财季|年|财年|交易日)"
    r"|第\s*[1-4一二三四]\s*季(?:度)?|(?:10-[KQ]|8-K)|FY\s*\d{2,4}|[1-4]Q\s*\d{2,4}|Q[1-4]"
    r"|Item\s*\d+[A-Za-z]?|Top\s*\d+|(?<![a-z0-9])(?!(?:USD|CNY|RMB|EUR|HKD|FCF)\d)"
    r"[a-z]{1,6}-?\d{2,4}[a-z0-9-]*(?![a-z0-9])"
    r"|(?:19|20)\d\d(?:[-/]\d{2}[-/]\d{2}|Q[1-4]|(?=年|财年|年度|季报|[ /-]*Q[1-4]|年报|财报)))"
    r"(?![\d.]|\s*(?:%|百万|万|亿|元|美元|倍|个?百分点|USD|million|billion))"
    r"|(?:^|\n)\s*\d{1,2}[、)]",
    re.I,
)
_NUMBER = re.compile(r"[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|[-+]?\.\d+")
_UNIT = re.compile(
    r"\s*(个?百分点|%|倍|百万美元|百万元|亿美元|亿元|万美元|万元|美元|元|亿|万|USD|million|billion)",
    re.I,
)
_SCALE: dict[str, int | Decimal] = {
    "亿": 100,
    "万": Decimal("0.01"),
    "百万": 1,
    "": Decimal("0.000001"),
    "million": 1,
    "billion": 1000,
}


def _normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text).replace("\u2212", "-").replace("\uff0c", ",")


def _safe(text: str) -> bool:
    normalized = _DISCLAIMER.sub(" ", _normalize(text))
    compact = re.sub(r"[\W_]+", "", normalized)
    return bool(text.strip()) and not (
        _BANNED.search(compact)
        or _BANNED.search(normalized)
        or re.search(
            r"https?://|(?:web|sec|bar|mat|ratio):|[零〇一二两三四五六七八九十][零〇一二两三四五六七八九十百千万亿点]*(?:元(?!器件)|美元|个百分点|万|亿)|百分之|千分之|[0-9][eE][+-]?\d",
            normalized,
        )
    )


def _tokens(text: str) -> list[tuple[Decimal, str]]:
    normalized = _PERIOD.sub(" ", _normalize(text))
    found = []
    for match in _NUMBER.finditer(normalized):
        unit = _UNIT.match(normalized, match.end())
        suffix = unit[1].lower().removeprefix("个") if unit else ""
        before = normalized[: match.start()].rstrip()
        if before.endswith(("$", "USD")):
            suffix = suffix or "美元"
        if suffix == "" and re.search(r"(?:比率|毛利率|净利率|增长率|占比)(?:为|达|约)?$", before):
            suffix = "%"
        value = Decimal(match[0].replace(",", ""))
        if before.endswith(("负", "负值为")):
            value = -value
        found.append((value, suffix))
    return found


def _matches(amount: Decimal, unit: str, actual: Decimal, source: str) -> bool:
    if unit == "usd" and source == "美元":
        unit = "美元"
    if unit and unit != source:
        if source not in ("百万美元", "百万元") or unit in ("%", "百分点", "倍"):
            return False
        if ("美" in unit or unit == "usd") and source != "百万美元":
            return False
        if unit in ("元", "万元", "亿元", "百万元") and source != "百万元":
            return False
        scale = _SCALE.get(unit.replace("美元", "").replace("元", "").replace("usd", ""))
        if scale is None:
            return False
        actual /= scale
    if amount.is_zero() and not actual.is_zero():
        return False
    return any(
        actual.quantize(amount, rounding=mode) == amount
        for mode in (ROUND_HALF_UP, ROUND_HALF_EVEN)
    )


def _verify(
    r: Runtime, item: DraftClaim, index: int
) -> tuple[v.ReportClaimItemV3, v.ReportClaimItemV3] | None:
    refs = item.citations
    calc = item.calculation_id
    alt = (item.alternative_explanation or "").strip()
    texts = [item.plain_text, item.professional_text, *([alt] if alt else [])]
    # Expand a server-issued shorthand only for its own verified calculation.
    # Hidden leaves are lineage, never an extra pool of numbers to match against.
    compact = bool(
        calc
        and calc in r.traces
        and "@" + calc in refs
        and any(
            row.get("citations") == "@" + calc
            or any(value.endswith("|" + calc + "|@" + calc) for value in row.values())
            for row in r.finance_context
        )
    )
    if compact:
        refs = [ref for ref in refs if ref != f"@{calc}"]
    if not all(map(_safe, texts)) or not set(refs) <= r.evidence.keys():
        return None
    explicit = refs
    if compact and calc:
        refs = list(dict.fromkeys([*refs, *resolve_leaves(r.traces, [calc], r.evidence.keys())]))
    category = item.category
    if category in ("fact", "calculation", "inference") and not refs:
        return None
    if (category == "inference" and not alt) or (category == "calculation" and not calc):
        return None
    web = any(ref.startswith("web:") for ref in refs)
    if web and category not in ("inference", "hypothesis"):
        return None
    values = [
        (r.values[k], r.units[k]) for k in explicit if k in r.values and not k.startswith("web:")
    ]
    if calc is not None:
        if calc not in r.traces or not set(
            resolve_leaves(r.traces, [calc], r.evidence.keys())
        ) <= set(refs):
            return None
        trace = r.traces[calc]
        result = trace.result
        if result is None and trace.numerator is not None and trace.denominator:
            result = Decimal(trace.numerator) / Decimal(trace.denominator)
        if result is not None:
            values.append((result, trace.unit))
    numbers: list[Decimal] = []
    for text in texts:
        for amount, unit in _tokens(text):
            if not any(_matches(amount, unit, n, u) for n, u in values):
                return None
            if amount not in numbers:
                numbers.append(amount)
    if category in ("inference", "calculation", "fact") and re.search(
        "导致|源于|归因于|证明|拖欠|逾期|滞销|积压", "".join(texts)
    ):
        category = "hypothesis"
    direction = {"positive": "up", "negative": "down", "neutral": "flat"}.get(
        item.direction, "unknown"
    )
    block = v.ReportClaimItemV3.model_validate(
        dict(
            schema_version="3.0",
            claim_id=f"live:{index}",
            category=category,
            text=item.plain_text,
            evidence_ids=refs,
            calculation_id=calc,
            bound_numbers=numbers,
            direction=direction,
            alternative_explanation=alt or None,
            known_at=r.now if refs else None,
        )
    )
    return block, block.model_copy(update={"text": item.professional_text})


def _supported_thesis(r: Runtime, text: str) -> bool:
    values = [(value, r.units[k]) for k, value in r.values.items() if k in r.units]
    try:
        with localcontext() as ctx:
            ctx.prec = 64
            for trace in r.traces.values():
                if trace.result is not None:
                    values.append((trace.result, trace.unit))
                elif trace.numerator is not None and trace.denominator:
                    values.append(
                        (Decimal(trace.numerator) / Decimal(trace.denominator), trace.unit)
                    )
            return all(
                any(_matches(amount, unit, n, u) for n, u in values)
                for amount, unit in _tokens(text)
            )
    except (InvalidOperation, ValueError):
        return False


class LiveReport:
    def __init__(self, r: Runtime, draft: ReportDraft | None) -> None:
        self.groups: dict[str, list[tuple[v.ReportClaimItemV3, v.ReportClaimItemV3]]] = {}
        self.headline = ""
        self.thesis = ""
        if not draft or r.narrow_focus:
            return

        def prose(text: str, *, verify: bool = False) -> bool:
            if not text:
                return False
            if not _safe(text) or (verify and not _supported_thesis(r, text)):
                r.gaps.append(FALLBACK)
                return False
            return True

        with localcontext() as ctx:
            ctx.prec = 64
            for index, item in enumerate(draft.claims if r.evidence else []):
                try:
                    pair = _verify(r, item, index)
                except (InvalidOperation, ValueError):
                    pair = None
                if pair:
                    self.groups.setdefault(item.section, []).append(pair)
                else:
                    r.gaps.append(FALLBACK)
        if r.evidence and prose(draft.core_thesis, verify=True):
            self.thesis = draft.core_thesis
        if r.evidence and prose(draft.headline):
            self.headline = draft.headline
        r.gaps.extend(g for g in draft.gaps if prose(g))
        for i, text in enumerate(draft.hypothesis_suggestions if r.evidence else []):
            if prose(text):
                block = v.ReportClaimItemV3(
                    schema_version="3.0",
                    claim_id=f"suggestion:{i}",
                    category="hypothesis",
                    text=text,
                )
                self.groups.setdefault("open", []).append((block, block))

    def sections(self, blocks: list[v.ReportClaimItemV3]) -> list[v.ReportSectionV3]:
        for block in blocks:
            group = "open" if block.category == "unknown" else "financial_quality"
            self.groups.setdefault(group, []).append((block, block))
        return [
            v.ReportSectionV3(
                schema_version="3.0",
                anchor=k,
                title=title,
                plain_blocks=[p for p, _ in self.groups[k]],
                professional_blocks=[q for _, q in self.groups[k]],
            )
            for k, title in _TITLES.items()
            if k in self.groups
        ]


def finance_keys(r: Runtime) -> list[str]:
    keys = []
    if not r.subjects:
        return []
    for metric in (
        "revenue",
        "gross_margin",
        "cfo",
        "net_income",
        "gross_profit",
        "operating_income",
    ):
        if metric == "gross_margin":
            ratio = next(
                (
                    ref
                    for ref in reversed(r.traces)
                    if r.labels.get(ref) == r.subjects[0] + " 毛利率"
                ),
                None,
            )
            if ratio:
                keys.append(ratio)
            continue
        ref = next(
            (
                k
                for k, e in r.evidence.items()
                if k.startswith("sec:") and e.section_path[:2] == [r.subjects[0], metric]
            ),
            None,
        )
        if ref:
            keys.append(ref)
    return keys[:3]


def dimensions(r: Runtime) -> list[v.QualityDimensionScoreV3]:
    if not r.evidence or r.narrow_focus:
        return []
    if not any(k.startswith("sec:") for k in r.evidence):
        return [
            v.QualityDimensionScoreV3(
                schema_version="3.0",
                dimension="证据完整性",
                score=None,
                unscored_reason="仅有事件线索或局部资料\uff0c缺少同口径财务序列。",
            )
        ]
    rows = sorted(
        (k for k in r.traces if r.labels.get(k, "").startswith(r.subjects[0] + " ")),
        key=lambda k: r.periods[k].split("至")[-1],
        reverse=True,
    )
    changes: dict[str, dict[str, Decimal]] = {}
    for row in rows:
        changes.setdefault(r.periods[row], {})[row.partition(":")[0]] = r.values[row]
    growth = next(
        (
            min(x["revenue_yoy"], x["net_income_yoy"])
            for x in changes.values()
            if "revenue_yoy" in x and "net_income_yoy" in x
        ),
        None,
    )
    stability = next(
        (abs(x["gross_margin_delta_pp"]) for x in changes.values() if "gross_margin_delta_pp" in x),
        None,
    )
    conversion = next((r.values[x] for x in rows if r.labels[x].endswith("盈利现金转化率")), None)

    def dimension(name: str, score: Decimal | None, why: str) -> v.QualityDimensionScoreV3:
        return v.QualityDimensionScoreV3(
            schema_version="3.0",
            dimension=name,
            score=score,
            unscored_reason=why if score is None else None,
        )

    return [
        dimension(
            "营收与盈利增长质量(营收与净利润同比增速较低值,%)",
            growth,
            "缺少同口径营收或净利润正基期。",
        ),
        dimension(
            "毛利率稳定性(同比绝对差,百分点)",
            stability,
            "缺少同口径两期毛利和正营收。",
        ),
        dimension("盈利现金转化率(%)", conversion, "缺少同期间经营现金流或正净利润。"),
        dimension(
            "估值数据完备度",
            None,
            "仅展示可复算估值, 不对估值水平评分。"
            if any(x.startswith("market_cap:") for x in rows)
            else "缺少截点股价和同口径股本。",
        ),
    ]
