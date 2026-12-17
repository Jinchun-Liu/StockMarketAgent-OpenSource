import type { EChartsCoreOption } from "echarts/core";
import { numberOf, raw, rowsOf, type Series, type Row, type Palette, type Point } from "./model";

export type Datum = { value: number | number[] | null; point: Point; name: string; tip: string };
const unique = <T,>(items: T[]) => [...new Set(items)];
const tip = ({series,point}: Row) => [series.subject_ref, point.period, series.label, point.label, raw(point)].filter(Boolean).join("  ");
function datum(row: Row, value: Datum["value"] = numberOf(row.point)): Datum {
  return { name: row.point.label, point: row.point, tip: tip(row), value };
}

function peerLabel({series, point}: Row) {
  const end = point.period.split("/").at(-1) ?? point.period;
  const period = /^\d{4}-\d{2}-\d{2}$/.test(end)
    ? series.window === "fy" ? "FY" + end.slice(0,4) : end.slice(0,7)
    : end;
  return [series.subject_ref.split(":").at(-1), period].join(" · ");
}

function paired(rows: Row[]) {
  const matches = (r: Row) => JSON.stringify([r.series.subject_ref, r.point.period, r.point.series]);
  const ys = new Map(rows.filter(r => r.series.role === "y").map(r => [matches(r), r]));
  return rows.filter(r => r.series.role === "x").flatMap(x => {
    const y = ys.get(matches(x));
    if (!y) return [];
    const a = numberOf(x.point), b = numberOf(y.point);
    return a === null || b === null ? [] : [{ ...datum(x, [a,b]), name: peerLabel(x), subject:x.series.subject_ref,
      tip: tip(x) + "\n" + tip(y) }];
  });
}

