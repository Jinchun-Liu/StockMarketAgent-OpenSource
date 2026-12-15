import type { NetChange } from "./Charts";
import type { Schema } from "./shared";

type Report = Schema["ReportVersionV3"];
type Claim = Schema["ReportClaimItemV3"];

export type Selection = {
  ref: Schema["SelectionRefV3"];
  label: string;
  evidence_ids?: string[];
  calculation_id?: string | null;
};

function claimSelection(claim: Claim): Selection {
  return { ...claim, label: claim.text, ref: { schema_version: "3.0", claim_id: claim.claim_id } };
}

export function summarySelection(report: Report, selected: string): Selection | undefined {
  const matches = report.sections_full.flatMap((section) =>
    [...section.plain_blocks, ...section.professional_blocks].filter(
      (c) => c.text.trim() === selected.trim(),
    ),
  );
  const claim = matches[0];
  return claim && matches.every((c) => c.claim_id === claim.claim_id) ? claimSelection(claim) : undefined;
}

// Compare published decimal strings without rounding large amounts through Number.
function decimal(value?: string | null) {
  return value
    ?.replace(/^\+/, "")
    .replace(/(\.\d*?)0+$/, "$1")
    .replace(/\.$/, "")
    .replace(/^-0$/, "0");
}

export function changeBinding(report: Report, change: NetChange) {
  const { start, end, value, unit } = change;
  const traces = report.calculations.filter(
    (t) =>
      t.operator === "subtract" &&
      t.unit === unit &&
      decimal(t.operands[0]) === decimal(end.value) &&
      decimal(t.operands[1]) === decimal(start.value) &&
      (t.result == null || decimal(t.result) === decimal(value)) &&
      [end, start].every((point, i) => {
        const id = t.operand_evidence_ids[i];
        return id && (id === point.calculation_id || point.evidence_ids?.includes(id));
      }),
  );
  const trace = traces.length === 1 ? traces[0] : undefined;
  const refs = new Set(change.evidence_ids);
  const cards = report.summary_30s.metrics.filter(
    (m) =>
      m.unit === unit &&
      decimal(m.value) === decimal(value) &&
      (trace
        ? m.calculation_id === trace.calculation_id
        : !m.calculation_id &&
          (m.evidence_ids?.length ?? 0) >= 2 &&
          refs.size >= 2 &&
          m.evidence_ids?.every((id) => refs.has(id)) &&
          [...refs].every((id) => m.evidence_ids?.includes(id))),
  );
  const metric = cards.length === 1 ? cards[0] : undefined;
  const claim =
    trace &&
    report.sections_full
      .flatMap((section) => section.plain_blocks)
      .find((c) => c.calculation_id === trace.calculation_id);
  const selection: Selection | undefined = metric
    ? { ...metric, ref: { schema_version: "3.0", metric_id: metric.metric_id } }
    : claim
      ? claimSelection(claim)
      : undefined;
  return {
    selection,
    trace,
    localFormula: trace ? undefined : `净变化 · ${end.value} − ${start.value} = ${value} ${unit}`,
  };
}
