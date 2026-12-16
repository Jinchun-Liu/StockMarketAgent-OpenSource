import { useLayoutEffect, useRef, useState } from "react";
import { Pending, stamp, useResource, type Schema } from "./shared";
import { Formula, SourceTable } from "./ReaderValues";

export type ReadingAnchor = HTMLElement | SVGElement;
export type EvidenceTarget = {
  localFormula?: string | undefined;
  anchor: ReadingAnchor;
  ids: string[];
  calculation?: Schema["CalculationTraceV3"] | undefined;
};

export const cutoff = stamp;

function EvidenceBody({ base, id, version, target, inspect }: {
  base: string;
  version: number;
  id: string;
  target: EvidenceTarget;
  inspect: (id: string) => void;
}) {
  const resource = useResource<Schema["EvidenceDrilldownV3"]>(`${base}/evidence/${encodeURIComponent(id)}?version=${version}`, true);
  const item = resource.data;
  if (!item) return <Pending resource={resource} />;
  const formula = target.calculation;
  return <>
    <h3>{item.document_key} · {item.document_version}</h3>
    <p>{item.section_path.join(" / ")}{item.page != null && ` · 第 ${item.page} 页`}</p>
    <p>资料截止 {cutoff(item.as_of)}（上海）</p>
    {item.redacted ? <p role="status">原文已脱敏 · {item.redaction_reason}</p> : <>
      {item.excerpt && <blockquote>{item.excerpt}</blockquote>}
      {item.table_preview && <SourceTable table={item.table_preview} />}
    </>}
    {formula && <Formula trace={formula} onInspect={inspect} />}
    {!item.redacted && item.calculation_trace && item.calculation_trace.calculation_id !== formula?.calculation_id &&
      <Formula trace={item.calculation_trace} onInspect={inspect} />}
    {!item.redacted && !!item.revision_chain.length && <section>
      <h3>修订记录</h3>
      {item.revision_chain.map((revision) => <div key={revision.revision_no}>
        <strong>第 {revision.revision_no} 版 · {revision.previous_value ?? "—"} → {revision.corrected_value ?? "—"}</strong>
        <p>{revision.summary_of_change}</p>
        <p>首次可知 {cutoff(revision.known_at)}（上海）</p>
      </div>)}
    </section>}
  </>;
}

export function EvidenceDrawer({ base, version, target, onClose }: {
  base: string;
  version: number;
  target: EvidenceTarget;
  onClose: () => void;
}) {
  const [id, inspect] = useState(target.ids[0]);
  const dialog = useRef<HTMLDialogElement>(null);
  useLayoutEffect(() => {
    const panel = dialog.current!;
    const positions: Array<[Element, number, number]> = [];
    // The report and an individual chart/table can scroll independently of the page.
    for (let el: Element | null = target.anchor; el; el = el.parentElement) {
      if (el.scrollHeight > el.clientHeight || el.scrollWidth > el.clientWidth || el.scrollTop || el.scrollLeft) {
        positions.push([el, el.scrollTop, el.scrollLeft]);
      }
    }
    panel.showModal();
    return () => {
      panel.close();
      if (!target.anchor.isConnected) return;
      target.anchor.focus({ preventScroll: true });
      for (const [element, top, left] of positions) {
        element.scrollTop = top;
        element.scrollLeft = left;
      }
    };
  }, [target]);
  return <dialog ref={dialog} aria-label="核查侧栏" className="rr-drawer"
    onCancel={(e) => { e.preventDefault(); onClose(); }}>
    <div className="rr-drawer-title">
      <h2>核查依据</h2>
      <button onClick={onClose} aria-label="关闭核查侧栏">返回正文</button>
    </div>
    {target.localFormula && <p>{target.localFormula}</p>}
    <div className="rr-tools">
      {Array.from(new Set([...target.ids, ...(id ? [id] : [])])).map((entry) =>
        <button key={entry} aria-pressed={entry === id} onClick={() => inspect(entry)}>{entry}</button>)}
    </div>
    {id ? <EvidenceBody key={id} base={base} version={version} id={id} target={target} inspect={inspect} />
      : target.calculation ? <Formula trace={target.calculation} onInspect={inspect} />
      : <p>这项内容没有可核查的出处。</p>}
  </dialog>;
}
