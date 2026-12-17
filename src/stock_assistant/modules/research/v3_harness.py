"""Research orchestration. The replay and live planners share one audited runtime."""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID

from stock_assistant.contracts import research_v3 as v
from stock_assistant.contracts.finance_v3 import PriceBarV3
from stock_assistant.modules.research.finance_math import Fact
from stock_assistant.modules.research.v3_catalog import methods as method_catalog
from stock_assistant.modules.research.v3_evidence import validate_bindings
from stock_assistant.modules.research.v3_harness_finance import attach_finance
from stock_assistant.modules.research.v3_harness_methods import CASH, REVISION
from stock_assistant.modules.research.v3_harness_report import publish
from stock_assistant.modules.research.v3_harness_runtime import (
    DERIVED,
    GAP,
    SCHEMAS,
    STOCK_GAP,
    After,
    Before,
    Call,
    MarketReader,
    Materials,
    ReportDraft,
    Runtime,
)
from stock_assistant.modules.research.v3_lessons import apply_lessons

__all__ = [
    "HarnessResult",
    "OfflineDeterministicResponsesAdapter",
    "method_catalog",
    "run_research",
]


class Planner(Protocol):
    model_mode: str
    model_id: str

    async def run(self, runtime: Runtime) -> ReportDraft | None: ...


@dataclass
class HarnessResult:
    report: v.ReportVersionV3
    evidence: dict[str, v.EvidenceDrilldownV3]
    calls: list[str]
    checkpoint: dict[str, Any]


