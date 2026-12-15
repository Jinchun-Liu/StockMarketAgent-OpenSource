import type { components } from "@/lib/api/openapi.generated";

const version = { schema_version: "3.0" } as const;
const points = ["110", "20", "-55", "-8", "7", "-2", "72"].map((value, i) => ({
  ...version,
  chart_point_id: `p${i}`,
  label: ["上期现金流", "合并净利润", "经营性应收项目", "存货", "经营性应付项目", "其他调整", "本期现金流"][i]!,
  period: i ? "2026Q1-Q3" : "2025Q1-Q3",
  unit: "百万元",
  value,
  evidence_ids: [["E05"], ["E02"], ["E04"], ["E04"], ["E04"], ["E04"], ["E06"]][i]!,
  is_corrected: false,
  is_missing: false,
}));

export const waterfall: components["schemas"]["ControlledChartSpecV3"] = {
  ...version,
  chart_id: "cash",
  kind: "waterfall",
  source: "现金流量表补充资料",
  unit: "百万元",
  takeaway: "经营现金减少，经营性应收项目是最大拖累。",
  support: "调节表与现金流量表闭合。",
  alternative_explanation: "票据结算也可能改变现金回收。",
  points,
  columns: [{ ...version, key: "value", label: "金额" }],
  rows: points.map(({ chart_point_id, value }) => ({ ...version, chart_point_id, cells: { value } })),
  residual_delta: "0",
  suppress_historical_band: false,
  market_structure: false,
};
