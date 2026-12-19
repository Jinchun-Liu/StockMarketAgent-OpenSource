import { explain } from "../financePresentation";
import type { AnalysisPageV3, ChartDataPointV3, MetricSeriesV3, PriceBarV3 } from "../financeTypes";

export type Point = ChartDataPointV3;
export type Series = MetricSeriesV3 & { median?: Point };
export type SelectPoint = (point: Point | PriceBarV3) => void;
export type PlotProps = { page: AnalysisPageV3; onPoint: SelectPoint };
export type Row = { series: Series; point: Point };
export type Panel = { id: string; title: string; series: Series[] };
export type Palette = { ink: string; muted: string; line: string; surface: string; blue: string; green: string; red: string };

const titles: Record<string, string> = {
  overview_scale: "经营规模与同比增长", overview_profitability: "盈利能力与现金转化率",
  operations: "规模与现金流趋势", income: "利润表", cashflow: "现金流量表", balance: "资产负债表",
  profitability: "盈利能力与现金转化率", profit_to_cash: "净利润到经营现金流",
  revenue_mix: "收入构成", expense_mix: "成本费用构成", balance_mix: "资产负债构成",
  peer_metrics: "同行核心指标", peer_growth_margin: "营收同比 × 净利率",
  peer_quality: "质量评分", valuation: "估值条件与财历对齐",
  market_valuation: "历史市值与估值通道", market_cap: "历史总市值",
  market_summary: "区间行情统计", valuation_summary: "五年估值分位统计", risk: "回撤与波动率",
  calibration: "概率校准 · Brier",
  market_risk: "区间表现与风险", market_ma: "移动平均", drawdown: "历史回撤",
  lab_trend: "时间趋势", lab_category: "分类比较", lab_distribution: "频数分布", lab_correlation: "Pearson 相关性",
};

export const rowsOf = (series: Series[]): Row[] =>
  series.flatMap(s => s.points.map(point => ({ series: s, point })));

export const numberOf = (p: Point) =>
  p.value === null || p.is_missing || p.incomparable_reason || !Number.isFinite(Number(p.value)) ? null : Number(p.value);

export function raw(p: Point, quality = false) {
  if (p.value === null) return [quality ? "未评分" : "缺失", explain(p.incomparable_reason)].filter(Boolean).join(" · ");
  return [p.value, p.unit, explain(p.incomparable_reason), p.is_corrected ? "已更正" : ""].filter(Boolean).join(" ");
}

export function panelsOf(page: AnalysisPageV3) {
  const panels = new Map<string, Panel>();
  for (const s of page.series) {
    if (s.plot === "spark" || s.plot === "ma" || s.panel_id === "market_ma") continue;
    let id = s.panel_id;
    if (page.view === "overview" && ["bar", "line"].includes(s.plot)) {
      // Older snapshots used statement panels or a single core panel.
      id = s.unit === "pp" || (s.unit === "%" && s.role !== "yoy")
        ? "overview_profitability" : "overview_scale";
    }
    if (page.view === "fundamentals" && ["income", "cashflow"].includes(id) && s.plot !== "table") id = "operations";
    if (page.view === "market" && s.plot === "area") id = "drawdown";
    if (page.view === "market" && id === "valuation") {
      // Market cap and valuation multiples have different scales and units.
      id = s.metric_id === "market_cap" ? "market_cap" : "market_valuation";
    }
    const title = id==="peer_metrics" ? "同行比较 · " + s.label + (s.role==="yoy" ? "同比" : "") : titles[id] ?? s.label;
    const dimension = id==="peer_metrics" ? [s.metric_id,s.unit] : [];
    if (page.view === "market" && s.panel_id === "valuation") {
      dimension.push(s.subject_ref, s.unit);
    }
    // Separate unrelated entities before laying out financial bridges or composition.
    if (["waterfall","donut","treemap"].includes(s.plot)) dimension.push(s.subject_ref);
    const key = JSON.stringify([id, ...dimension, s.plot === "table" && !["calibration", "market_risk"].includes(id)]);
    const panel = panels.get(key) ?? { id, title, series: [] };
    panel.series.push(s);
    panels.set(key, panel);
  }
  return [...panels.values()];
}

export function paletteOf(node: HTMLElement): Palette {
  const style = getComputedStyle(node);
  const read = (name: string) => style.getPropertyValue("--" + name).trim();
  return { ink: read("ink"), muted: read("muted"), line: read("line"), blue: read("blue"),
    surface: read("surface"), green: read("green"), red: read("red") };
}
