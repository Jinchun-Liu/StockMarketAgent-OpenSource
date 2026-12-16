"""Resolve an investigation directive once, before discovery, replay or publication."""

from __future__ import annotations

import re
from dataclasses import dataclass

from stock_assistant.contracts import research_v3 as v

# Topic codes match the statement cell identifiers, independent of revision and period.
_TOPIC = re.compile(
    r"(?P<cash>经营(?:活动)?(?:产生的)?现金|现金流|ocf)"
    r"|(?P<profit>利润|净利|净赚)"
    r"|(?P<revenue>营业收入|营收|收入|销售额)"
    r"|(?P<bills>应收票据|票据)"
    r"|(?P<receivables>应收|回款|拖欠|账龄|逾期)"
    r"|(?P<inventory>存货|库存|滞销|积压)"
    r"|(?P<payables>应付|付款)"
    r"|(?P<other>其他调整)"
    r"|(?P<overseas>海外|境外|国外)"
    r"|(?P<market>行情|市场结构|量价|行为压力|历史可比区间|股价)",
    re.I,
)
_STOP = r"停止|暂停(?:看|查|调查)?|别看|不看|不再|不要看|排除"
_SOURCE = (
    r"(?:正式)?披露|(?:公开)?公告|(?:[\w.·-]{1,32}的?\s*)?"
    r"(?:财报|年报|半年报|季报|中报)|(?:所给)?(?:附件|材料|资料)"
)
_REDIRECT = (
    r"改查|改为(?:调查|查看|查|看)?|转查|转而调查|改看|只查|仅查"
    rf"|(?:只看|仅看)(?!\s*(?:{_SOURCE}))"
)
_MARKER = re.compile(f"(?P<stop>{_STOP})|(?P<focus>{_REDIRECT})")
_WITH_EMPHASIS = re.compile(_MARKER.pattern + r"|重点看|重点查|着重看")
TABLES = {
    "cash": "cash_flow",
    "profit": "income",
    "revenue": "income",
    "receivables": "bridge",
    "inventory": "bridge",
    "payables": "bridge",
    "other": "bridge",
}


def topics(text: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(m.lastgroup for m in _TOPIC.finditer(text) if m.lastgroup))


@dataclass(frozen=True)
class Directive:
    question: str
    excluded_topics: frozenset[str]
    active_requested_topics: tuple[str, ...]
    restricted: bool

    @property
    def metrics(self) -> tuple[str, ...]:
        if "overseas" in self.active_requested_topics:
            # The governed synthetic filings contain consolidated data only.
            return ()
        return tuple(t for t in self.active_requested_topics if t in TABLES)

    @property
    def tables(self) -> set[str]:
        return {TABLES[t] for t in self.metrics}

    def allows_ref(self, ref: str) -> bool:
        return ref.rsplit(":", 1)[-1].removeprefix("prior_") in self.metrics

    def checkpoint(self) -> dict[str, object]:
        return {
            "excluded_topics": sorted(self.excluded_topics),
            "active_requested_topics": list(self.active_requested_topics),
        }


def resolve_directive(question: str, *, supplement: bool = False) -> Directive:
    """A stop applies up to the next clause. Only the last positive redirect is active."""
    # Emphasis adds to an initial question, but can redirect a stopped or resumed inquiry.
    pattern = _WITH_EMPHASIS if supplement or re.search(_STOP, question) else _MARKER
    last = question.strip().splitlines()[-1]
    if pattern.search(last) or "分开看" in last:
        question = last
    excluded: set[str] = set()
    active = []
    markers = list(pattern.finditer(question))
    for index, marker in enumerate(markers):
        if index == 0:
            active.append(question[: marker.start()])
        end = markers[index + 1].start() if index + 1 < len(markers) else len(question)
        clause = question[marker.end() : end]
        if marker.lastgroup == "stop":
            stopped, *rest = re.split(r"[,\uFF0C。;\uFF1B\n]", clause, maxsplit=1)
            excluded.update(topics(stopped))
            active.extend(rest)
        else:
            active = [clause]
    text = " ".join(active).strip(" ,\uff0c。;\uff1b、") if markers else question
    requested = tuple(t for t in topics(text) if t not in excluded)
    restricted = bool(
        markers or supplement or "分开看" in text or re.search("国内(?:库存|存货)", text)
    )
    return Directive(text, frozenset(excluded), requested, restricted)


def project_preview(evidence: v.EvidenceDrilldownV3, refs: set[str]) -> None:
    """Keep the original row and column coordinates without leaking neighboring topics."""
    table = evidence.table_preview
    if table:
        rows = {c.row_idx for c in table.cells if c.evidence_id in refs}
        table.cells = [
            c
            for c in table.cells
            if c.row_idx in rows and (not c.evidence_id or c.evidence_id in refs)
        ]
