import { useFinance } from "./FinanceContext";
import { Citations, ClaimText, formatDisplayNumber, SEC_FORM } from "./MemoClaim";
import { citationUrl } from "./Provenance";
import type { AnalysisSourceV3, Report } from "./financeTypes";

const dimensions = [
  ["bull_drivers", "多头驱动", /看多|多头/],
  ["bear_risks", "空头反证", /看空|空头/],
  ["financial_quality", "财务质量", /财务质量|盈利质量/],
  ["valuation_boundary", "估值边界", /估值/],
  ["catalysts", "跟踪催化", /催化/],
] as const;

const quadrantLabels: Record<string, string> = {
  historical_cycles: "历史周期",
  recent_earnings_guidance: "业绩指引",
  ecosystem_capex_competition: "产业链竞争",
  bear_thesis_macro_policy: "风险与监管",
};

export function cleanTimelineText(raw: string): string {
  let text = raw.replace(/^【([a-z_+]+)】\s*/i, (_, key: string) => {
    const parts = key.toLowerCase().split("+").map(k => quadrantLabels[k] ?? k);
    return parts.join(" / ") + " · ";
  });
  text = text.replace(/\(\s*\[[^\]]*\]\([^)]*\)?\s*\)?/g, " ");
  text = text.replace(/\[([^\]]+)\]\([^)]*\)?/g, "$1");
  text = text.replace(/https?:\/\/\S+/g, " ");
  text = text.replace(/\|(?:\s*:?-{2,}:?\s*\|)+/g, " ");
  text = text.replace(/(?:^|\s)#{1,6}\s*/g, " ");
  text = text.replace(/\*{1,3}([^*]+)\*{1,3}/g, "$1");
  text = text.replace(/\s*\|+\s*/g, " · ");
  text = text.replace(/(?:\s*·\s*){2,}/g, " · ");
  text = text.replace(/\s+/g, " ").trim();
  return text.replace(/[\s([·-]+$/g, "").trim();
}

export function MemoComparison({report, professional}: {report: Report; professional: boolean}) {
  const rows = dimensions.flatMap(([anchor, label, heading]) => {
    const section = report.sections_full.find(s => s.anchor === anchor || heading.test(s.title));
    if (!section) return [];
    const claims = professional ? section.professional_blocks : section.plain_blocks;
    return claims.filter(c => c.evidence_ids?.length && c.category !== "unknown").map(claim => ({label, claim}));
  });
  if (!rows.length) return null;
  return <div className="memo-compare">
    <table>
      <caption>短期博弈 vs 长期价值 · 多空驱动与关键指标对照</caption>
      <thead><tr><th scope="col">维度</th><th scope="col">报告判断与依据</th>
        <th scope="col">核验数值</th><th scope="col">来源</th></tr></thead>
      <tbody>{rows.map(({label, claim}) => <tr key={label + claim.claim_id}>
        <th scope="row">{label}</th>
        <td><ClaimText text={claim.text}/></td>
        <td>{claim.bound_numbers?.map(v => formatDisplayNumber(v)).join(" · ") || "—"}</td>
        <td><Citations ids={claim.evidence_ids ?? []}/></td>
      </tr>)}</tbody>
    </table>
  </div>;
}

function milestones(sources: AnalysisSourceV3[]) {
  const groups = new Map<string, {date: string; badge: string; title: string; url: string | null; ids: string[]}>();
  for (const source of sources) {
    const web = source.kind === "governed_web";
    if (!web && source.kind !== "official_filing") continue;
    const date = (source.disclosed_at ?? source.known_at).slice(0,10);
    const url = citationUrl(source.url);
    const form = SEC_FORM.exec(source.title + " " + source.locator)?.[0].toUpperCase();
    if (!web && !form) continue;
    const badge = web ? (url ? new URL(url).hostname : source.source_id) : "SEC · " + form;
    const displayTitle = web ? cleanTimelineText(source.title) : source.title;
    const key = JSON.stringify([date, badge, url?.split("#")[0], displayTitle]);
    const item = groups.get(key) ?? {date, badge, title: displayTitle, url, ids:[]};
    item.ids.push(source.evidence_id);
    groups.set(key, item);
  }
  return [...groups.values()].sort((a,b) => b.date.localeCompare(a.date));
}

export function MemoTimeline() {
  const finance = useFinance();
  const items = milestones(finance?.sources ?? []);
  if (!items.length) return null;
  return <section className="rr-reader-column memo-timeline" aria-label="历史披露与多维情报">
    <h2>历史披露与多维情报时间轴</h2>
    <ol>{items.map(({date, badge, title, url, ids}) => <li key={ids[0]}>
      <time dateTime={date}>{date}</time>
      <span>{badge}</span>
      <button type="button" onClick={() => finance?.openSource(ids)}>{title}</button>
      {url && <a href={url} target="_blank" rel="noopener noreferrer" aria-label={"打开原文 · " + title}>原文 ↗</a>}
    </li>)}</ol>
  </section>;
}
