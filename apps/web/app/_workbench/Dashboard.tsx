import { useCallback, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { explain, filings, Gaps } from "./financePresentation";
import { FinanceContext } from "./FinanceContext";
import { analysisPath, matchesSnapshot, type AnalysisPageV3, type FinancePoint, type Query, type Report, type View } from "./financeTypes";
import { useFullAnalysis } from "./useFullAnalysis";
import { useMemoPages } from "./useMemoPages";
import { Lab } from "./Lab";
import { FinancePlots, MarketChart, Spark } from "./plots";
import { Provenance } from "./Provenance";
import { Pending, stamp, useResource } from "./shared";
import { peerQuestion } from "./Terminal";
import { Badge, Button, Card, ScrollArea, Skeleton, Tabs } from "./ui";

const labels = {synthetic_demo:"合成示例",dev_only_unverified:"DEV_ONLY · 未核验",licensed_real:"正式授权"};
const periods = {fy:"财年 FY", quarter:"单季", ytd:"累计 YTD", ttm:"滚动 TTM"};
const intervals = {day:"日线", week:"周线"};
type Props = {
  report: Report; view: View; latest: number; reader: ReactNode;
  onVersion: (version:number) => void; onCreated: (id:string, view:"market" | "lab") => void;
  navigate: (view:View) => void; ask: (text:string) => void;
};

function Highlights({page, select}: {page: AnalysisPageV3; select: (point: FinancePoint)=>void}) {
  const sparks = page.series.filter(s => s.plot === "spark" && s.role === "value");
  const metrics = (sparks.length ? sparks : page.series.filter(s => s.role === "value")).slice(0,6);
  return <div className="fa-kpis">{metrics.map(s => {
    const last = s.points.at(-1);
    if (!last) return null;
    const changes = page.series.filter(other => other.subject_ref === s.subject_ref && other.metric_id === s.metric_id &&
      ["yoy","qoq","delta_pp"].includes(other.role));
    const source = page.sources.find(source => last.evidence_ids?.includes(source.evidence_id));
    return <Card key={[s.panel_id,s.subject_ref,s.metric_id].join("/")}>
      <small>{s.label} · {last.period}</small>
      <Button variant="ghost" onClick={() => select(last)}>{last.value === null ? "暂无数据" : last.value + " " + last.unit}</Button>
      {last.value === null && <small>{explain(last.incomparable_reason) || "尚无披露"}</small>}
      <Spark series={s.plot === "spark" ? s : {...s,plot:"spark"}} onPoint={select}/>
      {changes.map(change => {
        const p = change.points.find(item => item.period === last.period);
        return p && <button key={change.role} className="quiet" onClick={() => select(p)}>
          {change.role === "yoy" ? "同比" : change.role === "qoq" ? "环比" : "变化"} {p.value === null ? explain(p.incomparable_reason) : p.value + " " + p.unit}
        </button>;
      })}
      <small>{source?.source_id ?? s.subject_ref} · {labels[page.data_authenticity]}</small>
    </Card>;
  })}</div>;
}

export function Dashboard(props: Props) {
  const {view} = props;
  const [period, setPeriod] = useState<keyof typeof periods>("fy");
  const [interval, setInterval] = useState<keyof typeof intervals>("day");
  const query: Query = view === "market" ? {view, window: interval} :
    view === "fundamentals" || view === "peers" ? {view, window: period} : {view};
  return <>
    {view === "market" && <Tabs label="行情周期" options={intervals} value={interval} onChange={setInterval}/>}
    {(view === "fundamentals" || view === "peers") &&
      <Tabs label="财务口径" options={periods} value={period} onChange={setPeriod}/>}
    {view === "peers" && <div className="fa-peer">
      <Button onClick={() => props.ask(peerQuestion)}>比较 NVDA、AMD 与 INTC</Button>
      <p>按实际财期对齐。股类、币种、复权与价格时点一致且分母为正时才适用市盈率或市净率。</p>
    </div>}
    <Snapshot key={analysisPath(props.report, query)} {...props} query={query}/>
  </>;
}

function Snapshot({report, latest, view, query, reader, navigate, onVersion, onCreated}: Props & {query: Query}) {
  const [cursor, setCursor] = useState("");
  const [selection, select] = useState<FinancePoint | string | string[]>();
  const manual = view === "lab";
  const single = useResource<AnalysisPageV3>(manual ? analysisPath(report,query,cursor) : null, true);
  const full = useFullAnalysis(report, query, !manual);
  const resource = manual ? single : full;
  const data = resource.data;
  const page = data && matchesSnapshot(data, report, query) ? data : undefined;
  const legacy = page?.gaps.some(s => s.split(" ")[0] === "legacy_snapshot_absent");
  const onImport = useCallback(() => navigate("lab"), [navigate]);
  const inline = view === "memo" && !!page && !legacy;
  const memo = useMemoPages(report, page, inline);
  const blocked = resource.status === 403 || resource.status === 401 || resource.status === 410;
  const subject = report.subjects?.[0];
  const summary = report.summary_30s;
  const host = typeof document !== "undefined" && document.getElementById("fa-context");
  const context = <><strong>{subject?.display_name} {subject?.ref}</strong>
    <small>v{report.version} · {stamp(report.as_of)}（上海）</small>
    <Badge>{labels[report.data_authenticity]}</Badge></>;
  function turn(next: string) { select(undefined); setCursor(next); }
  const missingMarket = page?.status === "unavailable" && page.gaps.some(gap => gap.split(" ")[0] === "market_display_not_granted");
  const showReader = !blocked && (view === "memo" || (view !== "lab" && legacy));
  return <FinanceContext.Provider value={page ? {
    sources: memo.sources, openSource: select,
    ...(inline ? {memo: {...memo, onImport}} : {}),
  } : null}>
    {host && createPortal(context, host)}
    <div className="fa-snapshot">
      <div className="fa-context-line">{context}</div>
      {blocked ? <Pending resource={resource}/> : <>
        {view === "overview" && <Card className="fa-timeline">
          <h2>披露与报告版本</h2>
          <ScrollArea><div className="fa-events">
            {Array.from({length:latest}, (_,i) => <Button key={i} aria-pressed={i+1 === report.version}
              onClick={() => onVersion(i+1)}>报告 v{i+1}</Button>)}
            {filings(page?.sources ?? []).map(group =>
              <Button key={group.key} onClick={() => select(group.ids)}>
                {group.date} · {group.title}
              </Button>)}
          </div></ScrollArea>
        </Card>}
        {!page && resource.error && (resource.status !== 404 || view !== "memo") && <Pending resource={{error:resource.error, reload:cursor ? () => turn("") : resource.reload}}/>}
        {!page && !resource.error && !data && view !== "memo" && <Skeleton/>}
        {data?.schema_version === "3.1" && !page && <p role="alert">分析快照与所选报告不一致，请重新打开。</p>}
        {legacy && view !== "memo" && <p>此版本没有可读取的分析快照。</p>}
        {page && !legacy && !missingMarket && <Gaps gaps={page.gaps}/>}
        {view === "lab" && <Lab {...(subject ? {subject} : {})} {...(page && !legacy ? {page} : {})}
          onPoint={select} onCreated={onCreated}/>}
        {missingMarket && view === "market" && <Card className="fa-denied">
          <h2>{subject?.display_name} · 暂无行情展示授权</h2>
          <p>财报仍可查阅。上传有使用权的日线，确认开高低收和成交量后生成新的研究版本。</p>
          <Button variant="default" onClick={() => navigate("lab")}>导入 CSV/XLSX 日线数据解锁 K 线与回撤分析</Button>
        </Card>}
        {page && !legacy && view === "overview" && <Highlights page={page} select={select}/>}
        {page && !legacy && view === "market" && page.market && <MarketChart page={page} onPoint={select} onDisclosure={select}/>}
        {page && !legacy && view !== "lab" && view !== "memo" && page.status !== "unavailable" &&
          <FinancePlots page={page} onPoint={select}/>}
        {view === "overview" && !showReader && <Card className="fa-brief">
          <small>30 秒判断</small><h2>{summary.headline}</h2><p>{summary.core_answer}</p>
          <strong>反证与缺口</strong><p>{summary.counter_evidence_or_gap}</p>
          <Button onClick={() => navigate("memo")}>阅读多空研报</Button>
        </Card>}
        {cursor && <Button onClick={() => turn("")}>返回分析首页</Button>}
        {page?.next_cursor && <Button onClick={() => turn(page.next_cursor!)}>下一页分析</Button>}
        {page && selection && <Provenance page={{...page, sources:memo.sources}} report={report} selection={selection} close={() => select(undefined)}/>}
      </>}
    </div>
    {showReader && reader}
  </FinanceContext.Provider>;
}
