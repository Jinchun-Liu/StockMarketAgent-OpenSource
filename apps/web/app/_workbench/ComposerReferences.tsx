import { useEffect, useState } from "react";
import { api, ApiError, Dialog } from "./shared";
import { message, type Candidate, type Material, type Method, type Schema, type Template } from "./ComposerModel";

export const directoryNotice = "证券目录已停用。可在设置与工具中启用，或直接研究行业和所给资料。";
export type Resolution = Pick<Schema["InputResolutionResultV3"], "candidates" | "hints" | "needs_confirmation"> & { disabled?: boolean };

// A lookup is a public term, never a question. Keep unrelated prose, dates and amounts out of request URLs.
export function lookupTerms(text: string, explicit = false) {
  const terms = new Set<string>();
  const add = (term: string) => {
    if (terms.size < 8 && term.length <= 24) terms.add(term);
  };
  if (explicit && /^[\p{Script=Han}a-zA-Z0-9:.-]{1,24}$/u.test(text.trim())) add(text.trim());
  for (const token of text.match(/(?<![\da-z])(?:(?:XSHE|XSHG|XBSE):)?\d{6}(?![\da-z])|远川(?:制造)?|汉江(?:机电)?|东海(?:重工)?|岚山(?:精工)?|锦岳(?:设备)?|星桥(?:工业)?/gi) ?? []) add(token);
  for (const match of text.matchAll(/(?:^|[\s，、])@([\p{Script=Han}a-zA-Z0-9:.-]{1,24})(?=$|[\s，、。？])/gu)) add(match[1]!);
  // Only pass public directory tokens to the resolver, never the entire research question.
  const normalized = text.normalize("NFKC");
  for (const token of normalized.match(/(?<![\da-z])(?:(?:XNAS|XNYS):)?(?:NVDA|AMD|INTC|AAPL|MSFT|GOOGL?|AMZN|META|TSLA|AVGO|ORCL|TSM|NVIDIA|Advanced Micro Devices|Intel|Apple|Microsoft|Alphabet|Google|Amazon|Facebook|Tesla|Broadcom|Oracle|Taiwan Semiconductor)(?![\da-z])|英伟达|辉达|超威半导体|英特尔|苹果|微软|谷歌|亚马逊|脸书|特斯拉|博通|甲骨文|台积电/gi) ?? []) add(token);
  const prefix = text.trim().match(/^(?:比较|分析|研究|请问|查看)?([\p{Script=Han}]{2,5}?(?:银行|科技|集团|股份|行业|证券|能源|汽车|医药|电子|电力|材料|制造|控股))/u);
  if (prefix) add(prefix[1]!);
  for (const token of text.match(/(?:今年|去年)(?:前三季度|全年)?|上季度|本季度|百万元|亿元|万元/g) ?? []) add(token);
  return [...terms];
}

export async function resolveInput(text: string, asOf: string | null, enabled: boolean, explicit = false): Promise<Resolution> {
  const empty = { candidates: [], hints: [], needs_confirmation: false };
  if (!enabled) return { ...empty, disabled: true };
  try {
    const pages = await Promise.all(lookupTerms(text, explicit).map(q => {
      const params = new URLSearchParams({ q });
      if (asOf) params.set("as_of", asOf);
      return api<Schema["InputResolutionResultV3"]>("/instruments/resolve?" + params);
    }));
    const candidates = [...new Map(pages.flatMap(page => page.candidates.map(c => [c.ref, c] as const))).values()];
    return {
      candidates, hints: pages.flatMap(page => page.hints),
      needs_confirmation: candidates.length > 1 || pages.some(page => page.needs_confirmation),
    };
  } catch (err) {
    if (err instanceof ApiError && err.status === 403) return { ...empty, disabled: true };
    throw err;
  }
}

type Props = {
  mode: "references" | "methods";
  asOf: string | null;
  directory: boolean;
  methods: Method[];
  templates: Template[];
  selectMethod: (id: string) => void;
  apply: (value: Template) => void;
  attach: (value: Material) => void;
  insert: (text: string) => void;
  close: () => void;
};

export function ComposerReferences({ mode, asOf, directory, methods, templates, selectMethod, apply, attach, insert, close }: Props) {
  const [query, setQuery] = useState("");
  const [results, setResults] = useState<{ q: string; items: Candidate[] }>();
  const [materials, setMaterials] = useState<Material[]>([]);
  const [sessions, setSessions] = useState<Schema["ResearchSessionViewV3"][]>([]);
  const [error, setError] = useState("");
  useEffect(() => {
    if (mode !== "references") return;
    api<Schema["MaterialListV3"]>("/materials?limit=100").then(page => setMaterials(page.items)).catch(err => setError(message(err)));
    api<Schema["ResearchSessionPageV3"]>("/research-sessions?limit=100").then(page => setSessions(page.items)).catch(err => setError(message(err)));
  }, [mode]);
  useEffect(() => {
    if (mode !== "references" || !directory || !query.trim()) return;
    let active = true;
    const timer = window.setTimeout(() => {
      resolveInput(query, asOf, directory, true).then(data => {
        if (active && data.disabled) setError(directoryNotice);
        if (active) setResults({ q: query, items: data.candidates });
      }).catch(err => { if (active) setError(message(err)); });
    }, 250);
    return () => { active = false; window.clearTimeout(timer); };
  }, [mode, query, asOf, directory]);

  const match = (text: string) => text.toLowerCase().includes(query.toLowerCase().trim());
  return <Dialog title={mode === "references" ? "引用资料与研究" : "方法推荐"} onClose={close}>
    <div className="stack cq-scope">
      <input autoFocus type="search" aria-label="搜索" placeholder={mode === "references" ? "搜索证券、已上传资料或历史研究" : "搜索方法或模板"}
        value={query} onChange={e => setQuery(e.target.value)} />
      {error && <span role="alert">{error}</span>}
      {mode === "references" ? <>
        <b>证券</b>
        {!directory && <small role="status">{directoryNotice}</small>}
        {directory && results?.q === query && results.items.map(item =>
          <button key={item.ref} onClick={() => insert(item.display_name + (item.ticker ? " (" + item.ticker + ")" : ""))}>{item.display_name} {item.ticker}</button>)}
        <b>已有资料</b>
        {materials.filter(item => match(item.display_name)).map(item => <button key={item.material_id}
          disabled={item.status === "failed"} onClick={() => { attach(item); close(); }}>{item.display_name}</button>)}
        <b>历史研究</b>
        {sessions.filter(item => match(item.request.question)).map(item =>
          <button key={item.session_id} onClick={() => insert("参考历史研究《" + item.request.question + "》（" + item.session_id + "）")}>{item.request.question}</button>)}
      </> : <>
        <b>我的模板</b>
        {templates.filter(item => match(item.name)).map(item => <button key={item.template_id} onClick={() => apply(item)}>{item.name}</button>)}
        <b>选择本次必须使用的方法</b>
        {methods.filter(item => match(item.display_name + item.purpose)).map(item =>
          <button key={item.method_id} disabled={item.tool_status !== "available"} onClick={() => selectMethod(item.method_id)}>
            {item.display_name} · {item.purpose}
          </button>)}
      </>}
    </div>
  </Dialog>;
}
