import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { useState } from "react";
import { Dashboard } from "./Dashboard";
import { Calibration } from "./Calibration";
import { Terminal, peerQuestion } from "./Terminal";
import { calibrationAccept, type View, type Report } from "./financeTypes";
import type { Bootstrap } from "./shared";

const report = {
  session_id:"research", version:2, as_of:"2026-12-01T00:00:00Z", data_authenticity:"dev_only_unverified",
  subjects:[{display_name:"英伟达",ref:"XNAS:NVDA"}],
  summary_30s:{headline:"利润增长",core_answer:"现金流仍需观察",counter_evidence_or_gap:"费用上升"},
} as Report;
const base = {
  schema_version:"3.1", status:"ready", as_of:report.as_of, session_id:report.session_id,
  data_authenticity:report.data_authenticity,version:2,market:null,series:[],sources:[],stats:[],gaps:[],next_cursor:null,
};
const point = {label:"营收", chart_point_id:"r", value:"100.0000", unit:"USD", period:"FY25",
  calculation_id:"r/fy",evidence_ids:["sec:1"], is_missing:false};
const reply = (data:unknown) => Response.json({data});
function show(view:View) {
  const onVersion = vi.fn(), ask = vi.fn();
  function Study() {
    const [active, navigate] = useState(view);
    return <Dashboard view={active} report={report} reader={<p>报告正文</p>} latest={3}
      onVersion={onVersion} onCreated={vi.fn()} navigate={navigate} ask={ask}/>;
  }
  render(<Study/>);
  return {onVersion,ask};
}

