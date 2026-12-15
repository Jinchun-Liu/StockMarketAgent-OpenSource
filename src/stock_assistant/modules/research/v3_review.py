# ruff: noqa: RUF001  # Localized Chinese punctuation.
"""Point-in-time hypothesis verification and synthetic replay boundaries."""

from __future__ import annotations

import hashlib
import operator
import re
from datetime import UTC, datetime
from fractions import Fraction
from functools import cache
from uuid import uuid4

from stock_assistant.contracts import research_v3 as v
from stock_assistant.modules.research.v3_corpus import SyntheticDisclosureV3, load_disclosures


class ReviewChange(v.ResourceChangeV3[v.HypothesisReviewTriggerRequestV3]):
    """Internal mutation payload. The optional replay header participates in receipt hashing."""

    synthetic_replay: str | None = None


REPLAY_CUTOFFS = {
    "pending": datetime(2026, 12, 31, 1, tzinfo=UTC),
    "annual_standard": datetime(2027, 3, 29, 1, tzinfo=UTC),
    "annual_corrected": datetime(2027, 4, 12, 1, tzinfo=UTC),
    "negative_profit": datetime(2027, 3, 29, 1, tzinfo=UTC),
}
ANNUAL_SOURCES = {
    "annual",
    "annual_report",
    "official_disclosures",
    "official_disclosures_only",
    "年报",
    "年度报告",
    "正式披露",
    "利润表",
    "现金流量表",
    "synthetic-disclosures",
}


def supported_rule(rule: v.HypothesisCreateRequestV3) -> bool:
    expression = re.sub(r"\s+", "", rule.metric_expression.casefold()).replace("／", "/")
    numerator, _, denominator = expression.partition("/")
    if numerator not in {
        "ocf",
        "cfo",
        "operating_cash_flow",
        "经营活动现金流量净额",
        "经营活动现金净流量",
        "经营现金净流量",
        "经营现金流",
        "经营活动产生的现金流量净额",
    }:
        return False
    if denominator not in {
        "np",
        "net_profit",
        "merged_net_profit",
        "consolidated_net_profit",
        "合并净利润",
        "净利润",
    }:
        return False
    condition = re.sub(r"\s+", "", rule.applicability_condition.casefold()).replace("＞", ">")
    return bool(
        re.fullmatch(
            r"(?:np|(?:(?:consolidated|merged)_)?net_profit|(?:合并)?净利润)"
            r"(?:>0(?:\.0+)?|为正|必须为正|大于零|大于0)"
            r"(?:[,，。且]*(?:期间和合并口径一致|期间一致|合并口径一致))?[。.]?",
            condition,
        )
    )


def _revision_hash(doc: SyntheticDisclosureV3 | None) -> str:
    payload = doc.model_dump_json() if doc else "missing"
    return hashlib.sha256(payload.encode()).hexdigest()


@cache
def _review_sources() -> dict[str, SyntheticDisclosureV3]:
    return {_revision_hash(doc): doc for doc in load_disclosures()}


def review_source(revision_hash: str) -> SyntheticDisclosureV3 | None:
    """Resolve the exact reviewed revision, including superseded annual filings."""
    return _review_sources().get(revision_hash)


def review(
    card: v.HypothesisCardV3, doc: SyntheticDisclosureV3 | None, now: datetime
) -> v.HypothesisReviewRecordV3:
    authorized = doc is not None and any(
        source.strip().casefold() in ANNUAL_SOURCES | REPLAY_CUTOFFS.keys()
        or source in (doc.document_key, doc.document_id)
        for source in card.ruling_sources
    )
    ruling: v.HypothesisRulingV3 = "needs_supplement"
    actual = "尚无可核验的同期合并披露，或判据和授权需要补充。"
    change = "暂不裁定。"
    brier = None
    ids: list[str] = []
    reviewed_doc = None
    if (
        doc
        and supported_rule(card)
        and authorized
        and doc.period == card.target_period
        and doc.scope == "consolidated"
        and max(doc.known_at, doc.disclosed_at) <= now
    ):
        reviewed_doc = doc
        profit = doc.net_profit
        cash = doc.operating_cash_flow
        ids = [doc.cell("cash").evidence_id, doc.cell("profit").evidence_id]
        actual = f"{doc.title}，经营现金流 {cash}，合并净利润 {profit}（百万元）。"
        if profit <= 0:
            ruling = "not_applicable"
            change = "净利润非正，列示绝对额，暂停解释比率。"
        else:
            ratio = Fraction(cash) / Fraction(profit)
            compare = {
                ">=": operator.ge,
                ">": operator.gt,
                "<": operator.lt,
                "<=": operator.le,
                "==": operator.eq,
            }[card.comparison_operator]
            success = compare(ratio, Fraction(card.threshold_value))
            ruling = "satisfied" if success else "unsatisfied"
            change = (
                f"{cash} / {profit} = {cash * 100 / profit:.1f}%，"
                + ("达到" if success else "未达到")
                + f"判据 {card.comparison_operator} {card.threshold_value * 100}%。"
            )
            if card.prior_probability is not None:
                brier = (card.prior_probability - int(success)) ** 2
    return v.HypothesisReviewRecordV3(
        schema_version="3.0",
        review_id=uuid4(),
        hypothesis_id=card.hypothesis_id,
        rule_version=card.rule_version,
        source_revision_hash=_revision_hash(reviewed_doc),
        reviewed_at=now,
        ruling=ruling,
        post_mortem=v.PostMortemFourColumnV3(
            schema_version="3.0",
            prior_basis=card.proposition,
            new_disclosures=actual,
            what_changed=change,
            still_unknown="全年比率不能证明前三季度客户拖欠，仍需账龄、票据和其他往来明细。",
        ),
        brier_error=brier,
        evidence_ids=ids,
        change_reason="依据新披露或更正重新核验，原判定保留。" if card.reviews else None,
    )
