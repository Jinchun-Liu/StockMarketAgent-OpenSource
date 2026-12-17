"""Publish only facts and calculations bound to validated tool results."""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import date
from decimal import Decimal
from uuid import UUID

from stock_assistant.contracts import research_v3 as v
from stock_assistant.modules.research.finance_metrics import fiscal_span
from stock_assistant.modules.research.v3_evidence import resolve_leaves
from stock_assistant.modules.research.v3_harness_methods import CASH, PEER, READ, REVISION
from stock_assistant.modules.research.v3_harness_runtime import (
    DRIVERS,
    STOCK_GAP,
    ReportDraft,
    Runtime,
)
from stock_assistant.modules.research.v3_live_report import LiveReport, dimensions, finance_keys
from stock_assistant.modules.research.v3_tools import build_chart


def operands(r: Runtime, key: str) -> list[str]:
    return resolve_leaves(r.traces, [key], r.evidence.keys())


def point(
    r: Runtime, key: str, label: str | None = None, reason: str | None = None
) -> v.ChartDataPointV3:
    refs = operands(r, key)
    doc = r.docs.get(refs[0].split(":")[0])
    return v.ChartDataPointV3(
        schema_version="3.0",
        chart_point_id=key,
        label=label or r.labels[key],
        period=r.periods[key],
        value=None if reason else r.values[key],
        unit=r.units[key],
        evidence_ids=refs,
        calculation_id=key if key in r.traces else None,
        known_at=doc.known_at
        if doc
        else (
            r.market.pit_lineage.assessment_revision_known_at
            if r.market and key.startswith("behavior:")
            else r.now
        ),
        incomparable_reason=reason,
        is_corrected=bool(doc and doc.revision_no > 1),
    )


def claim(r: Runtime, key: str) -> v.ReportClaimItemV3:
    p = point(r, key)
    doc = r.docs.get(p.evidence_ids[0].split(":")[0])
    source = (
        ""
        if not doc
        else doc.display_name
        + ("原版" if doc.document_id in r.history else "更正版" if doc.revision_no > 1 else "")
        + ("母公司" if doc.scope == "parent_only" else "")
    )
    detail = r.evidence.get(key)
    where = ""
    if detail and detail.page and doc:
        cell = doc.cell(key.split(":")[1])
        where = f"({detail.section_path[-1]}, 第{detail.page}页, 第{cell.col_idx}列"
        if detail.table_preview and detail.page != detail.table_preview.first_page:
            where += f", 单位沿用第{detail.table_preview.first_page}页"
        where += ")"
    elif detail and detail.table_preview and not doc:
        where = f"({detail.section_path[0]}, 第{detail.table_preview.highlighted_col_idx}列)"
    value = r.values[key]
    rendered = (
        str(value) if key not in r.traces or value <= 0 or r.units[key] == "%" else f"+{value}"
    )
    text = f"{source} {p.period} {p.label}为 {rendered}{p.unit}{where}。".strip()
    return v.ReportClaimItemV3(
        schema_version="3.0",
        claim_id="claim:" + key,
        text=text,
        category="calculation" if p.calculation_id else "fact",
        known_at=p.known_at,
        evidence_ids=p.evidence_ids,
        calculation_id=p.calculation_id,
        bound_numbers=[value],
    )


