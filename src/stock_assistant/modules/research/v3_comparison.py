"""Compare published numbers by source semantics without fetching new evidence."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from stock_assistant.contracts import research_v3 as v
from stock_assistant.modules.research.v3_corpus import (
    DisclosureCellV3,
    SyntheticDisclosureV3,
    load_disclosures,
)
from stock_assistant.modules.research.v3_evidence import published_items, source_ids


@dataclass(frozen=True)
class _Source:
    doc: SyntheticDisclosureV3
    cell: DisclosureCellV3
    unit: str

    @property
    def identity(self) -> tuple[str, str, str, str]:
        return (
            self.doc.source_id,
            self.doc.company_id,
            self.doc.document_key,
            self.cell.evidence_id.partition(":")[2],
        )


@dataclass(frozen=True)
class _Metric:
    card: v.HeadlineMetricCardV3
    key: str
    refs: list[str]
    basis: dict[str, str]


def _references(report: v.ReportVersionV3) -> list[str]:
    refs = [ref for item in published_items(report) for ref in item.evidence_ids]
    refs.extend(t.calculation_id for t in report.calculations)
    return source_ids(report, refs)


def _sources(report: v.ReportVersionV3, refs: list[str]) -> dict[str, _Source]:
    # The catalogue supplies measurement metadata only for cells already cited
    # by this authorized version. Never substitute the latest revision.
    bound = set(refs)
    sources = {}
    for doc in load_disclosures():
        if max(doc.known_at, doc.disclosed_at) > report.as_of:
            continue
        unit = ""
        for page in doc.pages:
            unit = page.unit or unit
            for cell in page.cells:
                if cell.evidence_id in bound:
                    sources[cell.evidence_id] = _Source(doc, cell, unit)
    return sources


def _metric(
    report: v.ReportVersionV3, card: v.HeadlineMetricCardV3, sources: dict[str, _Source]
) -> _Metric:
    refs = source_ids(
        report, [*card.evidence_ids, *([card.calculation_id] if card.calculation_id else [])]
    )
    docs = {sources[ref].doc.document_id: sources[ref].doc for ref in refs if ref in sources}
    # Strip only a verified revision prefix. Labels and opaque material IDs are not keys.
    prefix, _, name = card.metric_id.partition(":")
    key = name if prefix in docs and name else card.metric_id
    subjects = {d.company_id for d in docs.values()} or {s.ref for s in report.subjects}
    scopes: set[str] = {d.scope for d in docs.values()}
    currencies: set[str] = {d.currency for d in docs.values()}
    trace = next((t for t in report.calculations if t.calculation_id == card.calculation_id), None)
    if trace:
        scopes.add(trace.scope)
    for token in ("CNY", "USD", "EUR", "HKD", "JPY", "人民币", "美元", "港元", "欧元", "日元"):
        if token in card.unit:
            currencies.add(token)
    basis = {
        "主体": "、".join(sorted(subjects)),
        "期间": card.period,
        "单位": card.unit,
        "币种": "、".join(sorted(currencies)),
        "财年截止日": "、".join(sorted({d.fiscal_year_end for d in docs.values()})),
        "报告期": "、".join(sorted({f"{d.period_start}至{d.period_end}" for d in docs.values()})),
        "合并范围": "、".join(sorted(scopes)),
        "覆盖范围": report.scope,
    }
    return _Metric(card, key, refs, basis)


def _metric_diffs(before: list[_Metric], after: list[_Metric]) -> list[v.VersionDiffItemV3]:
    items = []
    for new in after:
        matches = [m for m in before if m.key == new.key]
        same_subject = [m for m in matches if m.basis["主体"] == new.basis["主体"]]
        matches = same_subject or matches
        if not matches:
            continue
        compatible = [m for m in matches if m.basis == new.basis]
        matches = compatible or matches
        if len(matches) != 1:
            items.append(
                v.VersionDiffItemV3(
                    schema_version="3.0",
                    kind="incomparable",
                    description=new.card.label,
                    evidence_ids=new.refs,
                    incomparable_reason="同一指标对应多条记录, 无法唯一匹配原始口径。",
                )
            )
            continue
        old = matches[0]
        reasons = [
            f"{field}不同 ({value or '未注明'} → {new.basis[field] or '未注明'})"
            for field, value in old.basis.items()
            if value != new.basis[field]
        ]
        if reasons or old.card.value != new.card.value:
            items.append(
                v.VersionDiffItemV3(
                    schema_version="3.0",
                    kind="incomparable" if reasons else "metric",
                    description=new.card.label,
                    before=f"{old.card.value} {old.card.unit}",
                    after=f"{new.card.value} {new.card.unit}",
                    evidence_ids=list(dict.fromkeys(old.refs + new.refs)),
                    incomparable_reason="、".join(reasons) or None,
                )
            )
    return items


def _revision_diffs(
    before: dict[str, _Source], after: dict[str, _Source]
) -> list[v.VersionDiffItemV3]:
    # Reports can cite both the original and its correction. Compare the highest
    # cited revision for each document-local field independently.
    old = {s.identity: s for s in sorted(before.values(), key=lambda s: s.doc.revision_no)}
    new = {s.identity: s for s in sorted(after.values(), key=lambda s: s.doc.revision_no)}
    revisions: dict[tuple[str, str], list[tuple[_Source, _Source]]] = defaultdict(list)
    for key, current in new.items():
        prior = old.get(key)
        if prior and current.doc.revision_no != prior.doc.revision_no:
            revisions[(prior.doc.document_id, current.doc.document_id)].append((prior, current))
    items = []
    for group in revisions.values():
        changed = [(a, b) for a, b in group if a.cell.value != b.cell.value]
        if not changed:
            a, b = group[0]
            items.append(
                v.VersionDiffItemV3(
                    schema_version="3.0",
                    kind="corrected_evidence",
                    description=f"{b.doc.display_name}披露版本变化, 所引数值未变",
                    before=a.doc.document_id,
                    after=b.doc.document_id,
                    evidence_ids=[a.cell.evidence_id, b.cell.evidence_id],
                )
            )
        # A primary statement and its reconciliation table can repeat the same
        # correction. Keep one display row and both pairs of source pointers.
        grouped: dict[tuple[str, str, str], list[str]] = defaultdict(list)
        for a, b in changed:
            correction_key = (
                f"{b.doc.display_name} {b.cell.period} {b.cell.label} 更正",
                f"{a.cell.value} {a.unit}",
                f"{b.cell.value} {b.unit}",
            )
            grouped[correction_key].extend((a.cell.evidence_id, b.cell.evidence_id))
        for (description, previous, current_value), refs in grouped.items():
            items.append(
                v.VersionDiffItemV3(
                    schema_version="3.0",
                    kind="corrected_evidence",
                    description=description,
                    before=previous,
                    after=current_value,
                    evidence_ids=refs,
                )
            )
    return items


def compare_versions(
    base: v.ReportVersionV3, target: v.ReportVersionV3
) -> v.ReportVersionComparisonV3:
    """Diff two independently authorized projections, retaining both source identities."""
    old_refs, new_refs = _references(base), _references(target)
    old, new = _sources(base, old_refs), _sources(target, new_refs)
    prior_keys = {s.identity for s in old.values()}
    added = [
        ref
        for ref in new_refs
        if ref not in old_refs and (ref not in new or new[ref].identity not in prior_keys)
    ]
    items = _revision_diffs(old, new)
    if added:
        items.append(
            v.VersionDiffItemV3(
                schema_version="3.0",
                kind="added_evidence",
                description="新增证据",
                evidence_ids=added,
            )
        )
    items.extend(
        _metric_diffs(
            [_metric(base, c, old) for c in base.summary_30s.metrics],
            [_metric(target, c, new) for c in target.summary_30s.metrics],
        )
    )
    if base.summary_30s.core_answer != target.summary_30s.core_answer:
        items.append(
            v.VersionDiffItemV3(
                schema_version="3.0",
                kind="judgment",
                description="核心结论",
                before=base.summary_30s.core_answer,
                after=target.summary_30s.core_answer,
                evidence_ids=new_refs,
            )
        )
    previous = {
        c.claim_id: c
        for section in base.sections_full
        for c in section.plain_blocks
        if c.category in {"inference", "hypothesis"}
    }
    gaps = dict.fromkeys(target.gaps)
    for section in target.sections_full:
        for claim in section.plain_blocks:
            if claim.category == "unknown":
                gaps[claim.text] = None
            if claim.category not in {"inference", "hypothesis"}:
                continue
            prior = previous.get(claim.claim_id)
            if not prior or prior.text != claim.text:
                items.append(
                    v.VersionDiffItemV3(
                        schema_version="3.0",
                        kind="judgment",
                        description=section.title,
                        before=prior.text if prior else None,
                        after=claim.text,
                        evidence_ids=source_ids(target, claim.evidence_ids),
                    )
                )
    items.extend(
        v.VersionDiffItemV3(
            schema_version="3.0", kind="unresolved", description=gap, evidence_ids=[]
        )
        for gap in gaps
    )
    return v.ReportVersionComparisonV3(
        schema_version="3.0", base=base.version, target=target.version, items=items
    )
