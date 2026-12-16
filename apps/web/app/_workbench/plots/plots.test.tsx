import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import type { AnalysisPageV3 } from "../financeTypes";
import { FinancePlots, MarketChart } from "./index";
import { type Palette, type Point, type Series } from "./model";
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
