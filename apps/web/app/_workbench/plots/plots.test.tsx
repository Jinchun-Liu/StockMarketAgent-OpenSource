import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import type { AnalysisPageV3 } from "../financeTypes";
import { FinancePlots, MarketChart } from "./index";
import { panelsOf, type Palette, type Point, type Series } from "./model";
import { optionsFor } from "./options";

const mocks=vi.hoisted(()=>({
  dispose:vi.fn(),remove:vi.fn(),disconnect:vi.fn(),setOption:vi.fn(),addSeries:vi.fn(()=>({setData:vi.fn()})),
  markers:vi.fn(), on:vi.fn(), click:vi.fn(),
}));
vi.mock("echarts/core",()=>({use:vi.fn(),init:()=>({setOption:mocks.setOption,dispose:mocks.dispose,on:mocks.on})}));
vi.mock("lightweight-charts",()=>({
  ColorType:{Solid:"solid"},CandlestickSeries:"candles",HistogramSeries:"volume",LineSeries:"ma",
  createSeriesMarkers:mocks.markers,createChart:()=>({addSeries:mocks.addSeries,panes:()=>[],remove:mocks.remove,
    subscribeCrosshairMove:vi.fn(),subscribeClick:mocks.click,timeScale:()=>({fitContent:vi.fn()})}),
}));
const colors:Palette={blue:"#0054bc",red:"#c00",green:"#0a0",muted:"#667",surface:"#fff",line:"#ccc",ink:"#000"};
const point:Point={schema_version:"3.0",value:"0.000",chart_point_id:"p",series:"g",period:"2026-01-05",unit:"分",
  label:"盈利",is_missing:false,is_corrected:false,known_at:"2026-01-06T00:00:00Z",calculation_id:"c",evidence_ids:["a"],incomparable_reason:null};
const series:Series={schema_version:"3.1",panel_id:"peer_quality",plot:"radar",role:"value",subject_ref:"合成甲",
  metric_id:"score",label:"质量",window:"fy",unit:"分",points:[point]};
const page:AnalysisPageV3={schema_version:"3.1",view:"peers",series:[series],status:"ready",market:null,gaps:[],
  sources:[],tables:[],columns:[],stats:[],session_id:null,version:null,material_id:null,lab_binding_id:null,
  calculation_id:null,formula:null,data_authenticity:"synthetic_demo",as_of:"2026-01-06T00:00:00Z",has_more:false,next_cursor:null};

function observe() {
  vi.stubGlobal("ResizeObserver",class { observe=vi.fn(); disconnect=mocks.disconnect; });
}

it("keeps true zero distinct from a missing quality score in chart, tooltip and drilldown",async()=>{
  observe();
  const onPoint=vi.fn();
  const {unmount}=render(<FinancePlots page={{...page,series:[series,{...series,subject_ref:"合成乙",points:[
    {...point,chart_point_id:"b",value:null,is_missing:true,incomparable_reason:"资料不足"}]}]}} onPoint={onPoint}/>);
  fireEvent.click(screen.getByText(/等价数据表/));
  fireEvent.click(screen.getByText("0.000 分"));
  expect(onPoint).toHaveBeenCalledWith(point);
  expect(screen.getByText("未评分 · 资料不足")).toBeInTheDocument();
  await waitFor(()=>expect(mocks.setOption).toHaveBeenCalled(),{timeout:10000});
  const opts=mocks.setOption.mock.calls[0]?.[0];
  expect(opts.series[0].data.map((d:{value:number|null})=>d.value)).toEqual([0,null]);
  expect(opts.tooltip.formatter({data:opts.series[0].data[0]})).toContain("0.000 分");
  mocks.on.mock.calls[0]?.[1]({data:opts.series[0].data[0]});
  expect(onPoint).toHaveBeenCalledTimes(2);
  unmount();
  expect(mocks.disconnect).toHaveBeenCalled();
  expect(mocks.dispose).toHaveBeenCalled();
});

