"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { explain } from "../financePresentation";
import { panelsOf, raw, rowsOf, type Panel, type PlotProps, type SelectPoint, type Series } from "./model";
import styles from "./plots.module.css";

export { MarketChart } from "./MarketChart";

function Graphic({series, onPoint, tree=false, spark=false}: {series:Series[]; onPoint:SelectPoint; tree?:boolean; spark?:boolean}) {
  const node = useRef<HTMLDivElement>(null);
  const [error,setError] = useState("");
  useEffect(()=>{
    const el=node.current;
    if(!el) return;
    let dispose: (()=>void) | undefined;
    let closed=false;
    function draw() {
      if (!el) return;
      import("./engine").then(({mount})=>{
        if (closed) return;
        dispose?.();
        dispose=undefined;
        const result=mount(el,series,tree,onPoint);
        if (typeof result==="string") setError(result);
        else {setError(""); dispose=result;}
      }).catch(()=>{ if (!closed) setError("图形暂不可用，请查看等价数据表"); });
    }
    draw();
    const observer=new MutationObserver(draw);
    const root=el.closest(".wb");
    if(root) observer.observe(root,{attributes:true,attributeFilter:["data-theme"]});
    return ()=>{closed=true; observer.disconnect(); dispose?.();};
  },[series,tree,onPoint]);
  return <>
    <div ref={node} aria-hidden="true" className={spark ? styles.spark : styles.graph} style={error ? {height:1} : undefined} />
    {!spark && error && <p role="status">{error}</p>}
  </>;
}

export function Spark({series,onPoint}:{series:Series;onPoint:SelectPoint}) {
  const group=useMemo(()=>[series],[series]);
  return <Graphic series={group} onPoint={onPoint} spark />;
}

export function Plot({panel,onPoint}:{panel:Panel;onPoint:SelectPoint}) {
  const {id,title,series}=panel;
  const rows=rowsOf(series);
  const [expanded,setExpanded]=useState(false);
  const kind=series[0]?.plot;
  const mix=kind==="treemap" || kind==="donut";
  const [tree,setTree]=useState(kind==="treemap");
  const periods=[...new Set(rows.map(r=>r.point.period))];
  const singlePeriod=mix || kind==="waterfall";
  const [period,setPeriod]=useState("");
  const selection=periods.includes(period) ? period : periods.at(-1);
  const table=series.every(s=>s.plot==="table") && id!=="calibration";
  const items=(()=>{
    if (id==="calibration") return series.filter(s=>["mean_p","observed_rate","brier"].includes(s.metric_id))
      .map(s=>({...s,plot:"line" as const,points:s.points.filter(p=>!["overall","total","all"].includes(p.series ?? p.period))}));
    if(singlePeriod) return series.map(s=>({...s,points:s.points.filter(p=>p.period===selection)}));
    return series.filter(s=>s.plot!=="table");
  })();
  const risk=id==="market_risk";
  const unscored = id==="peer_quality" ? [...new Set(series.flatMap(s=>{
    const last = s.points.at(-1);
    return last?.value===null ? [s.subject_ref+" · "+s.label+" · "+explain(last.incomparable_reason)] : [];
  }))] : [];
  const split=(id==="peer_metrics" || id==="peer_quality") && new Set(series.map(s=>s.points.at(-1)?.period)).size>1;
  return <figure className={styles.panel} data-chart={kind}>
    <figcaption>{title}</figcaption>
    {split && <p>财期未对齐，请按原表期间逐家核对。</p>}
    {risk && <div className={styles.stats}>{series.map(s=>{
      const point=s.points.at(-1);
      return point && <button type="button" key={point.chart_point_id} onClick={()=>onPoint(point)}>
        <small>{s.label} · {point.period}</small><strong>{raw(point)}</strong>
      </button>;
    })}</div>}
    {singlePeriod && periods.length>1 && <select aria-label={title+"期间"} value={selection} onChange={e=>setPeriod(e.target.value)}>
      {periods.map(p=><option key={p}>{p}</option>)}
    </select>}
    {mix && <button type="button" onClick={()=>setTree(!tree)}>{tree ? "环形图" : "矩形树图"}</button>}
    {!table && <Graphic series={items} tree={tree} onPoint={onPoint}/>}
    {unscored.map(reason=><div key={reason}><small>未评分 · {reason}</small></div>)}
    <details open={table || id==="calibration" || expanded} onToggle={event=>setExpanded(event.currentTarget.open)}>
      <summary>等价数据表 · {rows.length} 项</summary>
      {(rows.length<=96 || expanded || table || id==="calibration") && <div className={styles.scroll} tabIndex={0} role="region" aria-label={title+"原值"}>
        <table aria-label={title}><thead><tr><th>主体</th><th>期间 / 分组</th><th>指标</th><th>原值与溯源</th></tr></thead>
          <tbody>{rows.map(({point:p,series:s})=><tr key={p.chart_point_id}>
            <th scope="row">{s.subject_ref}</th><td>{p.period} {p.series}</td>
            <td>{s.label} {p.label!==s.label && p.label}</td>
            <td><button type="button" onClick={()=>onPoint(p)}>{raw(p,id==="peer_quality")}</button></td>
          </tr>)}</tbody>
        </table>
      </div>}
    </details>
  </figure>;
}

export function FinancePlots({page,onPoint}:PlotProps) {
  const panels=useMemo(()=>panelsOf(page),[page]);
  return <div className={styles.grid}>{panels.map(({id,...rest},i)=>
    <Plot key={[page.session_id,page.version,page.as_of,id,i].join("/")} panel={{id,...rest}} onPoint={onPoint}/>
  )}</div>;
}
