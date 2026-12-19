import { fireEvent, render, screen, within } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { Dashboard } from "./Dashboard";
import { FinanceContext } from "./FinanceContext";
import { explain, Gaps } from "./financePresentation";
import { MemoSnapshot } from "./MemoSnapshot";
import { MemoTimeline, cleanTimelineText } from "./MemoTables";
import { useMemoVisuals } from "./MemoVisuals";
import type { AnalysisPageV3, AnalysisSourceV3, Report } from "./financeTypes";

const subject = "XNAS:TEST";
const version = {schema_version:"3.0"} as const;
const report: Report = {
  ...version, title:"示例", scope:"示例", model_mode:"offline_deterministic", model_id:"offline",
  completeness_status:"partial", methods_ledger:[], calculations:[],
  session_id:"memo", version:1, data_authenticity:"synthetic_demo", as_of:"2026-02-01T00:00:00Z",
  subjects:[{...version, ref:subject, display_name:'示例', kind:'instrument'}], charts_3m:[], summary_30s:{...version, headline:"示例",core_answer:"示例",metrics:[],counter_evidence_or_gap:"示例",next_step:"示例"},
  sections_full:["thesis","bull_drivers","bear_risks","financial_quality","valuation_boundary","catalysts"].map(anchor => {
    const blocks = [{...version,category:"fact" as const,direction:"unknown" as const,text:"【示例】增长 5%",claim_id:anchor,bound_numbers:["5"],evidence_ids:["sec1","sec2"]}];
    return {...version,anchor,title:anchor,plain_blocks:blocks,professional_blocks:blocks};
  }),
};
const filing = {title:"TEST 10-Q",kind:"official_filing",url:"https://www.sec.gov/report",disclosed_at:"2025-12-01T00:00:00Z"};
function Body() {
  const visuals = useMemoVisuals(report,false);
  return <article>{visuals.toggle}{visuals.snapshot}
    {report.sections_full.map((s,i) => <div key={s.anchor} data-testid={s.anchor}>{visuals.after(s,i)}</div>)}
    {visuals.tail}</article>;
}

it("loads six frozen views, falls back to six financial KPIs and keeps the table and chronology when charts fold", async () => {
  const fetcher = vi.fn(async (path:string) => {
    const params = new URL(path,"https://example.org").searchParams;
    const view = params.get("view");
    const series = view === "fundamentals" ? ["revenue","net_income","gross_margin","net_margin","cfo","roe"].map(metric_id => ({
      subject_ref:subject, metric_id, role:"value", window:params.get("window"), unit:"USD", plot:"spark",
      points:[{period:"FY2025",value:"1234.500",unit:"USD",evidence_ids:["sec1"]}],
    })) : [];
    const sources = view === "memo" ? [{...filing,evidence_id:"sec1"},{...filing,evidence_id:"sec2"},
      {title:"公开报道",kind:"governed_web",evidence_id:"web",url:"https://example.org/news",known_at:report.as_of}] : [];
    return Response.json({data: {...report, schema_version:"3.1", view, series, sources, market:null,
      status:view === "market" ? "unavailable" : "ready", gaps:view === "market" ? ["market_display_not_granted"] : []}});
  });
  vi.stubGlobal("fetch",fetcher);
  const navigate = vi.fn();
  render(<Dashboard report={report} latest={1} view="memo" reader={<Body/>}
    navigate={navigate} ask={vi.fn()} onCreated={vi.fn()} onVersion={vi.fn()}/>);
  const strip = await screen.findByLabelText("跨周期核心快照");
  expect(within(strip).getAllByRole("button")).toHaveLength(6);
  const table = within(screen.getByTestId("bear_risks")).getByRole("table");
  expect(within(table).getAllByRole("row")).toHaveLength(6);
  const events = within(screen.getByTestId("catalysts")).getAllByRole("listitem");
  expect(events).toHaveLength(2);
  expect(events[0]).toHaveTextContent("公开报道");
  fireEvent.click(await screen.findByText("数据实验室导入日线 CSV"));
  expect(navigate).toHaveBeenCalledWith("lab");
  expect(new Set(fetcher.mock.calls.map(([path]) => path.split("?")[1]))).toEqual(new Set([
    "view=memo","view=overview","view=market&window=day","view=market&window=week",
    "view=fundamentals&window=fy","view=fundamentals&window=quarter","view=fundamentals&window=ttm",
  ]));
  fireEvent.click(screen.getByText("折叠内嵌图表"));
  expect(screen.queryByText("数据实验室导入日线 CSV")).toBeNull();
  expect(table).toBeVisible();
  fireEvent.click(within(table).getAllByRole("button")[0] as HTMLElement);
  expect(await screen.findByRole("combobox")).toHaveValue("sec1");
});