class OfflineDeterministicResponsesAdapter:
    model_id = "offline-deterministic-v3"
    model_mode = "offline_deterministic"

    def __init__(self, strategy: str = "dynamic") -> None:
        self.strategy = strategy

    async def run(self, runtime: Runtime) -> ReportDraft | None:
        async def call(name: str, **kwargs: str) -> dict[str, Any]:
            if not runtime.allowed(name):
                runtime.gaps.append(f"受授权或方法限制, 无法执行 {name}。")
                return {}
            return await runtime.invoke(
                Call(name=name, arguments=json.dumps(kwargs), call_id=str(len(runtime.calls)))
            )

        request = runtime.request
        q = runtime.q
        if request.material_refs and request.source_policy != "official_disclosures_only":
            await call("read_material")
        if request.source_policy == "attachments_only" or runtime.finance_context:
            return None
        if not runtime.subjects:
            runtime.gaps.append("当前范围内缺少可核验的行业或宏观资料, 请补充授权材料。")
            return None
        if runtime.market_requested and (not runtime.narrow_focus or runtime.focus == "market"):
            for subject in runtime.subjects:
                await call("get_market_snapshot", subject=subject)
            if not runtime.market and not runtime.gaps:
                runtime.gaps.append("未取得市场结构快照。")
            return None
        if (
            not runtime.peers
            and re.search(
                r"单季|环比|滚动四季|TTM|上季度|本季度|期间指标|累计金额|[0-9]{4}(?:Q[1-4]|H1|FY)",
                q,
                re.I,
            )
            and runtime.focus in {"cash", "profit"}
        ):
            matched = re.search(r"[0-9]{4}(?:Q[1-4]|H1|FY)", q, re.I)
            period = matched.group().upper() if matched else "latest"
            if "上季度" in q or "本季度" in q:
                from stock_assistant.modules.research.v3_tools import resolve_input

                period = next(
                    h.resolved_period
                    for h in resolve_input(q, runtime.now).hints
                    if h.original_text in ("上季度", "本季度") and h.resolved_period
                )
            window = (
                "ttm"
                if re.search("TTM|滚动四季", q, re.I)
                else "qoq"
                if "环比" in q
                else "single"
                if re.search("单季|上季度|本季度", q)
                else "yoy"
                if "同比" in q
                else "cumulative"
            )
            await call(
                "get_period_metric",
                subject=runtime.subjects[0],
                metric=runtime.focus,
                period=period,
                window=window,
            )
            return None
        if runtime.narrow_focus:
            # A redirected task reads only the requested statement rows. Explicit
            # exclusions also apply to fixed plans and template-required methods.
            for subject in runtime.subjects:
                doc = runtime.direct(subject)
                if not doc:
                    continue
                for table in sorted(runtime.directive.tables):
                    await call(
                        "read_evidence_table",
                        subject=subject,
                        document_id=doc.document_id,
                        table=table,
                    )
                if runtime.breakdown_only and runtime.directive.tables:
                    await call("check_breakdown", subject=subject, document_id=doc.document_id)
            if runtime.inventory_only:
                runtime.gaps.append("国内存货地区拆分未披露, 仅有合并口径存货变动。")
            if "bills" in runtime.directive.active_requested_topics and not runtime.breakdown_only:
                runtime.gaps.append("缺少单独的票据结算明细。")
            if not runtime.values:
                runtime.gaps.append("所选范围内缺少可核验的对应科目。")
            return None
        simple = bool(re.search("哪页|哪一页|定位|原文|哪张表|哪一列|原始金额|多少|本期列|页码", q))
        complex_request = bool(
            re.search(
                "同比|现金利润比|利润比|归因|下降|为什么|更正|高出|超过|差额|背离|变动原因|冲抵|抵消|差多少|变到|涨|票据|分开|改查|覆盖率|百分之|复算|还原|复原|回款|拖欠|单季|修订",
                q,
            )
        )
        if (
            simple
            and not complex_request
            and not runtime.peers
            and self.strategy == "dynamic"
            and not runtime.methods.required
            and "本期列" not in q
            and "调节表" not in q
        ):
            subject = runtime.subjects[0]
            doc = runtime.direct(subject)
            if doc:
                await call(
                    "read_evidence_table",
                    subject=subject,
                    document_id=doc.document_id,
                    table={"profit": "income", "cash": "cash_flow"}.get(runtime.focus, "bridge"),
                )
            return None

        hits = await asyncio.gather(
            *(call("search_disclosures", subject=sub) for sub in runtime.subjects)
        )
        for subject, hit in zip(runtime.subjects, hits, strict=True):
            candidates = [runtime.docs[x["id"]] for x in hit.get("documents", [])]
            if not candidates:
                runtime.gaps.append("所问公司或期间未获授权, 或截点前尚无可用披露。")
                continue
            latest = max(candidates, key=lambda d: (d.period_end, d.known_at))
            selected = [latest.document_id]
            if ("百分点" in q or "两年" in q) and not runtime.peers:
                selected.extend(
                    d.document_id for d in candidates if d.period_end < latest.period_end
                )
            if runtime.revision or REVISION in runtime.methods.required or self.strategy == "fixed":
                chain = await call(
                    "get_revision_chain", subject=subject, document_id=latest.document_id
                )
                selected.extend(chain.get("revisions", []))
            for doc_id in dict.fromkeys(selected):
                doc = runtime.docs[doc_id]
                for table in dict.fromkeys(p.table_id for p in doc.pages):
                    if self.strategy == "dynamic" and runtime.peers:
                        requested = {"profit": "income", "cash": "cash_flow"}.get(
                            runtime.focus, "bridge"
                        )
                        if table != requested and not re.search("覆盖率|之比", q):
                            continue
                        if table == "bridge" and re.search("覆盖率|之比", q):
                            continue
                    await call(
                        "read_evidence_table", subject=subject, document_id=doc_id, table=table
                    )
            if (
                (
                    complex_request
                    or self.strategy == "fixed"
                    or CASH in runtime.methods.required
                    or re.search("应收|库存|拖累|走弱|现金流|背离", q)
                )
                and not runtime.inventory_only
                and latest.period.endswith("Q3")
                and CASH in runtime.methods.allowed
            ):
                await call("check_breakdown", subject=subject, document_id=latest.document_id)
        if runtime.values:
            if CASH in runtime.methods.allowed and not runtime.peers:
                await call("calc_financial_metric")
            if runtime.peers:
                await call("compare_peers")
        if "应付" in q:
            runtime.gaps.append("实际付款账期与信用账期变化未知。")
        if "其他调整" in q and "本期列" not in q:
            runtime.gaps.append("其他调整内部各分项构成未披露。")
        if re.search("存货|滞销|库存|积压", q):
            runtime.gaps.append(STOCK_GAP)
        if re.search("拖欠|逾期|票据", q):
            runtime.gaps.append(GAP)
        for pattern, reason in (
            ("只授权|只允许", "所问对象或期间未授权, 不能推断其利润。"),
            ("单季", "缺少上半年累计经营现金流, 单季金额未知。"),
            ("营业净利率", "缺少营业收入这一分母。"),
            ("第四季度", "第四季度实际回款尚不可知。"),
            ("三季报.*全年", "全年两项数值均尚不可知, 请补充年报。"),
            ("国内(?:库存|存货)", "国内存货地区拆分未披露, 仅有合并口径存货变动。"),
        ):
            if re.search(pattern, q):
                runtime.gaps.append(reason)
        return None