def highlights(r: Runtime, prefix: str) -> tuple[str, list[str]]:
    q = r.q
    keys = [prefix + k for k in ("cash", "ratio", "delta_cash")]
    qualified = [k for k in keys if k in r.values]
    docs = r.read_docs
    selected = prefix + r.focus
    if r.period_focus:
        answer = claim(r, r.period_focus).text
        if r.gaps:
            answer += " " + r.gaps[-1]
        return answer, [r.period_focus]
    if not r.values:
        return "暂无符合授权与时点要求的证据。", []
    if r.inventory_only:
        return "国内存货拆分未披露, 无法以合并数据推断地区变动。", [
            selected
        ] if selected in r.values else []
    if r.breakdown_only:
        return "未披露应收账款账龄和票据结算拆分, 无法单独归因。", [
            selected
        ] if selected in r.values else []
    if r.narrow_focus:
        if "上年同期" in q or "去年同期" in q:
            selected = prefix + "prior_" + r.focus
        if selected not in r.values and not docs:
            selected = next(iter(r.values))
        if selected not in r.values:
            r.gaps.append("缺少所选期间的目标科目。")
            return r.gaps[-1], []
        return claim(r, selected).text, [selected]
    if r.peers and not r.verified_peers:
        r.gaps.append("本次未执行经核验的同行比较, 仅列各公司独立披露。")
        return "以下为各公司的独立披露。", []
    if r.verified_peers:
        diffs = [k for k in r.traces if k.startswith("diff:") and r.focus in k]
        if re.search("覆盖率|之比", q):
            diffs = [k for k in r.traces if k.startswith("diff:") and "ratio" in k]
        answer = "仅比较期间一致的合并报表。"
        if diffs:
            answer += claim(r, diffs[0]).text
        if any(d.scope != "consolidated" for d in docs):
            answer += "母公司半年报不能直接排名。"
        return answer, diffs[:1]
    if docs and docs[0].period.endswith("FY") and prefix + "ratio" in r.values:
        result = "满足" if r.values[prefix + "ratio"] >= 90 else "不满足"
        r.gaps.append("全年比率不能证明前三季度回款原因或库存积压。")
        return f"全年现金利润比为 {r.values[prefix + 'ratio']}%, {result}九成门槛。", qualified
    if (
        re.search(
            "未授权|只授权|只允许|单季|营业净利率|第四季度|三季报.*全年|拖欠|逾期|票据|滞销", q
        )
        and r.gaps
    ):
        return r.gaps[-1], qualified
    if re.search("高出|差额|超过", q) and prefix + "gap" in r.values:
        return claim(r, prefix + "gap").text, [prefix + "gap"]
    if "上年同期" in q and "覆盖率" in q and prefix + "prior_ratio" in r.values:
        return claim(r, prefix + "prior_ratio").text, [prefix + "prior_ratio"]
    if prefix + "delta_cash" in r.values:
        drivers = [prefix + "delta_" + k for k in DRIVERS if prefix + "delta_" + k in r.values]
        if len(drivers) == len(DRIVERS):
            worst = min(drivers, key=lambda k: r.values[k])
            if worst.endswith("inventory"):
                r.gaps.append(STOCK_GAP)
            cash, delta = (r.values[prefix + k] for k in ("cash", "delta_cash"))
            answer = f"经营现金净流量为 {cash}百万元, 同比变动 {delta}百万元。"
            answer += f"最大拖累是{r.labels[worst]} {r.values[worst]}百万元。"
            if prefix + "ratio_pp" in r.values:
                start, end, change = (
                    r.values[prefix + k] for k in ("prior_ratio", "ratio", "ratio_pp")
                )
                answer += f"现金利润比从 {start}% 变为 {end}%, 变动 {change} 个百分点。"
            return answer, qualified
    if "上年同期" in q and prefix + "prior_" + r.focus in r.values:
        selected = prefix + "prior_" + r.focus
    if selected not in r.values:
        selected = next(iter(r.values))
    return claim(r, selected).text, [selected]


def _history_points(r: Runtime) -> list[v.ChartDataPointV3]:
    """Prefer a complete recent series without mixing FY, quarters or currencies."""
    if not r.subjects:
        return []
    groups: dict[tuple[str, int, str, str], dict[str, str]] = defaultdict(dict)
    labels = [
        f"{r.subjects[0]} {name}" for name in ("营业收入", "净利润", "毛利率", "简化自由现金流")
    ]
    for ref, label in r.labels.items():
        period = r.periods[ref]
        if label not in labels or "至" not in period or period.startswith("TTM"):
            continue
        start, end = period.split("至")
        span = fiscal_span(date.fromisoformat(start), date.fromisoformat(end))
        if span not in (1, 4):
            continue
        source = r.evidence[operands(r, ref)[0]]
        if not source.evidence_id.startswith("sec:"):
            continue
        basis = source.section_path[5] if len(source.section_path) > 5 else ""
        groups[label, span, r.units[ref], basis][end] = ref
    if not groups:
        return []
    best = max(groups, key=lambda k: (min(len(groups[k]), 8), -labels.index(k[0]), k[1]))
    return [point(r, ref) for _, ref in sorted(groups[best].items())[-8:]]