it("joins scatter dimensions by subject, period and series only",()=>{
  const x={...series,panel_id:"peer_growth_margin",plot:"scatter" as const,role:"x"};
  const y={...x,role:"y"};
  const b={...x,subject_ref:"合成乙"};
  expect(optionsFor([x,y,b,{...b,role:"y",points:[{...point,series:"different"}]}],colors)).toMatch(/两家/);
  expect(optionsFor([x,y,b,{...b,role:"y"}],colors)).toMatchObject({series:[{type:"scatter",data:[{value:[0,0]},{value:[0,0]}]}]});
});

it("mounts candles with a second pane, attributed events, MA switching and cleanup",async()=>{
  observe();
  const onPoint=vi.fn();
  const bar={schema_version:"3.1" as const,day:point.period,open:"1.00",high:"2.00",low:"1.00",close:"1.01",volume:"234",
    incomplete:false,known_at:page.as_of,calculation_id:"b",evidence_ids:["bar"],event_ids:["filing"]};
  const {unmount}=render(<MarketChart onPoint={onPoint} page={{...page,view:"market",series:[{...series,role:"ma5",plot:"ma"}],
    market:{schema_version:"3.1",bars:[bar],timezone:"Asia/Shanghai",source_id:"synthetic",subject_ref:"合成甲",currency:"CNY",
      interval:"day",adjustment:"raw",adjustment_version:"1"}}}/>);
  await waitFor(()=>expect(mocks.markers).toHaveBeenCalled());
  expect(mocks.addSeries).toHaveBeenCalledWith("volume",expect.anything(),1);
  expect(screen.getByRole("link")).toHaveAttribute("href","https://www.tradingview.com/");
  fireEvent.click(screen.getByText(/查看披露/));
  expect(onPoint).toHaveBeenCalledWith({...bar,evidence_ids:["filing"]});
  fireEvent.click(screen.getByRole("button",{name:"MA5"}));
  expect(screen.getByRole("button",{name:"MA5"})).toHaveAttribute("aria-pressed","false");
  unmount();
  expect(mocks.remove).toHaveBeenCalled();
});

it("keeps both overview axes drawable for new and historical panels",()=>{
  for (const legacy of [true,false]) {
    const items = ["百万USD","%","%","pp"].map((unit,i)=>({...series,unit,
      metric_id:String(i),panel_id:legacy ? "core" : i<2 ? "overview_scale" : "overview_profitability",
      plot:i===0 ? "bar" as const : "line" as const,role:i===1?"yoy":i===3?"delta_pp":"value"}));
    const panels=panelsOf({...page,view:"overview",series:items});
    expect(panels.map(p=>p.id)).toEqual(["overview_scale","overview_profitability"]);
    expect(optionsFor(panels[0]?.series ?? [],colors)).toMatchObject({
      yAxis:[{name:"百万USD"},{name:"%"}],series:[{type:"bar",yAxisIndex:0},{type:"line",yAxisIndex:1}]});
    expect(optionsFor(panels[1]?.series ?? [],colors)).toMatchObject({yAxis:[{name:"%"},{name:"pp"}]});
  }
});

it("labels both axes and all 25 Pearson cells with their actual coordinates",()=>{
  const labels=["open","high","low","close","volume"];
  const matrix=labels.map(row=>({...series,panel_id:"lab_correlation",plot:"heatmap" as const,label:row,
    points:labels.map(period=>({...point,period,series:row,value:period===row ? "1" : "-0.25"}))}));
  expect(optionsFor(matrix,colors)).toMatchObject({
    xAxis:{data:labels},yAxis:{data:labels,inverse:true},
    series:[{label:{show:true},data:labels.flatMap((_,y)=>labels.map((_,x)=>({value:[x,y,x===y?1:-0.25]})))}],
  });
});

