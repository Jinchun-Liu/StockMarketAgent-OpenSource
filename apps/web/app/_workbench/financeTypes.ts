import { api, sessions, type Schema } from "./shared";

export type AnalysisPageV3 = Schema["AnalysisPageV3"];
export type AnalysisViewV3 = Schema["AnalysisViewV3"];
export type AnalysisSourceV3 = Schema["AnalysisSourceV3"];
export type MetricSeriesV3 = Schema["MetricSeriesV3"];
export type ChartDataPointV3 = Schema["ChartDataPointV3"];
export type MarketSeriesV3 = Schema["MarketSeriesV3"];
export type PriceBarV3 = Schema["PriceBarV3"];
export type StatSummaryV3 = Schema["StatSummaryV3"];
export type LabColumnV3 = Schema["LabColumnV3"];
export type LabPreviewV3 = Schema["LabPreviewV3"];

export type Report = Schema["ReportVersionV3"];
export type DataAuthenticityLabelV3 = Report["data_authenticity"];
export type FinanceV31 = Pick<AnalysisPageV3, "schema_version">;
export type WindowV3 = MetricSeriesV3["window"];
export type PlotV3 = MetricSeriesV3["plot"];
export type FinancePoint = ChartDataPointV3 | PriceBarV3;
export type View = Exclude<AnalysisViewV3, "trace" | "calibration">;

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