def publish(
    r: Runtime, session_id: UUID, version: int, model_id: str, mode: str, draft: ReportDraft | None
) -> v.ReportVersionV3:
    docs = r.read_docs
    prefix = docs[0].document_id + ":" if docs else ""
    answer, keys = highlights(r, prefix)
    # Preserve the tool fallback, without rendering hundreds of hidden
    # dependencies and daily inputs as separate paragraphs.
    blocks = (
        [claim(r, key) for key in (finance_keys(r) or keys)]
        if r.finance_context and not docs
        else [claim(r, key) for key in r.values]
    )
    live = LiveReport(r, draft) if mode == "live_astra" else None
    if live:
        keys = finance_keys(r) or keys
        if live.thesis:
            answer = live.thesis
        elif keys:
            answer = claim(r, keys[0]).text
        if not r.evidence:
            subject = "、".join(r.subjects) or "未匹配主体"
            answer = f"{subject} 在当前来源范围({r.request.source_policy})内无可核验证据。"
            answer += "请核对证券代码、启用官方披露或上传对应期间财报。"
            r.gaps.append(answer)
    points = []
    kind: v.ChartKindV3 = "line_bar"
    bridge = [prefix + "prior_cash", *(prefix + "delta_" + k for k in DRIVERS), prefix + "cash"]
    if r.verified_peers:
        kind = "horizontal_peer"
        for doc in docs:
            ref = doc.document_id + ":" + r.focus
            if ref not in r.values:
                continue
            reason = None
            if (
                doc.scope != "consolidated"
                or doc.fiscal_year_end != "12-31"
                or doc.period != docs[0].period
            ):
                reason = (
                    f"{doc.display_name}财年截止{doc.fiscal_year_end}, "
                    f"{doc.period_start}至{doc.period_end}为母公司口径, "
                    "缺少同期合并口径数据, 不可比。"
                )
                r.gaps.append(reason)
            points.append(point(r, ref, doc.display_name, reason))
    elif not r.narrow_focus and not r.peers and all(k in r.values for k in bridge):
        kind = "waterfall"
        points = [point(r, key) for key in bridge]
    elif keys:
        if r.finance_context and not r.peers and not r.narrow_focus:
            points = _history_points(r)
        points = points or [point(r, keys[0])]
    if not points:
        points = [
            v.ChartDataPointV3(
                schema_version="3.0",
                chart_point_id="missing",
                label="资料不足",
                period="截至研究时点",
                unit="未披露",
                value=None,
                is_missing=True,
            )
        ]
    if r.market:
        count = r.market.historical_analogs.sample_count if r.market.historical_analogs else 0
        chart = build_chart(
            kind,
            answer,
            points,
            market_structure=True,
            sample_size=count,
            alternative="历史相似性无法证明未来走势。",
        )
    else:
        chart = build_chart(kind, answer, points)
    charts = [chart]
    if r.peers and not r.verified_peers and not r.market:
        independent = []
        for doc in docs:
            key = doc.document_id + ":" + r.focus
            if key in r.evidence:
                independent.append(
                    build_chart("line_bar", doc.display_name + "独立披露", [point(r, key)])
                )
        charts = independent[:3] or charts
    if chart.residual_delta:
        r.gaps.append("调节表存在未解释残差, 需复核补充资料。")
    if r.evidence and not r.values:
        r.gaps.append("仅有背景线索。请启用官方披露或上传财报核验财务指标。")
    if not r.evidence:
        r.gaps.append("无可核验的授权证据, 请补充原表或检查资料范围及截止时间。")
    if r.evidence:
        r.methods.links[READ] = ["claim:" + k for k in r.evidence]
    if r.traces and "calc_financial_metric" in r.calls:
        r.methods.links[CASH] = list(r.traces)
    if r.verified_peers:
        r.methods.links[PEER] = [chart.chart_id]
    if "get_revision_chain" in r.calls and docs:
        r.methods.links[REVISION] = ["claim:" + k for k in r.evidence]
    if r.period_focus:
        r.methods.links[CASH] = ["claim:" + r.period_focus]
    ledger = r.methods.ledger(r.gaps)
    r.gaps = list(dict.fromkeys(r.gaps))
    for i, gap in enumerate(r.gaps):
        blocks.append(
            v.ReportClaimItemV3(
                schema_version="3.0", claim_id=f"gap:{i}", category="unknown", text=gap
            )
        )
    if not live and kind == "waterfall" and not r.peers:
        blocks.append(
            v.ReportClaimItemV3(
                schema_version="3.0",
                claim_id="hypothesis:coverage",
                category="hypothesis",
                text="待核验: 若全年合并净利润为正, 全年现金利润比将达到或超过 90%。",
                evidence_ids=[prefix + "cash", prefix + "profit"],
            )
        )
    cards = [
        v.HeadlineMetricCardV3(
            schema_version="3.0",
            metric_id=k,
            label=r.labels[k],
            value=r.values[k],
            unit=r.units[k],
            period=r.periods[k],
            evidence_ids=operands(r, k),
            calculation_id=k if k in r.traces else None,
            direction="unknown",
        )
        for k in keys
    ][:3]
    title = "、".join(s.display_name for s in r.request.subjects) or "资料核查"
    section = v.ReportSectionV3(
        schema_version="3.0",
        anchor="findings",
        title="核查结果",
        plain_blocks=blocks,
        professional_blocks=blocks,
    )
    return v.ReportVersionV3(
        schema_version="3.0",
        session_id=session_id,
        version=version,
        parent_report_version=version - 1 if version > 1 else None,
        title=title + "研究报告",
        subjects=r.request.subjects,
        scope=r.request.source_policy,
        as_of=r.now,
        model_mode="live_astra" if mode == "live_astra" else "offline_deterministic",
        model_id=model_id,
        data_authenticity="dev_only_unverified"
        if r.market
        or "XSHG:603986" in r.subjects
        or r.materials
        or r.finance_context
        or any(s.startswith(("XNAS:", "XNYS:")) for s in r.subjects)
        else "synthetic_demo",
        completeness_status="insufficient_evidence"
        if not r.evidence
        else "partial"
        if r.gaps
        else "full",
        summary_30s=v.Summary30sV3(
            schema_version="3.0",
            headline=live.headline if live and live.headline else title,
            core_answer=answer,
            metrics=cards,
            counter_evidence_or_gap=r.gaps[0] if r.gaps else "仅限所列报表和期间。",
            next_step="补充所缺资料后核查。" if r.gaps else "点击数据点核对原表。",
        ),
        charts_3m=charts,
        sections_full=live.sections(blocks) if live else [section],
        methods_ledger=ledger,
        calculations=list(r.traces.values()),
        quality_dimensions=dimensions(r)
        if live
        else []
        if r.narrow_focus
        else [
            v.QualityDimensionScoreV3(
                schema_version="3.0",
                dimension="调节残差绝对值",
                score=abs(chart.residual_delta).quantize(Decimal("0.0"))
                if chart.residual_delta is not None
                else None,
                unscored_reason=None if chart.residual_delta is not None else "缺少完整调节表",
            ),
            v.QualityDimensionScoreV3(
                schema_version="3.0",
                dimension="账龄风险",
                score=None,
                unscored_reason="缺少应收账款账龄明细。",
            ),
        ],
        gaps=r.gaps,
    )