it("shows recent fiscal years and groups measured quality by issuer without inventing scores",()=>{
  const peers=["NVDA","AMD"].map(ticker=>({...series,subject_ref:"XNAS:"+ticker,plot:"bar" as const,
    points:[2022,2023,2024,2025].map(year=>({...point,period:year+"-01-01/"+year+"-12-31"}))}));
  expect(optionsFor(peers.map(s=>({...s,panel_id:"peer_metrics"})),colors)).toMatchObject({
    yAxis:{data:["NVDA · FY2023","NVDA · FY2024","NVDA · FY2025","AMD · FY2023","AMD · FY2024","AMD · FY2025"]}});
  const quality=peers.flatMap(s=>[s,{...s,metric_id:"margin",label:"毛利率稳定性",unit:"pp"},
    {...s,metric_id:"valuation",points:s.points.map(p=>({...p,value:null,is_missing:true}))}]);
  expect(optionsFor(quality,colors)).toMatchObject({yAxis:{data:["NVDA · FY2025","AMD · FY2025"]},
    series:[{type:"bar",data:[{value:0},{value:0}]},{type:"bar",name:"毛利率稳定性 · pp",xAxisIndex:1}]});
});

it("opens all evidence for one filing from a single market button",async()=>{
  observe();
  const open=vi.fn();
  const sources=["a","b"].map(evidence_id=>({schema_version:"3.1" as const,evidence_id,source_id:"sec-edgar",
    title:"NVDA 10-Q",url:"https://www.sec.gov/report",locator:"table",kind:"official_filing" as const,
    disclosed_at:page.as_of,known_at:page.as_of,retrieved_at:page.as_of}));
  const bar={schema_version:"3.1" as const,day:point.period,open:"1",high:"2",low:"1",close:"1",volume:"2",
    incomplete:false,known_at:page.as_of,calculation_id:"b",evidence_ids:["bar"],event_ids:["a","b"]};
  render(<MarketChart onPoint={vi.fn()} onDisclosure={open} page={{...page,sources,view:"market",
    market:{schema_version:"3.1",bars:[bar],timezone:"America/New_York",source_id:"csv",subject_ref:"XNAS:NVDA",currency:"USD",
      interval:"day",adjustment:"raw",adjustment_version:"1"}}}/>);
  fireEvent.click(screen.getByRole("button",{name:/NVDA 10-Q/}));
  expect(open).toHaveBeenCalledWith(["a","b"]);
});

it("assigns readable Chinese panel titles to v3.2 US market summary, risk and valuation series",()=>{
  const panels = panelsOf({
    ...page, view:"market", series:[
      {...series, panel_id:"risk", metric_id:"drawdown", label:"回撤", unit:"%", plot:"area"},
      {...series, panel_id:"risk", metric_id:"volatility", label:"滚动年化波动率", unit:"%", plot:"line"},
      {...series, panel_id:"valuation", metric_id:"market_cap", label:"总市值", unit:"百万USD", plot:"line"},
      {...series, panel_id:"valuation", metric_id:"pe_ttm", label:"市盈率(PE-TTM)", unit:"倍", plot:"line"},
      {...series, panel_id:"valuation", metric_id:"ps_ttm", label:"市销率(PS-TTM)", unit:"倍", plot:"line"},
      {...series, panel_id:"market_summary", metric_id:"simple_return", label:"简单收益率", unit:"%", plot:"table", role:"summary"},
      {...series, panel_id:"valuation_summary", metric_id:"pe_percentile_5y", label:"PE-TTM历史分位", unit:"%", plot:"table", role:"summary"},
    ],
  });
  expect(panels.map(p=>p.title)).toEqual([
    "历史回撤", "回撤与波动率", "历史总市值", "历史市值与估值通道", "区间行情统计", "五年估值分位统计",
  ]);
  const peerPanels = panelsOf({...page, view:"peers", series:[
    {...series, panel_id:"valuation", metric_id:"pe", label:"滚动市盈率", unit:"倍", plot:"table"},
  ]});
  expect(peerPanels.map(p=>p.title)).toEqual(["估值条件与财历对齐"]);
});
