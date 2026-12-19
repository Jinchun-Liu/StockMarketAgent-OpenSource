import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeAll, beforeEach, expect, it, vi } from "vitest";
import { waterfall } from "./Charts.fixture";
import type { AnalysisPageV3, ChartDataPointV3, MetricSeriesV3, PriceBarV3 } from "./financeTypes";
import { MemoCharts } from "./MemoCharts";
import { priceWindow } from "./MemoPlotData";

const tv = vi.hoisted(() => ({
  addSeries: vi.fn(() => ({ setData: vi.fn() })), markers: vi.fn(), remove: vi.fn(),
}));
const draw = vi.hoisted(() => vi.fn());
vi.mock("lightweight-charts", () => ({
  ColorType: { Solid: "solid" }, CandlestickSeries: "candles", LineSeries: "line", AreaSeries: "area",
  createSeriesMarkers: tv.markers, createChart: () => ({
    addSeries: tv.addSeries, remove: tv.remove, panes: () => [],
    subscribeCrosshairMove: vi.fn(), subscribeClick: vi.fn(), timeScale: () => ({ fitContent: vi.fn() }),
  }),
}));
vi.mock("echarts/core", () => ({ use: vi.fn(), init: () => ({ setOption: draw, dispose: vi.fn(), on: vi.fn() }) }));

const asOf = "2026-01-06T00:00:00Z";
const page: AnalysisPageV3 = {
  schema_version:"3.1", view:"fundamentals", series:[], status:"ready", market:null, gaps:[],
  sources:[], tables:[], columns:[], stats:[], session_id:null, version:null, material_id:null, lab_binding_id:null,
  calculation_id:null, formula:null, data_authenticity:"synthetic_demo", as_of:asOf, has_more:false, next_cursor:null,
};
const dates = ["2021-01-06", "2023-09-18", "2026-01-05"];
const base = { report: { subjects: [], charts_3m: [] }, onPoint: vi.fn(), onImport: vi.fn(),
  day: undefined, week: undefined, fy: undefined, quarter: undefined, ttm: undefined };

function series(id: string, unit = "USD", role = "value"): MetricSeriesV3 {
  const points = dates.map((period, i): ChartDataPointV3 => ({
    schema_version:"3.0", value:String(i + 1), chart_point_id:id + role + period, series:id, period, unit,
    label:id, is_missing:false, is_corrected:false, known_at:asOf, calculation_id:"c", evidence_ids:["a"], incomparable_reason:null,
  }));
  return { schema_version:"3.1", panel_id:"income", plot:"bar", subject_ref:"XNAS:TEST",
    metric_id:id, label:id, window:"fy", unit, role, points };
}

function market(interval: "day" | "week"): AnalysisPageV3 {
  const bars = dates.map((day, i): PriceBarV3 => ({
    schema_version:"3.1", day, open:"1.00", high:"2.00", low:"1.00", close:"1.01", volume:"234",
    incomplete:false, known_at:asOf, calculation_id:"b", evidence_ids:["bar"], event_ids:i ? [] : ["filing"],
  }));
  return { ...page, view:"market", series:[
    ...["ma20", "ma50", "ma200"].map(id => ({ ...series(id, "USD", "overlay"), plot:"ma" as const })),
    { ...series("drawdown", "%"), plot:"area" },
  ], market:{ schema_version:"3.1", bars, timezone:"America/New_York", source_id:"synthetic", subject_ref:"XNAS:TEST",
    currency:"USD", interval, adjustment:"raw", adjustment_version:"1" } };
}

// Load the optional engine outside DOM assertions; cold ECharts imports can
// otherwise consume the entire interaction timeout on a parallel test run.
beforeAll(async () => { await import("./plots/engine"); });

beforeEach(() => {
  vi.clearAllMocks();
  vi.stubGlobal("ResizeObserver", class { observe = vi.fn(); disconnect = vi.fn(); });
});

