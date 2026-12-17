import type { AnalysisPageV3 } from "./financeTypes";
import { numberOf, type Series } from "./plots/model";

export function priceWindow(page: AnalysisPageV3 | undefined, years: number) {
  const market = page?.market;
  const last = market?.bars.at(-1);
  if (!page || !market || !last) return;
  const start = new Date(last.day + "T00:00:00Z");
  start.setUTCFullYear(start.getUTCFullYear() - years);
  const cutoff = start.toISOString().slice(0, 10);
  const bars = market.bars.filter(b => b.day >= cutoff);
  const dates = new Set(bars.map(b => b.day));
  // Keep published values, including averages whose warm-up was before the window.
  const series = page.series.filter(s => s.plot === "ma" || s.metric_id === "drawdown")
    .map(s => ({ ...s, points: s.points.filter(p => dates.has(p.period)) }));
  return { ...page, market: { ...market, bars }, series };
}

export function valuationData(page: AnalysisPageV3 | undefined, ref?: string) {
  const subject = page?.market?.subject_ref ?? ref;
  const get = (key: string) => page?.series.find(s => s.metric_id === key && (!subject || s.subject_ref === subject));
  const series: Series[] = [];
  const summaries = [];
  for (const id of ["pe", "ps"]) {
    const values = get(id + "_ttm");
    if (!values?.points.some(p => numberOf(p) !== null)) continue;
    const label = id.toUpperCase() + "-TTM";
    const median = get(id + "_median_5y")?.points.at(-1);
    const rank = get(id + "_percentile_5y")?.points.at(-1);
    series.push({ ...values, label, ...(median && { median }) });
    summaries.push({ label, median, rank });
  }
  return { series, summaries };
}

const metrics = {
  growth: ["revenue", "net_income"],
  margins: ["gross_margin", "operating_margin", "net_margin", "rd_ratio"],
  cash: ["cfo", "capex", "fcf"],
};

export function financePanel(page: AnalysisPageV3 | undefined, group: keyof typeof metrics, ref?: string) {
  const series: Series[] = [];
  const subject = ref ?? page?.series[0]?.subject_ref;
  for (const role of group === "growth" ? ["value", "yoy"] : ["value"]) {
    for (const id of metrics[group]) {
      const source = page?.series.find(s => s.subject_ref === subject && s.metric_id === id && s.role === role
        && ["line", "bar", "table"].includes(s.plot));
      if (!source) continue;
      const line = group === "margins" || id === "fcf" || role === "yoy";
      series.push({ ...source, plot: line ? "line" : "bar" });
    }
  }
  const periods = [...new Set(series.flatMap(s => s.points.map(p => p.period)))].sort();
  const visible = new Set(periods.slice(series[0]?.window === "fy" ? -8 : -16));
  return series.map(s => ({ ...s, points: s.points.filter(p => visible.has(p.period)) }));
}
