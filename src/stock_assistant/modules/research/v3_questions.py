"""Local retrieval over the selected report only. Unmatched qualifiers fail closed."""

import re
from unicodedata import normalize

from stock_assistant.contracts import research_v3 as v
from stock_assistant.modules.research.v3_evidence import published_items, source_ids

_ALIASES = {
    "现金利润比率?|现金覆盖率|现金流与净利润之比|现金流/净利润|现金流比率|比率": "覆盖比",
    (
        "经营活动现金流量净额|经营活动现金净流量|经营现金净流量|"
        "经营现金流量净额|经营现金流|经营现金|现金流|ocf"
    ): "经营现金流",
    "合并净利润|净利润|利润": "利润",
    "库存|存货": "存货",
    "经营性应收项目|经营性应收|应收项目": "应收",
}
_TERMS = re.compile("|".join(_ALIASES), re.I)
_FILLER = re.compile(
    r"这份报告|本次报告|当前报告|报告中|请问|告诉我|可以|能否|为什么|为何|如何|怎么|"
    r"是多少|多少|是什么|哪些|情况|说明|解释|本期|今年|对于|具体|数值|金额|分别|"
    r"结果|数据|公司|有没有|[的为了是吗呢和与及有呀啊]|[\W_]+"
)


def selection_action(question: str) -> v.QuickActionKindV3 | None:
    """Only an entire context-only prompt may bypass substantive topic matching."""
    prompt = re.sub(r"\s+", "", normalize("NFKC", question)).strip("!?。.")
    prompt = re.sub(r"^(?:请问|请)?(?:这个结论|这个数字|这句话|这项指标|这个|这是|这)?", "", prompt)
    if re.fullmatch(
        r"(?:(?:凭什么|为什么|根据什么)(?:这么说|这样说|这么判断)?|有何依据|"
        r"(?:的)?(?:依据|证据|来源)(?:是什么|在哪[里儿]?|呢)?)(?:啊|呀)?",
        prompt,
    ):
        return "view_evidence"
    if re.fullmatch(r"是?(?:怎么|如何)(?:算|计算|得出|推导|推算)(?:出来|出|来)?的?", prompt):
        return "recalculate"
    if re.fullmatch(r"(?:是?什么(?:意思)?|解释(?:一下|这项|这段|这句话)?|怎么理解|呢)", prompt):
        return "explain"
    return None


def _normalize(text: str) -> str:
    def replace(m: re.Match[str]) -> str:
        return next(v for k, v in _ALIASES.items() if re.fullmatch(k, m[0], re.I))

    return _TERMS.sub(replace, text.casefold())


def match_report(report: v.ReportVersionV3, question: str) -> tuple[str, list[str]] | None:
    q = question.strip()
    issuers = []
    for subject in report.subjects:
        name = subject.display_name
        for alias in (name, subject.ref, name[:2]):
            if len(alias) >= 2 and alias in q:
                issuers.append(name)
                q = q.replace(alias, "")
                break
    if q.strip(" 的?\uff1f") in {"结论", "核心结论", "主要结论", "摘要", "总结", "主要发现"}:
        if issuers and len(report.subjects) > 1:
            return None
        refs = [ref for m in report.summary_30s.metrics for ref in m.evidence_ids]
        return (report.summary_30s.core_answer, source_ids(report, refs)) if refs else None
    delinquency = "拖欠" in q
    if delinquency:
        q = re.sub(
            r"(?:这|是否|能|就|可|以|证明|确定|存在|属于|客户|货款|账款|推断|说明)*拖欠(?:货款|账款)?",
            "应收",
            q,
        )
    prior = bool(re.search("上期|去年", q))
    q = re.sub("上期|去年", f"{report.as_of.year - 1} ", q)
    q = re.sub("前三季度|三季报", " Q3 ", q)
    q = re.sub(r"(\d{4})年?", r"\1 ", q)
    tokens = [t for t in _FILLER.split(_normalize(q)) if t]
    if not tokens or all(len(t) < 2 for t in tokens):
        return None
    # Rank exact matching text from bound claims, headline values and chart points.
    # Every content term must be accounted for, including foreign company names.
    options: list[tuple[tuple[bool, bool, int, int], str, list[str]]] = []
    for item in published_items(report):
        if not item.evidence_ids:
            continue
        if isinstance(item, v.ReportClaimItemV3):
            if item.category not in ("fact", "calculation", "inference"):
                continue
            text = item.text
        else:
            text = f"{item.period} {item.label} {item.value} {item.unit}"
        normalized = _normalize(text).replace("q1-q3", "q1 q3")
        if not all(t in normalized for t in tokens):
            continue
        if issuers and len(report.subjects) > 1 and not all(x in text for x in issuers):
            continue
        refs = source_ids(report, item.evidence_ids)
        old = all(":prior_" in key for key in refs)
        # Prefer direct statement cells to reconciliation duplicates and derived ratios.
        rank = (prior != old, any("bridge_" in key for key in refs), len(refs), len(text))
        options.append((rank, text, refs))
    if not options:
        return None
    _, statement, leaves = min(options)
    if delinquency:
        statement = "仅凭经营性应收项目的变动不能确定客户拖欠。"
    return statement, leaves
