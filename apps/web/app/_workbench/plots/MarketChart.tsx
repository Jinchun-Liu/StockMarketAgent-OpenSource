"use client";
import { useEffect, useRef, useState } from "react";
import { filings } from "../financePresentation";
import { numberOf, paletteOf, raw, type PlotProps } from "./model";
import type { UTCTimestamp } from "lightweight-charts";
import type { PriceBarV3 } from "../financeTypes";
import styles from "./plots.module.css";

const time = (day:string) => (Date.parse(day+"T00:00:00Z") / 1000) as UTCTimestamp;
const counts=["ma5","ma20","ma60"];
const fields=["open","high","low","close","volume"] as const;
const labels=["开","高","低","收","量"];

export function MarketChart({page,onPoint,onDisclosure}:PlotProps & {onDisclosure?:(ids:string[])=>void}) {
  const node=useRef<HTMLDivElement>(null);
  const [active,setActive]=useState(counts);
  const [hover,setHover]=useState<PriceBarV3>();
  const [error,setError]=useState(false);
  const [start,setStart]=useState(0);
  const market=page.market;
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
      const volume=chart.addSeries(tv.HistogramSeries,{priceFormat:{type:"volume"},color:colors.blue},1);
      volume.setData(bars.map(b=>({time:time(b.day),value:Number(b.volume)})));
      chart.panes()[1]?.setStretchFactor(0.3);
      for(const series of page.series) {
        if(!active.includes(series.role)) continue;
        const ma=chart.addSeries(tv.LineSeries,{color:[colors.blue,"#cb8327","#9479c6"][counts.indexOf(series.role)] ?? colors.blue,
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
        if(b) onPoint(b.event_ids.length ? {...b,evidence_ids:[...b.event_ids,...b.evidence_ids]} : b);
      });
      chart.timeScale().fitContent();
      setError(false);
    }).catch(()=>{
      if(!closed) {dispose?.();dispose=undefined;setError(true);}
    });
    return ()=>{closed=true;dispose?.();};
  },[active,market,page.series,onPoint]);
  if(!market) return null;
  const {bars}=market;
  const groups = new Map(filings(page.sources).flatMap(group=>group.ids.map(id=>[id,group] as const)));
  const displayed = new Set<string>();
  const current=(hover && bars.includes(hover)) ? hover : bars.at(-1);
  const averages=page.series.filter(s=>counts.includes(s.role));
  const offset=start<bars.length ? start : 0;
  return <figure className={styles.panel} data-chart="ohlcv">
    <figcaption>{market.subject_ref} · {market.interval==="day"?"日线":"周线"} · {market.currency}</figcaption>
    <small>{market.source_id} · {market.timezone} · {market.adjustment==="raw"?"不复权":"拆股复权"} {market.adjustment_version}</small>
    <div className={styles.tools}>{counts.map(key=><button key={key} type="button" disabled={!averages.some(s=>s.role===key)}
      aria-pressed={active.includes(key)} onClick={()=>setActive(active.includes(key)?active.filter(k=>k!==key):[...active,key])}>{key.toUpperCase()}</button>)}</div>
    {current && <div className={styles.ticker}>{current.day} {current.incomplete && "未完成"}{" "}
      {fields.map((k,i)=><span key={k}>{labels[i]} {current[k]} </span>)}
      {averages.filter(s=>active.includes(s.role)).map(s=>{
        const p=s.points.find(p=>p.period===current.day);
        return <span key={s.role}>{s.role.toUpperCase()} {p ? raw(p) : "—"} </span>;
      })}
    </div>}
    <div ref={node} className={styles.market} aria-hidden="true" hidden={error} />
    {error && <p role="status">量价图暂不可用，请查看等价数据表。</p>}
    <a href="https://www.tradingview.com/" target="_blank" rel="noopener noreferrer">TradingView Lightweight Charts™ Copyright (с) 2025 TradingView, Inc.</a>
    <div className={styles.tools}>{bars.flatMap(b=>b.event_ids.map(id=>{
      const filing = groups.get(id);
      const key = filing?.key ?? id;
      if (displayed.has(key)) return null;
      displayed.add(key);
      const ids = filing?.ids ?? [id];
      return <button type="button" key={key} onClick={()=>onDisclosure ? onDisclosure(ids) :
        onPoint({...b,evidence_ids:ids})}>
        {filing?.date ?? b.day} · {filing?.title ?? page.sources.find(s=>s.evidence_id===id)?.title ?? "查看披露"}
      </button>;
    }))}</div>
    <details><summary>等价数据表 · {bars.length} 条</summary>
      <div className={styles.tools}>
        <button type="button" disabled={!offset} onClick={()=>setStart(offset-20)}>上一页</button>
        <span>{offset+1}–{Math.min(offset+20,bars.length)} / {bars.length}</span>
        <button type="button" disabled={offset+20>=bars.length} onClick={()=>setStart(offset+20)}>下一页</button>
      </div>
      <div className={styles.scroll} tabIndex={0} role="region" aria-label="量价原值">
        <table aria-label="量价与均线"><thead><tr><th>交易日与溯源</th>
          {labels.map(label=><th key={label}>{label}</th>)}{averages.map(s=><th key={s.role}>{s.role.toUpperCase()}</th>)}
        </tr></thead><tbody>{bars.slice(offset,offset+20).map(b=><tr key={b.day}>
          <th scope="row"><button type="button" onClick={()=>onPoint(b)}>{b.day} {b.incomplete && "未完成"}</button></th>
          {fields.map(k=><td key={k}>{b[k]}</td>)}
          {averages.map(s=>{
            const p=s.points.find(p=>p.period===b.day);
            return <td key={s.role}>{p ? <button type="button" onClick={()=>onPoint(p)}>{raw(p)}</button> : "—"}</td>;
          })}
        </tr>)}</tbody></table>
      </div>
    </details>
  </figure>;
}
