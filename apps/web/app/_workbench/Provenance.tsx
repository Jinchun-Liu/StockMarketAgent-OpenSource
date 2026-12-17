import { useState } from "react";
import { analysisPath, matchesSnapshot, type AnalysisPageV3, type AnalysisSourceV3, type FinancePoint, type Report } from "./financeTypes";
import { explain, Gaps } from "./financePresentation";
import { SourceTable } from "./ReaderValues";
import { Pending, sessions, stamp, useResource, type Schema } from "./shared";
import { Button, Separator, Sheet } from "./ui";

export function citationUrl(value: string | null): string | null {
  if (!value || !/^https:\/\//i.test(value)) return null;
  try {
    const url = new URL(value);
    if (url.protocol !== "https:" || url.username || url.password) return null;
    // URL normalizes short, numeric and hexadecimal IPv4 forms before classification.
    const host = url.hostname.replace(/\.+$/, "");
    if (host.startsWith("[")) {
      // Only global unicast IPv6 literals. This also excludes IPv4-mapped local addresses.
      return /^\[[23][\da-f]{3}:/.test(host) ? url.href : null;
    }
    if (!host.includes(".") || host.endsWith(".localhost") || host.endsWith(".local")) return null;
    if (/^\d+\.\d+\.\d+\.\d+$/.test(host)) {
      const [a = 0, b = 0] = host.split(".").map(Number);
      if (a === 0 || a === 10 || a === 127 || a >= 224 ||
          (a === 100 && b >= 64 && b <= 127) || (a === 169 && b === 254) ||
          (a === 172 && b >= 16 && b <= 31) || (a === 192 && b === 168) ||
          (a === 198 && (b === 18 || b === 19))) return null;
    }
    return url.href;
  } catch {
    return null;
  }
}

export function Citation({source}: {source: AnalysisSourceV3}) {
  const url = citationUrl(source.url);
  return <div>
    {url ? <a href={url} target="_blank" rel="noopener noreferrer">{source.title} ↗</a> : <strong>{source.title}</strong>}
    <p>{source.locator}</p>
    <small>{source.source_id} · 可知 {stamp(source.known_at)} · 读取 {stamp(source.retrieved_at)}</small>
  </div>;
}

function Evidence({report, id, source}: {report: Report; id: string; source: AnalysisSourceV3 | undefined}) {
  const resource = useResource<Schema["EvidenceDrilldownV3"]>(
    sessions + "/" + encodeURIComponent(report.session_id) + "/evidence/" + encodeURIComponent(id) + "?version=" + report.version, true);
  const item = resource.data;
  if (!item) return <Pending resource={resource}/>;
  if (item.evidence_id !== id) return <p role="status">原文不可用</p>;
  return <>
    {source && <Citation source={source}/>}
    <p>{item.document_key} · {item.document_version} · {item.section_path.join(" / ")} {item.page != null && "第 " + item.page + " 页"}</p>
    {item.redacted ? <p role="status">{item.redaction_reason ?? "原文已脱敏"}</p> : <>
      {item.excerpt && <blockquote>{item.excerpt}</blockquote>}
      {item.table_preview && <SourceTable table={item.table_preview}/>}
      {item.revision_chain.map(entry => <div key={entry.revision_no}>
        第 {entry.revision_no} 版 · {entry.previous_value ?? "—"} → {entry.corrected_value ?? "—"}
        <p>{entry.summary_of_change} · {stamp(entry.known_at)}</p>
      </div>)}
    </>}
  </>;
}

export function Provenance({report, page, selection, close}: {
  report: Report; page: AnalysisPageV3; selection: FinancePoint | string | string[]; close: () => void;
}) {
  const [cursor, setCursor] = useState("");
  const [chosen, choose] = useState("");
  const point = typeof selection === "string" || Array.isArray(selection) ? null : selection;
  const query = {view:"trace" as const, ref: point?.calculation_id ?? ""};
  const resource = useResource<AnalysisPageV3>(query.ref ? analysisPath(report, query, cursor) : null, true);
  const trace = resource.data && matchesSnapshot(resource.data, report, query) ? resource.data : null;
  const ids = typeof selection === "string" ? [selection] : Array.isArray(selection) ? selection : [...new Set([
    ...(selection.evidence_ids ?? []), ...("event_ids" in selection ? selection.event_ids : []),
    ...(trace?.sources.map(source => source.evidence_id) ?? []),
  ])];
  const id = ids.includes(chosen) ? chosen : ids[0];
  const source = [...page.sources, ...trace?.sources ?? []].find(item => item.evidence_id === id);
  return <Sheet title="原文与公式" onClose={close}>
    <small>报告 v{report.version} · {stamp(report.as_of)}（上海）</small>
    {point && <h3>{"day" in point ? point.day + " · " + point.close :
      point.label + " · " + (point.value ?? (explain(point.incomparable_reason) || "缺失")) + " " + point.unit}</h3>}
    {query.ref && !trace && (resource.data ? <p role="alert">复算记录与当前版本不一致</p> : <Pending resource={{error:resource.error, reload:cursor ? () => setCursor("") : resource.reload}}/>)}
    {trace && <>
      <p>{trace.calculation_id}</p><code>{trace.formula}</code>
      {trace.series.map(series => <section key={[series.panel_id,series.subject_ref,series.metric_id,series.role].join("/")}>
        <h3>{series.label}</h3>
        {series.points.map(input => <div key={input.chart_point_id}>
          {input.period} · {input.label}　{input.value ?? explain(input.incomparable_reason)} {input.unit}
          {input.evidence_ids?.map(key => <Button key={key} onClick={() => choose(key)}>{key}</Button>)}
        </div>)}
      </section>)}
      <Gaps gaps={trace.gaps}/>
      {trace.next_cursor && <Button onClick={() => setCursor(trace.next_cursor!)}>更多计算输入</Button>}
    </>}
    {cursor && <Button onClick={() => setCursor("")}>返回复算首页</Button>}
    <Separator/>
    {id && <>
      <label>原始证据 <select value={id} onChange={e => choose(e.target.value)}>
        {ids.map(key => <option key={key}>{key}</option>)}
      </select></label>
      <Evidence report={report} id={id} source={source}/>
    </>}
  </Sheet>;
}
