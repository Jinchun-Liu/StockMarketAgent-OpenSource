import { useMemo } from "react";
import type { AnalysisPageV3, Report } from "./financeTypes";
import { useFullAnalysis } from "./useFullAnalysis";

export function useMemoPages(report: Report, page: AnalysisPageV3 | undefined, enabled: boolean) {
  const overview = useFullAnalysis(report, {view:"overview"}, enabled);
  const fy = useFullAnalysis(report, {view:"fundamentals", window:"fy"}, enabled);
  const quarter = useFullAnalysis(report, {view:"fundamentals", window:"quarter"}, enabled);
  const ttm = useFullAnalysis(report, {view:"fundamentals", window:"ttm"}, enabled);
  const day = useFullAnalysis(report, {view:"market", window:"day"}, enabled);
  const week = useFullAnalysis(report, {view:"market", window:"week"}, enabled);

  const pages = useMemo(() => ({
    overview: overview.data, fy: fy.data, quarter: quarter.data, ttm: ttm.data, day: day.data, week: week.data,
  }), [overview.data, fy.data, quarter.data, ttm.data, day.data, week.data]);
  const sources = useMemo(() => {
    if (!enabled) return page?.sources ?? [];
    const pool = [page, ...Object.values(pages)].flatMap(p => p?.sources ?? []);
    return [...new Map(pool.map(source => [source.evidence_id, source])).values()];
  }, [enabled, page, pages]);
  const requests = [overview, fy, quarter, ttm, day, week];
  const failures = requests.filter(r => r.error && r.status !== 404);
  return {
    sources, pages, pending: requests.some(r => !r.data && !r.error),
    ...(failures.length ? {retry: () => failures.forEach(r => r.reload())} : {}),
  };
}
