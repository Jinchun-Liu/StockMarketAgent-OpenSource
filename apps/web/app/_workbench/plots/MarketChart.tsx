"use client";
import { useEffect, useMemo, useRef, useState } from "react";
import { filings } from "../financePresentation";
import { formatDisplayNumber } from "../MemoClaim";
import { numberOf, paletteOf, raw, type PlotProps, type Series } from "./model";
import type { UTCTimestamp } from "lightweight-charts";
import type { PriceBarV3 } from "../financeTypes";
import styles from "./plots.module.css";

const time = (day:string) => (Date.parse(day+"T00:00:00Z") / 1000) as UTCTimestamp;
const counts=["ma5","ma20","ma50","ma60","ma200"];
// Older snapshots identify the window in role, newer ones use role=overlay.
const maKey=(s:Series)=>counts.includes(s.role) ? s.role : s.metric_id;
const maColor=(key:string,blue:string)=>({
  ma5:"#588179",ma20:blue,ma50:"#bf7d21",ma60:"#a45d79",ma200:"#8966bf",
}[key] ?? blue);
const fields=["open","high","low","close","volume"] as const;
const labels=["开","高","低","收","量"];

export function MarketChart({page,onPoint,onDisclosure,withDrawdown=false}:PlotProps & {onDisclosure?:(ids:string[])=>void;withDrawdown?:boolean}) {
  const node=useRef<HTMLDivElement>(null);
  const [active,setActive]=useState(withDrawdown ? ["ma20","ma50","ma200"] : counts);
  const [hover,setHover]=useState<PriceBarV3>();
  const [error,setError]=useState(false);
  const [start,setStart]=useState(0);
  const market=page.market;
  const drawdown=withDrawdown ? page.series.find(s=>s.metric_id==="drawdown" && s.subject_ref===market?.subject_ref) : undefined;
  useEffect(()=>{
    const el=node.current;
    if(!market || !el) return;
    const {bars}=market;
    let closed=false;
    let dispose: (()=>void) | undefined;
    import("lightweight-charts").then(tv=>{
      if(closed) return;
      const colors=paletteOf(el);
      const layout=()=>({background:{type:tv.ColorType.Solid,color:paletteOf(el).surface},textColor:paletteOf(el).muted});
      const chart=tv.createChart(el,{layout:layout(),width:el.clientWidth,height:el.clientHeight,
        grid:{horzLines:{color:colors.line},vertLines:{visible:false}},timeScale:{borderVisible:false}});
      const resize=new ResizeObserver(()=>chart.resize(el.clientWidth,el.clientHeight));
      const theme=new MutationObserver(()=>chart.applyOptions({layout:layout(),grid:{horzLines:{color:paletteOf(el).line}}}));
      dispose=()=>{theme.disconnect();resize.disconnect();chart.remove();};
      const root=el.closest(".wb");
      if(root) theme.observe(root,{attributes:true,attributeFilter:["data-theme"]});
      resize.observe(el);
      const candles=chart.addSeries(tv.CandlestickSeries,{upColor:colors.red,downColor:colors.green,
        wickUpColor:colors.red,wickDownColor:colors.green,borderVisible:false});
      candles.setData(bars.map(b=>({time:time(b.day),open:Number(b.open),high:Number(b.high),low:Number(b.low),close:Number(b.close)})));
      // Panes share the chart's time scale, zoom, and crosshair.
      if(drawdown) {
        const area=chart.addSeries(tv.AreaSeries,{lineColor:colors.red,topColor:"rgba(176,74,84,0.03)",
          bottomColor:"rgba(176,74,84,0.28)",invertFilledArea:true,priceFormat:{type:"percent"},
          lineWidth:2,priceLineVisible:false,title:"回撤"},1);
        const byDay=new Map(drawdown.points.map(p=>[p.period,numberOf(p)]));
        area.setData(bars.map(b=>{
          const value=byDay.get(b.day);
          return value==null ? {time:time(b.day)} : {time:time(b.day),value};
        }));
      } else if(!withDrawdown) {
        const volume=chart.addSeries(tv.HistogramSeries,{priceFormat:{type:"volume"},color:colors.blue},1);
        volume.setData(bars.map(b=>({time:time(b.day),value:Number(b.volume)})));
      }
      chart.panes()[1]?.setStretchFactor(drawdown ? 0.42 : 0.3);
      for(const series of page.series) {
        if(series.subject_ref!==market.subject_ref || !active.includes(maKey(series))) continue;
        const ma=chart.addSeries(tv.LineSeries,{color:maColor(maKey(series),colors.blue),
          priceLineVisible:false,lastValueVisible:false,lineWidth:2});
        ma.setData(series.points.map(p=>{
          const value=numberOf(p);
          return value===null ? {time:time(p.period)} : {time:time(p.period),value};
        }));
      }
      tv.createSeriesMarkers(candles,bars.filter(b=>b.event_ids.length).map(b=>({
        time:time(b.day),position:"aboveBar",color:colors.blue,shape:"circle",text:"披露",
      })));
      const byTime=new Map(bars.map(b=>[time(b.day),b]));
      chart.subscribeCrosshairMove(e=>setHover(byTime.get(e.time as UTCTimestamp)));
      chart.subscribeClick(e=>{
        const b=byTime.get(e.time as UTCTimestamp);
        if(drawdown && e.paneIndex===1) {
          const point=drawdown.points.find(p=>p.period===b?.day);
          if(point) onPoint(point);
          return;
        }
        if(b) onPoint(b.event_ids.length ? {...b,evidence_ids:[...b.event_ids,...b.evidence_ids]} : b);
      });
      chart.timeScale().fitContent();
      setError(false);
    }).catch(()=>{
      if(!closed) {dispose?.();dispose=undefined;setError(true);}
    });
    return ()=>{closed=true;dispose?.();};
  },[active,market,page.series,onPoint,drawdown,withDrawdown]);
  const events=useMemo(()=>{
    const groups = new Map(filings(page.sources).flatMap(group=>group.ids.map(id=>[id,group] as const)));
    const displayed = new Set<string>();
    return (market?.bars ?? []).flatMap(bar=>bar.event_ids.flatMap(id=>{
      const filing = groups.get(id);
      const key = filing?.key ?? id;
      if (displayed.has(key)) return [];
      displayed.add(key);
      const title=filing?.title ?? page.sources.find(s=>s.evidence_id===id)?.title ?? "查看披露";
      return [{bar,key,title,date:filing?.date ?? bar.day,ids:filing?.ids ?? [id]}];
    }));
  },[market,page.sources]);
  if(!market) return null;
  const {bars}=market;
  const disclosures=<div className={styles.tools}>{events.map(({bar,key,date,title,ids})=>
    <button type="button" key={key} onClick={()=>onDisclosure ? onDisclosure(ids) :
      onPoint({...bar,evidence_ids:ids})}>{date} · {title}</button>
  )}</div>;
  const current=(hover && bars.includes(hover)) ? hover : bars.at(-1);
  const averages=page.series.filter(s=>s.subject_ref===market.subject_ref && counts.includes(maKey(s)));
  const indicators=drawdown ? [...averages,drawdown] : averages;
  const name=(s:Series)=>s===drawdown ? "回撤" : maKey(s).toUpperCase();
  const offset=start<bars.length ? start : 0;
  return <figure className={styles.panel} data-chart="ohlcv">
    <figcaption>{market.subject_ref} · {market.interval==="day"?"日线":"周线"} · {market.currency}</figcaption>
    <small>{market.source_id} · {market.timezone} · {market.adjustment==="raw"?"不复权":"拆股复权"} {market.adjustment_version}</small>
    <div className={styles.tools}>{counts.filter(key=>averages.some(s=>maKey(s)===key)).map(key=><button key={key} type="button"
      style={{borderBottomColor:active.includes(key)?maColor(key,"var(--blue)"):"transparent",borderBottomWidth:2}}
      aria-pressed={active.includes(key)} onClick={()=>setActive(active.includes(key)?active.filter(k=>k!==key):[...active,key])}>{key.toUpperCase()}</button>)}</div>
    {current && <div className={styles.ticker}>{current.day} {current.incomplete && "未完成"}{" "}
      {fields.map((k,i)=><span key={k}>{labels[i]} {formatDisplayNumber(current[k])} </span>)}
      {indicators.filter(s=>s===drawdown || active.includes(maKey(s))).map(s=>{
        const p=s.points.find(p=>p.period===current.day);
        return <span key={maKey(s)}>{name(s)} {p ? (p.value != null ? formatDisplayNumber(p.value) + (p.unit ? " " + p.unit : "") : raw(p)) : "—"} </span>;
      })}
    </div>}
    {withDrawdown && !drawdown && <small>此期间暂无回撤序列</small>}
    <div ref={node} className={styles.market} aria-hidden="true" hidden={error} />
    {error && <p role="status">量价图暂不可用，请查看等价数据表。</p>}
    <a href="https://www.tradingview.com/" target="_blank" rel="noopener noreferrer">TradingView Lightweight Charts™ Copyright (с) 2025 TradingView, Inc.</a>
    {events.length>3 ? <details><summary>披露节点 · {events.length} 项</summary>{disclosures}</details> : disclosures}
    <details><summary>等价数据表 · {bars.length} 条</summary>
      <div className={styles.tools}>
        <button type="button" disabled={!offset} onClick={()=>setStart(offset-20)}>上一页</button>
        <span>{offset+1}–{Math.min(offset+20,bars.length)} / {bars.length}</span>
        <button type="button" disabled={offset+20>=bars.length} onClick={()=>setStart(offset+20)}>下一页</button>
      </div>
      <div className={styles.scroll} tabIndex={0} role="region" aria-label="量价原值">
        <table aria-label="量价与均线"><thead><tr><th>交易日与溯源</th>
          {labels.map(label=><th key={label}>{label}</th>)}{indicators.map(s=><th key={maKey(s)}>{name(s)}</th>)}
        </tr></thead><tbody>{bars.slice(offset,offset+20).map(b=><tr key={b.day}>
          <th scope="row"><button type="button" onClick={()=>onPoint(b)}>{b.day} {b.incomplete && "未完成"}</button></th>
          {fields.map(k=><td key={k}>{formatDisplayNumber(b[k])}</td>)}
          {indicators.map(s=>{
            const p=s.points.find(p=>p.period===b.day);
            return <td key={maKey(s)}>{p ? <button type="button" onClick={()=>onPoint(p)}>{p.value != null ? formatDisplayNumber(p.value) + (p.unit ? " " + p.unit : "") : raw(p)}</button> : "—"}</td>;
          })}
        </tr>)}</tbody></table>
      </div>
    </details>
  </figure>;
}