describe("财经Agent dashboard", () => {
  it("opens the unquoted subject in the upload form without fabricating market bars", async () => {
    const fetcher = vi.fn(async (url:string) => url.includes("/materials") ? reply({items:[]}) :
      reply({...base,view:url.includes("view=market") ? "market" : "lab",status:"unavailable",gaps:["market_display_not_granted 无授权"]}));
    vi.stubGlobal("fetch",fetcher);
    show("market");
    fireEvent.click(await screen.findByText("导入 CSV/XLSX 日线数据解锁 K 线与回撤分析"));
    expect(await screen.findByText(/导入与分析.*英伟达 XNAS:NVDA/)).toBeVisible();
    expect(fetcher.mock.calls[0]?.[0]).toMatch(/results\/2\/analyses\?view=market&window=day$/);
  });
  it("preserves decimal precision, trace and version when opening a KPI", async () => {
    const fetcher = vi.fn(async (path:string) => path.includes("view=trace") ?
      reply({...base,view:"trace",calculation_id:"r/fy",formula:"identity.v1"}) :
      path.includes("/evidence/") ? reply({evidence_id:"sec:1",section_path:["Item 2"],revision_chain:[],excerpt:"原始披露"}) :
      reply({...base,view:"overview",series:[{panel_id:"income",metric_id:"revenue",label:"营收",role:"value",
        subject_ref:"XNAS:NVDA",plot:"spark",points:[point]}]}));
    vi.stubGlobal("fetch",fetcher);
    const {onVersion} = show("overview");
    fireEvent.click(await screen.findByText("100.0000 USD"));
    expect(await screen.findByText("identity.v1")).toBeVisible();
    expect(await screen.findByText("原始披露")).toBeVisible();
    expect(fetcher.mock.calls.map(c=>c[0])).toContain("/api/v3/research-sessions/research/evidence/sec%3A1?version=2");
    fireEvent.click(screen.getByLabelText("关闭窗口"));
    fireEvent.click(screen.getByText("报告 v1"));
    expect(onVersion).toHaveBeenCalledWith(1);
  });
  it("keeps legacy reports readable", async () => {
    vi.stubGlobal("fetch",vi.fn(async () => reply({...base,view:"fundamentals",status:"unavailable",gaps:["legacy_snapshot_absent"]})));
    show("fundamentals");
    expect(await screen.findByText("报告正文")).toBeVisible();
  });
  it("rejects a mismatched fiscal period", async () => {
    vi.stubGlobal("fetch",vi.fn(async () => reply({...base,view:"fundamentals",series:[{window:"ttm"}]})));
    show("fundamentals");
    expect(await screen.findByRole("alert")).toHaveTextContent("不一致");
  });
  it("accepts TTM valuation alongside FY peer metrics", async () => {
    const series = [
      {panel_id:"peer_metrics", metric_id:"revenue", window:"fy", label:"同行营收"},
      {panel_id:"valuation", metric_id:"pe", window:"ttm", label:"滚动市盈率"},
    ].map(s => ({...s, plot:"table", role:"value", subject_ref:"XNAS:NVDA", points:[{...point,label:s.label}]}));
    vi.stubGlobal("fetch",vi.fn(async () => reply({...base,view:"peers",series})));
    show("peers");
    expect(await screen.findByText("滚动市盈率")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });
  it.each([["peer_metrics", "ttm"], ["valuation", "quarter"]])(
    "rejects unrelated peer window mismatches %s / %s", async (panel_id, window) => {
      vi.stubGlobal("fetch", vi.fn(async () => reply({...base,view:"peers",series:[{panel_id, window}]})));
      show("peers");
      expect(await screen.findByRole("alert")).toHaveTextContent("不一致");
    },
  );
  it("rejects a cross-version market page", async () => {
    vi.stubGlobal("fetch",vi.fn(async () => reply({...base,view:"market",version:1})));
    show("market");
    expect(await screen.findByRole("alert")).toHaveTextContent("不一致");
  });
  it("prefills peer research and switches the fiscal window", async () => {
    const fetcher = vi.fn(async () => reply({...base,view:"peers"}));
    vi.stubGlobal("fetch",fetcher);
    const {ask} = show("peers");
    fireEvent.click(screen.getByText("比较 NVDA、AMD 与 INTC"));
    expect(ask).toHaveBeenCalledWith(peerQuestion);
    fireEvent.mouseDown(screen.getByText("单季"),{button:0});
    await waitFor(()=>expect(fetcher.mock.calls.flat().join()).toContain("window=quarter"));
  });
  it("sends the calibration media type without list pagination and accepts old lists", async () => {
    const fetcher = vi.fn(async (path:string,init:RequestInit) => {
      expect(new Headers(init.headers).get("Accept")).toBe(calibrationAccept);
      expect(path).toBe("/api/v3/hypotheses?cohort=synthetic_demo&view=verified");
      return reply({items:[]});
    });
    vi.stubGlobal("fetch",fetcher);
    render(<Calibration view="verified">旧版校准</Calibration>);
    expect(await screen.findByText("旧版校准")).toBeVisible();
  });
  it("exposes all seven destinations and protects Chinese composition in command search", async () => {
    const ask = vi.fn();
    render(<Terminal data={{display_name:"研究员"} as Bootstrap} active="memo" dark={false}
      toggle={vi.fn()} navigate={vi.fn()} ask={ask}/>);
    for (const name of ["总览看板","智能投研","财务分析","量价图表","同行估值","数据实验室","跟踪与复盘"]) {
      expect(screen.getByRole("button",{name})).toBeVisible();
    }
    fireEvent.keyDown(window,{key:"k",ctrlKey:true});
    const input = await screen.findByRole("combobox");
    fireEvent.compositionStart(input);
    fireEvent.keyDown(input,{key:"Enter"});
    expect(ask).not.toHaveBeenCalled();
    fireEvent.compositionEnd(input);
    fireEvent.keyDown(input,{key:"ArrowDown"});
    fireEvent.keyDown(input,{key:"Enter"});
    expect(ask).toHaveBeenCalledWith("NVDA 英伟达");
  });
});

it("localizes missing values and switches between facts from the same disclosure",async()=>{
  const sources=["sec:1","sec:2"].map(evidence_id=>({evidence_id,source_id:"sec-edgar",
    title:"NVDA 10-Q",url:null,locator:"table",disclosed_at:report.as_of,known_at:report.as_of,retrieved_at:report.as_of}));
  vi.stubGlobal("fetch",vi.fn(async (path:string)=>path.includes("/evidence/") ?
    reply({evidence_id:"sec:1",section_path:["Item 2"],revision_chain:[],excerpt:"原始披露"}) :
    reply({...base,view:"overview",sources,gaps:["source_unavailable assets","not_applicable"],series:[
      {panel_id:"overview_spark",metric_id:"fcf",label:"自由现金流",role:"value",subject_ref:"XNAS:NVDA",
        plot:"spark",points:[{...point,value:null,is_missing:true,incomparable_reason:"source_unavailable"}]}]})));
  show("overview");
  expect(await screen.findByText("暂无数据")).toBeVisible();
  expect(screen.getByText("资产总额 · 暂无可用来源")).toBeVisible();
  expect(screen.queryByText(/source_unavailable|not_applicable/)).toBeNull();
  fireEvent.click(screen.getByRole("button",{name:/NVDA 10-Q/}));
  const select=await screen.findByRole("combobox",{name:/原始证据/});
  fireEvent.change(select,{target:{value:"sec:2"}});
  expect(select).toHaveValue("sec:2");
});
