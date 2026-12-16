import { expect, it } from "vitest";
import { optionsFor } from "./options";
import type { Point, Series } from "./model";

const colors={blue:"#0054bc",red:"#c00",green:"#0a0",muted:"#667",surface:"#fff",line:"#ccc",ink:"#000"};
function observation(key:string, value:string|null, period="2026-01-01"): Point {
  return {schema_version:"3.0",chart_point_id:key,series:key,label:key,value,period,unit:"USD",known_at:null,
    is_missing:value===null,is_corrected:false,evidence_ids:[],calculation_id:null,incomparable_reason:value===null?"数据缺失":null};
}
const line:Series={schema_version:"3.1",panel_id:"lab_trend",plot:"line",role:"value",subject_ref:"合成示例",
  metric_id:"value",label:"金额",unit:"USD",window:"sample",points:[]};

it("does not aggregate or overwrite multiple reported dimensions for one date",()=>{
  const points=[observation("甲","12.300"),observation("乙","11.000"),observation("甲",null,"2026-01-02")];
  expect(optionsFor([{...line,points}],colors)).toMatchObject({
    series:[{data:[{value:12.3},{value:null}]},{data:[{value:11},null]}],
  });
});
it("uses the published cash-flow endpoint and keeps signed residuals",()=>{
  const bridge=(role:string,amount:string)=>({...line,panel_id:"profit_to_cash",plot:"waterfall" as const,
    role,points:[observation(role,amount)]});
  const output=optionsFor([bridge("start","7.10"),bridge("contribution","2.50"),
    bridge("residual","-1.40"),bridge("end","8.20")],colors);
  expect(output).toMatchObject({series:[{data:[0,7.1,9.6,0]},
    {data:[{value:7.1},{value:2.5},{value:-1.4},{point:{value:"8.20"}}]}]});
});
it("does not draw negative or unreported segments as proportions",()=>{
  expect(optionsFor([{...line,plot:"donut",points:[observation("冲销","-8.00")]}],colors)).toMatch(/原表/);
});
it("retains empty calibration bins and raw Brier values",()=>{
  const points=["0.112300",null,"0.09",null,"0.001"].map((value,index)=>observation("bin"+index,value));
  expect(optionsFor([{...line,panel_id:"calibration",points,metric_id:"brier"}],colors)).toMatchObject({
    xAxis:{data:["bin0","bin1","bin2","bin3","bin4"]},
    series:[{connectNulls:false,data:[{point:{value:"0.112300"}},{value:null},{value:0.09},{value:null},{value:0.001}]}],
  });
});
