import type { Schema } from "./shared";

type Report = Schema["ReportVersionV3"];
type Metric = Schema["HeadlineMetricCardV3"];
type Trace = Schema["CalculationTraceV3"];
type Point = Schema["ChartDataPointV3"];
export type ChangeRow = Omit<Schema["VersionDiffItemV3"], "schema_version" | "evidence_ids"> & {
  evidence_ids?: string[];
  original_ids?: string[];
};

// Synthetic disclosures prefix stable field names with a revision, e.g. yc26r1:cash.
function identity(id: string) {
  return id.replace(/^(claim:)?([\w-]+?)r\d+:/, "$1$2:");
}

function unique<T>(items: T[], id: (item: T) => string, key: string) {
  const exact = items.filter((x) => id(x) === key);
  const matches = exact.length ? exact : items.filter((x) => identity(id(x)) === identity(key));
  return matches.length === 1 ? matches[0] : undefined;
}

function trace(report: Report, item: Metric | Point) {
  return report.calculations.find((t) => t.calculation_id === item.calculation_id);
}

function evidence(item: Metric | Point, calculation?: Trace) {
  return item.evidence_ids?.length ? item.evidence_ids : (calculation?.operand_evidence_ids ?? []);
}

function format(value: string | null, unit: string) {
  return value == null ? "缺失" : `${value}${unit}`;
}

function subjects(report: Report) {
  return report.subjects
    .map((s) => s.kind + "/" + s.ref)
    .sort()
    .join(",");
}

function comparability(a: Metric | Point, b: Metric | Point, oldTrace?: Trace, newTrace?: Trace) {
  const reasons: string[] = [];
  if (a.period !== b.period) reasons.push(`期间不同（${a.period} / ${b.period}）`);
  if (a.unit !== b.unit) reasons.push(`单位或币种不同（${a.unit} / ${b.unit}）`);
  if (oldTrace?.scope !== newTrace?.scope) reasons.push("计算口径不同或缺失");
  if (
    oldTrace &&
    newTrace &&
    (oldTrace.period !== newTrace.period ||
      oldTrace.unit !== newTrace.unit ||
      oldTrace.operator !== newTrace.operator)
  )
    reasons.push("计算期间、单位或算法不同");
  if ("incomparable_reason" in a && a.incomparable_reason) reasons.push(a.incomparable_reason);
  if ("incomparable_reason" in b && b.incomparable_reason) reasons.push(b.incomparable_reason);
  return reasons;
}

