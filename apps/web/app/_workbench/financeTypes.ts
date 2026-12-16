import { api, sessions, type Schema } from "./shared";

export type AnalysisViewV3 = "overview" | "memo" | "fundamentals" | "market" | "peers" | "lab" | "trace" | "calibration";
export type WindowV3 = "fy" | "quarter" | "ytd" | "ttm" | "day" | "week" | "sample";
export type PlotV3 = "spark" | "line" | "bar" | "waterfall" | "donut" | "treemap" | "scatter" |
  "radar" | "heatmap" | "histogram" | "boxplot" | "area" | "ma" | "table";
export type Report = Schema["ReportVersionV3"];
export type DataAuthenticityLabelV3 = Report["data_authenticity"];
export type ChartDataPointV3 = Required<Schema["ChartDataPointV3"]>;
export type FinancePoint = ChartDataPointV3 | PriceBarV3;
export type View = Exclude<AnalysisViewV3, "trace" | "calibration">;

export interface FinanceV31 {
  schema_version: "3.1";
}

export interface MetricSeriesV3 extends FinanceV31 {
  panel_id: string;
  subject_ref: string;
  metric_id: string;
  label: string;
  unit: string;
  window: WindowV3;
  plot: PlotV3;
  role: string;
  points: ChartDataPointV3[];
}

export interface PriceBarV3 extends FinanceV31 {
  day: string;
  open: string;
  high: string;
  low: string;
  close: string;
  volume: string;
  known_at: string;
  calculation_id: string;
  evidence_ids: string[];
  event_ids: string[];
  incomplete: boolean;
}

export interface MarketSeriesV3 extends FinanceV31 {
  subject_ref: string;
  source_id: string;
  currency: string;
  timezone: string;
  interval: "day" | "week";
  adjustment: "raw" | "split";
  adjustment_version: string;
  bars: PriceBarV3[];
}

export interface StatSummaryV3 extends FinanceV31 {
  column_id: string;
  items: ChartDataPointV3[];
}

export interface AnalysisSourceV3 extends FinanceV31 {
  evidence_id: string;
  source_id: string;
  kind: "official_filing" | "governed_web" | "user_material" | "synthetic_demo" | "market_data" | "hypothesis_review";
  title: string;
  url: string | null;
  locator: string;
  disclosed_at: string | null;
  retrieved_at: string;
  known_at: string;
}

export interface LabColumnV3 extends FinanceV31 {
  column_id: string;
  label: string;
  role: "ignore" | "date" | "category" | "value" | "open" | "high" | "low" | "close" | "volume";
  unit: string | null;
  multiplier: string;
}

export interface LabPreviewV3 extends FinanceV31 {
  mode: "inspect" | "confirm";
  table_id: string | null;
  columns: LabColumnV3[];
  subject_ref: string | null;
  currency: string | null;
  timezone: string | null;
  date_format: "iso" | "ymd" | "mdy" | "dmy" | "excel" | null;
  adjustment: "raw" | "split" | null;
}

export interface AnalysisPageV3 extends FinanceV31 {
  view: AnalysisViewV3;
  session_id: string | null;
  version: number | null;
  material_id: string | null;
  lab_binding_id: string | null;
  as_of: string;
  data_authenticity: DataAuthenticityLabelV3;
  status: "ready" | "partial" | "unavailable";
  series: MetricSeriesV3[];
  market: MarketSeriesV3 | null;
  stats: StatSummaryV3[];
  sources: AnalysisSourceV3[];
  tables: string[];
  columns: LabColumnV3[];
  calculation_id: string | null;
  formula: string | null;
  gaps: string[];
  has_more: boolean;
  next_cursor: string | null;
}

export type Query =
  | {view: "trace"; ref: string}
  | {view: "market"; window: "day" | "week"}
  | {view: "fundamentals" | "peers"; window: "fy" | "quarter" | "ytd" | "ttm"}
  | {view: "overview" | "memo" | "lab"};

export function analysisPath(report: Report, query: Query, cursor?: string) {
  const params = new URLSearchParams(query);
  if (cursor) params.set("cursor", cursor);
  return sessions + "/" + encodeURIComponent(report.session_id) + "/results/" + report.version + "/analyses?" + params;
}
export function matchesSnapshot(page: AnalysisPageV3, report: Report, query: Query) {
  return page.schema_version === "3.1" && page.session_id === report.session_id && page.version === report.version &&
    page.view === query.view && page.data_authenticity === report.data_authenticity &&
    Date.parse(page.as_of) === Date.parse(report.as_of) &&
    (query.view !== "fundamentals" && query.view !== "peers" || page.series.every(s =>
      s.window === query.window || (query.view === "peers" && s.panel_id === "valuation" && s.window === "ttm")
    )) &&
    (query.view !== "trace" || page.calculation_id === query.ref) &&
    (query.view !== "market" || !page.market || page.market.interval === query.window);
}
export function bindingQuery(id: string) {
  return "?lab_binding_id=" + encodeURIComponent(id);
}
export async function preview(materialId: string, input: LabPreviewV3, key: string) {
  const page = await api<AnalysisPageV3>("/materials/" + encodeURIComponent(materialId) + "/analysis-preview", "POST", input, key);
  if (page.schema_version !== "3.1" || page.view !== "lab" || page.material_id !== materialId ||
    page.session_id !== null || page.version !== null || (input.mode === "inspect" && page.lab_binding_id !== null)) {
    throw new Error("材料预览与所选文件不一致，请重新选择。");
  }
  return page;
}
export const calibrationAccept = "application/vnd.stockassistant.calibration.v3.1+json";
export function calibrationPath(cohort: DataAuthenticityLabelV3, view: string) {
  return "/hypotheses?" + new URLSearchParams({cohort, view});
}
