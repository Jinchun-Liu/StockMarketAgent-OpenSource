import { BookmarkPlus } from "lucide-react";
import { useFinance } from "./FinanceContext";
import type { AnalysisSourceV3 } from "./financeTypes";
import type { Schema } from "./shared";

type Claim = Schema["ReportClaimItemV3"];
const categories = {
  fact: "事实", calculation: "精确复算", inference: "推断 · 有据推演",
  hypothesis: "待核验假设", unknown: "信息缺口",
};

const quantity = /(\d{4}-\d{2}-\d{2}|[+−-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[ \u00a0]*(?:[%％]|个百分点|倍|(?:万亿|千亿|百亿|亿|百万|万|千)?(?:美元|人民币|港元|元|股|USD|CNY)))?)/g;

export function Quantities({ text }: { text: string }) {
  if (!text) return null;
  return text.split(quantity).map((part, index) =>
    index % 2 ? <span key={index} className="rr-number">{part}</span> : part);
}

export function ClaimText({ text }: { text: string }) {
  const lead = /^(?:【([^】\n]+)】[：:]?|\*\*([^*\n]+)\*\*[：:]?|([^，。！？；：\n]{1,18})：)\s*/u.exec(text);
  if (!lead) return <Quantities text={text} />;
  return <><strong>{lead[1] ?? lead[2] ?? lead[3]}</strong>　<Quantities text={text.slice(lead[0].length)} /></>;
}

export const SEC_FORM = /\b(?:10-[KQ]|20-F|6-K|8-K|40-F)(?:\/A)?\b/i;

function reference(source: AnalysisSourceV3) {
  const { kind, title, url, source_id, disclosed_at, locator } = source;
  if (kind === "governed_web") {
    const host = url && URL.canParse(url) ? new URL(url).hostname.replace(/^www\./, "") : "";
    return { key: [kind, host || source_id, host ? "" : title], label: "Web · " + (host || source_id), name: "Web" };
  }
  if (kind === "official_filing") {
    const form = SEC_FORM.exec(title + " " + locator)?.[0].toUpperCase() ?? "申报";
    // A single SEC landing page may link to filings from multiple periods.
    return {
      key: [kind, url?.split("#")[0], title, disclosed_at?.slice(0, 10), form],
      label: form, name: "SEC " + form,
    };
  }
  if (kind === "market_data") {
    return { key: [kind, source_id, title], label: title, name: "行情" };
  }
  return { key: [kind, source_id, title, url, disclosed_at], label: title, name: title };
}

type Group = { ids: string[]; label: string; name: string; title: string; published: boolean };

function groupsFor(ids: string[], sources: AnalysisSourceV3[]) {
  const groups = new Map<string, Group>();
  for (const id of new Set(ids)) {
    const source = sources.find(s => s.evidence_id === id);
    const ref = source ? reference(source) : { key: [id], label: id, name: "" };
    const key = JSON.stringify(ref.key);
    const group = groups.get(key);
    if (group) group.ids.push(id);
    else groups.set(key, { ids: [id], label: ref.label, name: ref.name, title: source?.title ?? id, published: !!source });
  }
  return [...groups.values()];
}

type Inspect = (anchor: HTMLButtonElement, id?: string) => void;

export function Citations({ ids, inspect }: { ids: string[]; inspect?: Inspect }) {
  const finance = useFinance();
  return groupsFor(ids, finance?.sources ?? []).map(group => {
    const first = group.ids[0];
    if (!first) return null;
    const count = group.ids.length;
    const label = count === 1 ? group.label : group.label + " · " + count;
    const name = count === 1 ? (group.name ? group.name + " · " : "") + first : label + " · " + group.title;
    return <button key={first} className="rr-cite" title={group.title}
      aria-label={"核查引用 " + name} onClick={event => {
        if (finance && (group.published || !inspect)) finance.openSource(count === 1 ? first : group.ids);
        else inspect?.(event.currentTarget, first);
      }}>[{label}]</button>;
  });
}

type Props = {
  claim: Claim;
  selected: boolean;
  onSelect: () => void;
  onTrack: () => void;
  inspect: Inspect;
};

export function MemoClaim({ claim, selected, onSelect, onTrack, inspect }: Props) {
  const category = categories[claim.category];
  return <li className="rr-claim" data-category={claim.category}>
    <button className="rr-kind" title={category + " · 选中并追问"}
      aria-label={"选择" + category + " · " + claim.text} aria-pressed={selected} onClick={onSelect}>
      <span aria-hidden="true" />
    </button>
    <div>
      <p onMouseUp={() => { if (window.getSelection()?.toString().trim()) onSelect(); }}>
        <ClaimText text={claim.text} />
        <Citations ids={claim.evidence_ids ?? []} inspect={inspect} />
        {claim.calculation_id && <button className="rr-cite" aria-label={"查看复算 · " + claim.text}
          onClick={e => inspect(e.currentTarget)}>[∑ 复算]</button>}
      </p>
      {claim.alternative_explanation && <blockquote className="rr-alternative">
        ↳ 替代解释：<Quantities text={claim.alternative_explanation} />
      </blockquote>}
    </div>
    <button className="rr-track" aria-label={"跟踪假设 · " + claim.text} title="加入假设跟踪" onClick={onTrack}>
      <BookmarkPlus size={16} aria-hidden="true" />
    </button>
  </li>;
}