export function compareReports(original: Report, revised: Report): ChangeRow[] {
  const result: ChangeRow[] = [];
  const common: string[] = [];
  if (subjects(original) !== subjects(revised)) common.push("研究对象不同");
  if (original.scope !== revised.scope) common.push(`研究口径不同（${original.scope} / ${revised.scope}）`);
  if (original.data_authenticity !== revised.data_authenticity) common.push("资料性质不同");
  const seen = new Set<string>();
  const corrected = new Set<string>();

  function compare(a: Metric | Point | undefined, b: Metric | Point) {
    const right = trace(revised, b);
    const ids = evidence(b, right);
    const description = b.label;
    const after = format(b.value, b.unit);
    if (!a) {
      result.push({ kind: "added_evidence", description, after, evidence_ids: ids });
      return;
    }
    const left = trace(original, a);
    const before = format(a.value, a.unit);
    const original_ids = evidence(a, left);
    const row = { description, before, after, original_ids, evidence_ids: ids };
    const reasons = [...common, ...comparability(a, b, left, right)];
    if (reasons.length) {
      result.push({ ...row, kind: "incomparable", incomparable_reason: reasons.join("、") });
      return;
    }
    if (before !== after) {
      result.push({ ...row, kind: "metric" });
    }
    // Corrected operands belong to their own disclosures. Never label a computed delta
    // as the raw cell, or match operands by position across unrelated calculations.
    if (
      left &&
      right &&
      left.operator === right.operator &&
      left.unit === right.unit &&
      left.period === right.period &&
      ["subtract", "sum", "add"].includes(left.operator)
    ) {
      right.operand_evidence_ids.forEach((id, index) => {
        const previous = unique(left.operand_evidence_ids, (x) => x, id);
        if (!previous || previous === id || corrected.has(id)) return;
        const oldValue = left.operands[left.operand_evidence_ids.indexOf(previous)];
        const newValue = right.operands[index];
        if (oldValue == null || newValue == null || oldValue === newValue) return;
        corrected.add(id);
        result.push({
          kind: "corrected_evidence",
          description: description + " · 原表",
          before: format(oldValue, left.unit),
          after: format(newValue, right.unit),
          original_ids: [previous],
          evidence_ids: [id],
        });
      });
    }
    if ("is_corrected" in b && b.is_corrected && !right && before !== after && ids.length) {
      result.push({ ...row, kind: "corrected_evidence" });
      ids.forEach((id) => corrected.add(id));
    }
  }

  for (const metric of revised.summary_30s.metrics) {
    const previous = unique(original.summary_30s.metrics, (m) => m.metric_id, metric.metric_id);
    compare(previous, metric);
    seen.add(metric.metric_id);
  }
  for (const chart of revised.charts_3m) {
    const priorChart = unique(original.charts_3m, (c) => c.chart_id, chart.chart_id);
    // The server fingerprints a chart's title and all its points. A correction
    // changes that fingerprint, so match a unique point within its chart kind.
    const candidates =
      priorChart?.points ??
      original.charts_3m.filter((other) => other.kind === chart.kind).flatMap((other) => other.points);
    for (const item of chart.points) {
      if (seen.has(item.chart_point_id)) continue;
      compare(
        unique(candidates, (p) => p.chart_point_id, item.chart_point_id),
        item,
      );
    }
  }
  const beforeClaims = original.sections_full.flatMap((s) => s.plain_blocks);
  for (const claim of revised.sections_full.flatMap((s) => s.plain_blocks)) {
    const prior = unique(beforeClaims, (c) => c.claim_id, claim.claim_id);
    if (prior?.text === claim.text) continue;
    const refs = { original_ids: prior?.evidence_ids ?? [], evidence_ids: claim.evidence_ids ?? [] };
    if (claim.category === "inference" || claim.category === "hypothesis") {
      result.push({
        kind: "judgment",
        description: "结论",
        before: prior?.text ?? null,
        after: claim.text,
        ...refs,
      });
    } else if (
      claim.category === "fact" &&
      prior?.category === "fact" &&
      !common.length &&
      refs.evidence_ids.some(
        (id) =>
          !corrected.has(id) && refs.original_ids.some((old) => old !== id && identity(old) === identity(id)),
      ) &&
      claim.bound_numbers?.join() !== prior.bound_numbers?.join()
    ) {
      result.push({
        kind: "corrected_evidence",
        description: "披露修订",
        before: prior.text,
        after: claim.text,
        ...refs,
      });
    }
  }
  if (original.summary_30s.core_answer !== revised.summary_30s.core_answer) {
    result.push({
      kind: "judgment",
      description: "摘要",
      before: original.summary_30s.core_answer,
      after: revised.summary_30s.core_answer,
    });
  }
  for (const gap of revised.gaps ?? []) {
    result.push({
      kind: "unresolved",
      description: gap,
      before: original.gaps?.includes(gap) ? gap : null,
      after: gap,
    });
  }
  return result;
}

// Some servers only emit label-based numeric differences. Reconcile these
// with the authorized versions, retaining server-only judgments and gaps.
export function reconcileComparison(original: Report, revised: Report, published: ChangeRow[]) {
  const checked = compareReports(original, revised);
  const incompatible = new Set(
    [...published, ...checked].filter((row) => row.kind === "incomparable").map((row) => row.description),
  );
  const rows = published.filter((row) => row.kind !== "metric" || !incompatible.has(row.description));
  for (const row of checked) {
    if (row.kind !== "incomparable" && row.kind !== "corrected_evidence" && row.kind !== "metric") continue;
    if (row.kind === "metric" && incompatible.has(row.description)) continue;
    if (
      row.kind === "corrected_evidence" &&
      row.evidence_ids?.length &&
      rows.some(
        (existing) =>
          existing.kind === "corrected_evidence" &&
          row.evidence_ids!.every((id) => existing.evidence_ids?.includes(id)),
      )
    )
      continue;
    if (
      rows.some(
        (existing) =>
          existing.kind === row.kind &&
          existing.description === row.description &&
          (row.kind !== "corrected_evidence" ||
            (existing.before === row.before && existing.after === row.after)),
      )
    )
      continue;
    rows.push(row);
  }
  return rows;
}