async def _restore(runtime: Runtime, checkpoint: dict[str, Any]) -> None:
    """Replay references under current grants. JSONB objects have no stable iteration order."""
    if checkpoint.get("as_of") != runtime.now.isoformat():
        return
    if checkpoint.get("scope_id") not in (None, runtime.scope_id):
        return
    if runtime.narrow_focus and checkpoint.get("directive") != runtime.directive.checkpoint():
        return
    manifest = checkpoint.get("tool_manifest")
    if not isinstance(manifest, list):
        # Pre-manifest checkpoints may only be used for the original directive.
        if (
            checkpoint.get("instruction")
            or runtime.narrow_focus
            or "\n" in runtime.request.question
        ):
            return
        manifest = []
        for key in checkpoint.get("tool_results", {}):
            name, _, body = key.partition(":")
            manifest.append({"name": name, "arguments": body, "seq": len(manifest) + 1})

    def order(item: dict[str, Any]) -> tuple[int, int]:
        name = item["name"]
        # Discovery first, then revision chains, tables and snapshots. Recompute
        # derived results last even when migrating a legacy unordered checkpoint.
        phase = (
            3
            if name in DERIVED
            else {"search_disclosures": 0, "get_revision_chain": 1}.get(name, 2)
        )
        return phase, item["seq"]

    after = runtime.after
    runtime.after = None
    try:
        for item in sorted(manifest, key=order):
            name = item["name"]
            if name in DERIVED and any(
                ref not in runtime.evidence or runtime.evidence[ref].document_version != revision
                for ref, revision in item.get("input_revisions", {}).items()
            ):
                continue
            if name not in SCHEMAS or not runtime.allowed(name):
                continue
            try:
                await runtime.invoke(Call(name=name, arguments=item["arguments"], call_id="replay"))
            except (PermissionError, ValueError, KeyError):
                continue
    finally:
        runtime.after = after


async def run_research(
    request: v.ResearchRequestCreateV3,
    permissions: v.V3PermissionSet,
    *,
    session_id: UUID,
    version: int = 1,
    materials: Materials | None = None,
    checkpoint: dict[str, Any] | None = None,
    before: Before | None = None,
    after: After | None = None,
    adapter: Planner | None = None,
    finish: bool = False,
    lessons: tuple[str, ...] = (),
    strategy: str = "dynamic",
    market_reader: MarketReader | None = None,
    finance_evidence: list[v.EvidenceDrilldownV3] | None = None,
    finance_bars: list[PriceBarV3] | None = None,
    finance_facts: list[Fact] | None = None,
    finance_gaps: list[str] | None = None,
) -> HarnessResult:
    runtime = Runtime(
        request, permissions, materials or [], before, after, checkpoint, lessons, market_reader
    )
    planner = adapter or OfflineDeterministicResponsesAdapter(strategy)
    draft = None
    await runtime.refresh()
    if finance_evidence or finance_bars:
        attach_finance(runtime, finance_evidence or [], bars=finance_bars, facts=finance_facts)
    runtime.gaps.extend(finance_gaps or [])
    if checkpoint:
        await _restore(runtime, checkpoint)
    try:
        if finish:
            runtime.gaps.append("按要求仅交付当前已核验材料。")
        else:
            draft = await planner.run(runtime)
    except (PermissionError, ValueError, KeyError) as error:
        runtime.gaps.append("未能完成全部核验, 已停止新增调用。" + type(error).__name__)
    except RuntimeError as error:
        if type(error).__name__ != "ProviderFailure":
            raise
        runtime.gaps.append("模型调用未完成, 保留本地核验结果。" + str(error))
    await runtime.refresh()
    if not runtime.in_scope() or any(not runtime.allowed(name) for name in runtime.calls):
        runtime = Runtime(request, runtime.permissions, [], before, after, None, ())
        runtime.gaps.append("研究授权已收缩, 原工具结果不可用。")
        draft = None
    if not runtime.permissions.allow_raw_disclosure_text:
        for key, item in runtime.evidence.items():
            runtime.evidence[key] = item.model_copy(
                update={
                    "redacted": True,
                    "excerpt": None,
                    "table_preview": None,
                    "redaction_reason": "原文展示权限已关闭",
                }
            )
    # An aggregate balance cannot establish customer delinquency or obsolete stock.
    for topic, assertion, gap in (
        ("receivables", "拖欠|逾期", GAP),
        ("inventory", "滞销|积压", STOCK_GAP),
    ):
        if (
            re.search(assertion, runtime.q)
            and topic in runtime.directive.active_requested_topics
            and gap not in runtime.gaps
        ):
            runtime.gaps.append(gap)
    report = publish(runtime, session_id, version, planner.model_id, planner.model_mode, draft)
    if "history-hypotheses" in runtime.permissions.enabled_plugin_ids:
        apply_lessons(report, runtime.lessons, runtime.breakdowns, runtime.q)
    validate_bindings(report, runtime.evidence.keys())
    return HarnessResult(report, runtime.evidence, runtime.calls, runtime.state())