it("shows published averages, disclosure markers and drawdown on the same time scale", async () => {
  const day = market("day");
  expect(priceWindow(day, 3)?.market.bars).toHaveLength(2);
  const { unmount } = render(<MemoCharts {...base} kind="price" day={day} week={market("week")} />);
  await waitFor(() => expect(tv.markers).toHaveBeenCalledWith(expect.anything(), [expect.objectContaining({ text:"披露" })]));
  expect(tv.addSeries).toHaveBeenCalledWith("area", expect.anything(), 1);
  for (const name of ["MA20", "MA50", "MA200"]) expect(screen.getByRole("button", { name })).toHaveAttribute("aria-pressed","true");
  fireEvent.click(screen.getByRole("button", { name: /查看披露/ }));
  expect(base.onPoint).toHaveBeenCalledWith(["filing"]);
  fireEvent.click(screen.getByText("近 1 年（短期）"));
  expect(screen.getByText("等价数据表 · 1 条")).toBeInTheDocument();
  fireEvent.click(screen.getByText("周线"));
  expect(screen.getByText(/XNAS:TEST · 周线/)).toBeInTheDocument();
  unmount();
  expect(tv.remove).toHaveBeenCalled();
});

it("offers the data lab for a denied price snapshot", () => {
  render(<MemoCharts {...base} kind="price" day={{ ...page, status:"unavailable", gaps:["market_display_not_granted"] }} />);
  fireEvent.click(screen.getByText("数据实验室导入日线 CSV"));
  expect(base.onImport).toHaveBeenCalledOnce();
});

it("assigns price multiples to distinct axes with the published 5Y medians and percentile evidence", async () => {
  const day = { ...market("day"), series: ["pe", "ps"].flatMap(key => [
    { ...series(key + "_ttm", "倍"), panel_id:"valuation", plot:"line" as const },
    series(key + "_median_5y", "倍", "summary"), series(key + "_percentile_5y", "%", "summary"),
  ]) };
  render(<MemoCharts {...base} day={day} kind="valuation" />);
  await waitFor(() => expect(draw).toHaveBeenCalled());
  expect(draw.mock.calls[0]?.[0]).toMatchObject({ series:[{ yAxisIndex:0, markLine:{ data:[{ yAxis:3 }] } }, { yAxisIndex:1 }] });
  fireEvent.click(screen.getAllByText("5Y 分位 3 %")[0] as HTMLElement);
  expect(base.onPoint).toHaveBeenCalledWith(day.series[2]?.points.at(-1));
});

it("switches periods and draws growth and margin / cash panels with traceable amounts", async () => {
  const fy = { ...page, series:[series("revenue"), series("net_income"), series("revenue","%","yoy"),
    series("net_income","%","yoy"), series("gross_margin", "%"), series("rd_ratio","%"), series("cfo"), series("capex"), series("fcf")] };
  const props = { ...base, fy, quarter: { ...page, series:[{ ...series("revenue"), window:"quarter" as const }] }, ttm:fy };
  const { rerender } = render(<MemoCharts {...props} kind="growth" />);
  await waitFor(() => expect(draw).toHaveBeenCalled());
  expect(draw.mock.calls[0]?.[0]).toMatchObject({ series:[{type:"bar"}, {type:"bar"}, {type:"line",yAxisIndex:1}, {type:"line"}] });
  fireEvent.click(screen.getByText("连续单季 (Q)"));
  expect(screen.getByText("等价数据表 · 3 项")).toBeInTheDocument();
  fireEvent.click(screen.getByText("滚动 TTM"));
  expect(screen.getByText("等价数据表 · 12 项")).toBeInTheDocument();
  rerender(<MemoCharts {...props} kind="quality" />);
  expect(screen.getByText("利润率与研发费用率")).toBeInTheDocument();
  fireEvent.click(screen.getByText("等价数据表 · 9 项"));
  const cash = screen.getByRole("table", { name:"经营现金流、资本开支与自由现金流" });
  fireEvent.click(within(cash).getAllByText("3 USD")[0] as HTMLElement);
  expect(base.onPoint).toHaveBeenCalledWith(fy.series[6]?.points.at(-1));
});

it("uses the report trend when fundamentals are unavailable", () => {
  render(<MemoCharts {...base} kind="growth" report={{ subjects:[], charts_3m:[{ ...waterfall, kind:"line_bar" }] }} />);
  expect(screen.getByRole("region", { name:"报告多期趋势" })).toBeInTheDocument();
});