export function optionsFor(input: Series[], colors: Palette, tree = false): EChartsCoreOption | string {
  const first = input[0];
  if (!first) return "当前窗口无可绘制数据";
  const { plot, panel_id: id } = first;
  const rows = rowsOf(input);
  const {blue,green,red,muted,surface,ink,line} = colors;
  const axis = { axisLabel: { color: muted, hideOverlap: true }, axisLine: { lineStyle: {color: line} },
    splitLine: { lineStyle: {color: line, opacity: 0.6} }, nameTextStyle: {color: muted} };
  const value = { ...axis, type:"value" };
  const category = (data:string[]) => ({ ...axis, type:"category", data, splitLine:{show:false},
    axisLabel:{color:muted, hideOverlap:true, width:88, overflow:"truncate"} });
  const base = {
    color:[blue, green, "#cd8433", "#8776ca", "#479fbd", red], animation:false,
    textStyle:{color:ink}, legend:{type:"scroll", textStyle:{color:ink}, pageTextStyle:{color:ink}, top:0},
    grid:{top:54, left:10, right:15, bottom:32, containLabel:true},
    tooltip:{trigger:"item", confine:true, backgroundColor:surface, borderColor:line, textStyle:{color:ink},
      renderMode:"richText", formatter:({data}:{data?:Datum}) => data?.tip ?? ""},
  };
  if (!rows.some(r => numberOf(r.point) !== null)) return "暂无可比数值，详见原表";
  if (plot === "spark") return {...base, legend:{show:false}, grid:{top:5,right:4,bottom:5,left:4},
    xAxis:{type:"category", show:false}, yAxis:{type:"value", scale:true, show:false},
    series:[{type:"line",showSymbol:false, areaStyle:{opacity:0.12}, data:rows.map(r=>datum(r))}]};
  if (plot === "donut" || plot === "treemap") {
    if (rows.some(r => (numberOf(r.point) ?? -1) < 0)) return "构成含负项或缺口，请核对原表";
    const data = rows.map(r=>datum(r));
    return {...base, series:[tree ? {type:"treemap", top:35, bottom:0, roam:false, nodeClick:false, breadcrumb:{show:false}, data}
      : {type:"pie", radius:["39%","66%"], center:["50%","56%"], stillShowZeroSum:false, label:{color:ink},data}]};
  }
  if (plot === "waterfall") {
    if (rows.some(r => numberOf(r.point) === null)) return "桥接项不完整，请核对原表";
    // Only the invisible offset is accumulated. Visible bars retain the published contribution and endpoints.
    let offset=0;
    const offsets:number[]=[];
    const data=rows.map(r=>{
      const total=["start","end"].includes(r.series.role);
      offsets.push(total ? 0 : offset);
      const height=Number(r.point.value);
      offset=total ? height : offset+height;
      return {...datum(r), itemStyle:{color: total ? blue : r.series.role==="residual" ? muted : height<0 ? red : green}};
    });
    const stack={type:"bar",stack:"bridge",stackStrategy:"all"};
    return {...base, xAxis:category(rows.map(r=>r.point.label)), yAxis:value, series:[
      {...stack,data:offsets,silent:true,itemStyle:{color:"transparent"}}, {...stack,data}]};
  }
  if (plot === "scatter") {
    const data=paired(rows);
    if (new Set(data.map(d=>d.subject)).size < 2) return "至少需要两家具有可比增速和利润率的公司";
    return {...base,xAxis:{...value,name:"营收同比",nameLocation:"middle",nameGap:23},yAxis:{...value,name:"净利率"},
      series:[{type:"scatter",symbolSize:14,data,label:{show:true,position:"top",color:ink,formatter:"{b}"},
        markLine:{silent:true,symbol:"none",label:{show:false},data:[{xAxis:0},{yAxis:0}]}}]};
  }
  if (plot === "heatmap") {
    // Pre-v3.1 polish snapshots used the issuer and column ID as coordinates.
    const names = new Map(input.map(s=>[s.metric_id,s.label]));
    const column = ({point,series}:Row) => point.series===series.subject_ref
      ? names.get(point.period) ?? point.period : point.period;
    const row = ({point,series}:Row) => !point.series || point.series===series.subject_ref ? series.label : point.series;
    const xs=unique(rows.map(column)), ys=unique(rows.map(row));
    return {...base,xAxis:{...category(xs),axisLabel:{color:muted,interval:0,rotate:xs.length>5 ? 45 : 0}},
      yAxis:{...category(ys),inverse:true},
      visualMap:{show:false,min:-1,max:1,inRange:{color:[red,surface,blue]}},
      series:[{type:"heatmap", label:{show:true,formatter:({value}:{value:number[]})=>value[2]?.toFixed(2),
        color:ink,backgroundColor:surface,padding:[1,2]}, data:rows.flatMap(r=>{
        const v=numberOf(r.point);
        return v===null ? [] : [datum(r,[xs.indexOf(column(r)),ys.indexOf(row(r)),v])];
      })}]};
  }
  if (plot==="boxplot") {
    const data=input.flatMap(s=>{
      if(s.points.length!==5 || s.points.some(p=>numberOf(p)===null)) return [];
      const group=rowsOf([s]);
      return group[0] ? [{...datum(group[0],s.points.map(p=>Number(p.value))),tip:group.map(tip).join("\n")}] : [];
    });
    if (data.length!==input.length) return "五数摘要不完整，详见原表";
    return {...base,xAxis:category(input.map(s=>s.label)),yAxis:value,series:[{type:"boxplot",data}]};
  }
  if (id==="peer_metrics" || id==="peer_quality" || id==="lab_category" || plot==="radar") {
    if (id==="lab_category") return {...base,xAxis:value,yAxis:category(rows.map(r=>r.point.label)),
      series:[{type:"bar",barMaxWidth:21,data:rows.map(r=>datum(r))}]};
    const quality = id==="peer_quality" || plot==="radar";
    const recent = input.flatMap(series => {
      const last = series.points.findLastIndex(p=>numberOf(p)!==null);
      const end = last<0 ? series.points.length : last+1;
      return series.points.slice(Math.max(0,end-(quality ? 1 : 3)),end).map(point=>({series,point}));
    });
    const categories = unique(recent.map(peerLabel));
    const measured = recent.filter(r=>numberOf(r.point)!==null);
    const metrics = unique(measured.map(r=>r.series.metric_id));
    const units = unique(measured.map(r=>r.series.unit));
    return {...base,xAxis:units.map(name=>({...value,name})),
      yAxis:{...category(categories),axisLabel:{color:muted,interval:0}},
      series:metrics.map(metric=>{
        const values = recent.filter(r=>r.series.metric_id===metric);
        const byIssuer = new Map(values.map(r=>[peerLabel(r),r]));
        const s = values[0]?.series;
        return {type:"bar",name:s?.label + (quality ? " · " + s?.unit : ""),barMaxWidth:21,xAxisIndex:units.indexOf(s?.unit ?? ""),
          data:categories.map(label=>{
            const row=byIssuer.get(label);
            return row ? datum(row) : null;
          })};
      })};
  }
  const binKeys = id==="calibration" && unique(rows.map(r=>r.point.series)).length>1;
  const key = (p:Point) => binKeys ? p.series ?? p.period : plot==="histogram" ? p.label : p.period;
  // Preserve separate rows sharing a trade date. They are independent observations, never summed.
  const lines = input.flatMap(s=>{
    if (unique(s.points.map(key)).length===s.points.length) return [s];
    const groups = new Map<string,Series>();
    for (const point of s.points) {
      const dim = point.series ?? point.label;
      const group = groups.get(dim) ?? {...s,label:s.label+" · "+dim,points:[]};
      group.points.push(point);
      groups.set(dim,group);
    }
    return [...groups.values()];
  });
  if (lines.some(s=>unique(s.points.map(key)).length!==s.points.length)) return "期间与分组重复，请逐行核对原表";
  const periods=unique(rows.map(r=>key(r.point)));
  if (periods.every(p=>/^\d{4}-\d{2}-\d{2}$/.test(p))) periods.sort();
  const valuation = input.every(s=>s.panel_id==="valuation" && ["pe_ttm","ps_ttm"].includes(s.metric_id));
  const measure = (s:Series) => valuation ? s.label+" ("+s.unit+")" : s.unit;
  const units=unique(input.map(measure));
  if (units.length>2) return "涉及多个不同量纲，请按单位核对原表";
  const zoom=periods.length>16;
  const fiscal = first.window==="fy" && periods.every(p=>/^\d{4}-\d\d-\d\d\/\d{4}-\d\d-\d\d$/.test(p));
  const axisPeriods = fiscal ? periods.map(p=>"FY"+p.slice(11,15)) : periods;
  return {...base,xAxis:category(axisPeriods),yAxis:units.map(name=>({...value,name})),
    ...(zoom && {tooltip:{...base.tooltip,trigger:"axis",formatter:(items:{data?:Datum}[])=>
      items.map(item=>item.data?.tip).filter(Boolean).join("\n")}}),
    ...(zoom && {dataZoom:[{type:"inside"},{type:"slider",height:17,bottom:2,showDetail:false}]}),
    series:lines.map(s=>{
      const points = new Map(s.points.map(point=>[key(point),point]));
      const median = s.median && numberOf(s.median);
      return {type:["bar","histogram"].includes(s.plot) ? "bar" : "line",
        ...(median!=null && {markLine:{silent:true,symbol:"none",lineStyle:{type:"dashed"},
          label:{show:false},data:[{yAxis:median}]}}),
        name:s.label + (s.role==="yoy" ? "同比" : s.role==="delta_pp" ? "变动" : ""), yAxisIndex:units.indexOf(measure(s)), connectNulls:false, barMaxWidth:36,
        ...(s.plot==="histogram" && {barCategoryGap:"0%"}), ...(s.plot==="area" && {areaStyle:{opacity:0.16}}),
        data:periods.map(period=>{const point=points.get(period);return point ? datum({series:s,point}) : null;})};
    })};
}