it("compares the anniversary closes, not the full history, and opens both original quotes", () => {
  const bars = ([["2021-01-01","10"],["2025-01-03","100.00"],["2026-01-05","112.345"]] as const)
    .map(([day,close]) => ({schema_version:"3.1" as const, day,close,open:close,high:close,low:close,volume:"1",
      known_at:report.as_of,incomplete:false,calculation_id:"b",event_ids:[],evidence_ids:["bar:"+day]}));
  const day: AnalysisPageV3 = {
    schema_version:"3.1", view:"market", series:[], status:"ready", gaps:[], sources:[], tables:[], columns:[], stats:[],
    session_id:report.session_id, version:1, material_id:null,lab_binding_id:null,calculation_id:null,formula:null,
    data_authenticity:report.data_authenticity,as_of:report.as_of,has_more:false,next_cursor:null,
    market:{schema_version:"3.1",bars,currency:"USD",subject_ref:subject,timezone:"America/New_York",
      source_id:"synthetic",interval:"day",adjustment:"raw",adjustment_version:"1"},
  };
  const openSource = vi.fn();
  render(<FinanceContext.Provider value={{sources:[],openSource}}>
    <MemoSnapshot report={report} pages={{day,week:undefined,overview:undefined,fy:undefined,quarter:undefined,ttm:undefined}}/>
  </FinanceContext.Provider>);
  fireEvent.click(screen.getByText("近 1 年 +12.34%"));
  expect(openSource).toHaveBeenCalledWith(["bar:2025-01-03","bar:2026-01-05"]);
});

it("lists ADR 20-F and 6-K filings in MemoTimeline and localizes v3.2 ADR/R&D/inventory gap tokens", () => {
  const openSource = vi.fn();
  const adrSources: AnalysisSourceV3[] = [
    { schema_version:"3.1", kind:"official_filing", source_id:"sec-edgar", evidence_id:"tsm-20f-1",
      title:"XNYS:TSM 20-F", locator:"Item 5", url:"https://www.sec.gov/Archives/edgar/data/1046179/20f.htm",
      disclosed_at:"2026-04-16T00:00:00Z", known_at:"2026-04-16T00:00:00Z", retrieved_at:"2026-04-16T00:00:00Z" },
    { schema_version:"3.1", kind:"official_filing", source_id:"sec-edgar", evidence_id:"tsm-20f-2",
      title:"XNYS:TSM 20-F", locator:"Item 18", url:"https://www.sec.gov/Archives/edgar/data/1046179/20f.htm",
      disclosed_at:"2026-04-16T00:00:00Z", known_at:"2026-04-16T00:00:00Z", retrieved_at:"2026-04-16T00:00:00Z" },
    { schema_version:"3.1", kind:"official_filing", source_id:"sec-edgar", evidence_id:"tsm-6k",
      title:"XNYS:TSM 6-K", locator:"Exhibit 99.1", url:"https://www.sec.gov/Archives/edgar/data/1046179/6k.htm",
      disclosed_at:"2026-07-18T00:00:00Z", known_at:"2026-07-18T00:00:00Z", retrieved_at:"2026-07-18T00:00:00Z" },
  ];
  render(<FinanceContext.Provider value={{ sources: adrSources, openSource }}>
    <MemoTimeline />
    <Gaps gaps={[
      "adr_ratio_unverified",
      "split_basis_unverified",
      "historical_split_series_unavailable",
      "source_unavailable rd",
      "source_unavailable inventory",
      "source_unavailable operating_margin",
      "source_unavailable rd_ratio",
      "source_unavailable us-eod-market",
    ]} />
  </FinanceContext.Provider>);
  const items = screen.getAllByRole("listitem");
  expect(items).toHaveLength(2);
  expect(items[0]).toHaveTextContent("SEC · 6-K");
  expect(items[0]).toHaveTextContent("XNYS:TSM 6-K");
  expect(items[1]).toHaveTextContent("SEC · 20-F");
  expect(items[1]).toHaveTextContent("XNYS:TSM 20-F");
  fireEvent.click(screen.getByRole("button", { name: "XNYS:TSM 20-F" }));
  expect(openSource).toHaveBeenCalledWith(["tsm-20f-1", "tsm-20f-2"]);

  expect(explain("adr_ratio_unverified")).toBe("ADR 存托股换算比未核验，暂不折算总市值与估值倍数");
  expect(screen.getByText("ADR 存托股换算比未核验，暂不折算总市值与估值倍数")).toBeVisible();
  expect(screen.getByText("历史拆股股本口径未完全对齐，对应区间不展示估值倍数")).toBeVisible();
  expect(screen.getByText("历史回测截点早于复权行情采集日，不回填未来复权序列")).toBeVisible();
  expect(screen.getByText("研发费用 · 暂无可用来源")).toBeVisible();
  expect(screen.getByText("存货 · 暂无可用来源")).toBeVisible();
  expect(screen.getByText("营业利润率 · 暂无可用来源")).toBeVisible();
  expect(screen.getByText("研发费用率 · 暂无可用来源")).toBeVisible();
  expect(screen.getByText("美股日线行情 · 暂无可用来源")).toBeVisible();

  expect(cleanTimelineText("【ecosystem_capex_competition】Alphabet CapEx ## 二、重点投入GPU ([abc.xyz](https://abc.xyz/ir)")).toBe(
    "产业链竞争 · Alphabet CapEx 二、重点投入GPU",
  );
  expect(cleanTimelineText("【bear_thesis_macro_policy】Federal Reserve |---|---| **加息：** 估值承压 ([investing.com](")).toBe(
    "风险与监管 · Federal Reserve 加息： 估值承压",
  );
});
