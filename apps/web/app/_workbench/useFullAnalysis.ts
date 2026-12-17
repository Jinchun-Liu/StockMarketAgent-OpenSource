import { useEffect, useEffectEvent, useState } from "react";
import { watchAccess, watchVisibility } from "./access";
import { analysisPath, matchesSnapshot, type AnalysisPageV3, type MetricSeriesV3, type Query, type Report } from "./financeTypes";
import { api, ApiError, message } from "./shared";

export const MAX_PAGES = 24;
const mismatch = "分析快照与所选报告不一致，请重新打开。";
const byTime = new Intl.Collator("en", {numeric: true});

function chronological<T>(items: T[], key: (item: T) => string, identity = key): T[] {
  return [...new Map(items.map(item => [identity(item), item])).values()]
    .sort((a, b) => byTime.compare(key(a), key(b)));
}

export function mergeAnalysis(first: AnalysisPageV3, rest: AnalysisPageV3[]): AnalysisPageV3 {
  const pages = [first, ...rest];
  const groups = new Map<string, MetricSeriesV3>();
  for (const series of pages.flatMap(p => p.series)) {
    const {panel_id, subject_ref, metric_id, unit, window, plot, role} = series;
    const key = [panel_id, subject_ref, metric_id, unit, window, plot, role].join("|");
    const previous = groups.get(key);
    if (previous) previous.points.push(...series.points);
    else groups.set(key, {...series, points: [...series.points]});
  }
  const markets = pages.flatMap(p => p.market ?? []);
  const market = markets[0];
  if (market && markets.some(m => m.subject_ref !== market.subject_ref || m.currency !== market.currency ||
    m.adjustment !== market.adjustment || m.adjustment_version !== market.adjustment_version ||
    m.source_id !== market.source_id || m.timezone !== market.timezone)) throw new Error(mismatch);
  return {
    ...first,
    status: pages.some(p => p.status !== first.status) ? "partial" : first.status,
    market: market ? {...market, bars: chronological(markets.flatMap(m => m.bars), bar => bar.day)} : null,
    series: [...groups.values()].map(s => ({...s, points: chronological(s.points, p => p.period,
      p => JSON.stringify([p.period, p.series ?? p.label]))})),
    sources: [...new Map(pages.flatMap(p => p.sources).map(source => [source.evidence_id, source])).values()],
    gaps: [...new Set(pages.flatMap(p => p.gaps))],
    tables: [...new Set(pages.flatMap(p => p.tables ?? []))],
    has_more: false, next_cursor: null,
  };
}

async function load(report: Report, query: Query, signal: AbortSignal): Promise<AnalysisPageV3> {
  const pages: AnalysisPageV3[] = [];
  const seen = new Set<string>();
  let cursor: string | undefined;
  do {
    const page: AnalysisPageV3 = await api(analysisPath(report, query, cursor), "GET", undefined,
      undefined, undefined, "application/json", signal);
    signal.throwIfAborted();
    if (!matchesSnapshot(page, report, query)) throw new Error(mismatch);
    pages.push(page);
    cursor = page.next_cursor ?? undefined;
    if ((!cursor && page.has_more) || (cursor && (pages.length >= MAX_PAGES || seen.has(cursor)))) {
      throw new Error("分析分页不完整，请重新加载。");
    }
    if (cursor) seen.add(cursor);
  } while (cursor);
  const [first, ...rest] = pages;
  if (!first) throw new Error(mismatch);
  return mergeAnalysis(first, rest);
}

type Result = { key: string; data?: AnalysisPageV3; error?: string; status?: number | undefined };

export function useFullAnalysis(report: Report, query: Query, enabled = true) {
  const [epoch, reload] = useState(0);
  const [result, setResult] = useState<Result>();
  const key = enabled ? JSON.stringify([analysisPath(report, query), report.as_of, report.data_authenticity, epoch]) : "";
  // A disabled or changed query must never revive its previous permission snapshot.
  if (result && result.key !== key) setResult(undefined);
  const start = useEffectEvent((signal: AbortSignal) => load(report, query, signal));
  const session = report.session_id;
  useEffect(() => {
    if (!key) return;
    let active: AbortController | undefined;
    let removed = false;
    function read() {
      if (removed || active) return;
      const controller = new AbortController();
      active = controller;
      start(controller.signal).then(data => {
        if (!controller.signal.aborted) setResult({key, data});
      }, err => {
        if (!controller.signal.aborted) setResult({key, error: message(err), status: err instanceof ApiError ? err.status : undefined});
      }).finally(() => {
        if (active === controller) active = undefined;
      });
    }
    read();
    const unwatch = watchAccess(change => {
      if (change.kind === "deleted" && change.sessionId !== session) return;
      active?.abort();
      active = undefined;
      removed = change.kind !== "rights";
      const status = change.kind === "deleted" ? 404 : 401;
      setResult(removed ? {key, status, error: message(new ApiError(status))} : undefined);
      if (!removed) read();
    });
    const unlisten = watchVisibility(read);
    return () => {
      removed = true;
      active?.abort();
      unwatch();
      unlisten();
    };
  }, [key, session]);
  const current = result?.key === key ? result : undefined;
  return {data: current?.data, error: current?.error, status: current?.status, reload: () => reload(n => n + 1)};
}
