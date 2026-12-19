"use client";

import { memo, useMemo, useState } from "react";
import { Chart } from "./Charts";
import { formatDisplayNumber } from "./MemoClaim";
import { financePanel, priceWindow, valuationData } from "./MemoPlotData";
import type { AnalysisPageV3, FinancePoint, Report } from "./financeTypes";
import { MarketChart, Plot } from "./plots";
import { numberOf, raw } from "./plots/model";
import "./MemoCharts.css";

type Props = {
  kind: "price" | "valuation" | "growth" | "quality";
  report: Pick<Report, "subjects" | "charts_3m">;
  onPoint: (point: FinancePoint | string | string[]) => void;
  onImport: () => void;
} & Record<"day" | "week" | "fy" | "quarter" | "ttm", AnalysisPageV3 | undefined>;

const periods = { fy: "财年长周期 (FY)", quarter: "连续单季 (Q)", ttm: "滚动 TTM" };
const windows = [[1, "短期"], [3, "中期"], [5, "长周期"]] as const;

function Price({ day, week, onPoint, onImport }: Props) {
  const [years, setYears] = useState(5);
  const [interval, setInterval] = useState<"day" | "week">("day");
  const hasDay = !!day?.market?.bars.length;
  const hasWeek = !!week?.market?.bars.length;
  const selected = !hasDay ? "week" : !hasWeek ? "day" : interval;
  const page = useMemo(() => priceWindow(selected === "day" ? day : week, years), [day, week, selected, years]);
  if (!page) {
    const denied = day?.gaps.some(g => g.startsWith("market_display_not_granted")) ||
      week?.gaps.some(g => g.startsWith("market_display_not_granted"));
    return <aside className="memo-import">
      {denied ? "尚未获得行情展示权限" : "当前版本暂无行情"}
      <button type="button" onClick={onImport}>数据实验室导入日线 CSV</button>
    </aside>;
  }
  return <section className="memo-chart" aria-label="股价与历史回撤">
    <div className="memo-chart-head">
      <h3>股价、均线与历史回撤</h3>
      <div role="group" aria-label="行情时间窗">
        {windows.map(([n, label]) => <button key={n} type="button" aria-pressed={years === n}
          onClick={() => setYears(n)}>近 {n} 年（{label}）</button>)}
      </div>
      <div role="group" aria-label="K 线周期">
        <button type="button" disabled={!hasDay} aria-pressed={selected === "day"} onClick={() => setInterval("day")}>日线</button>
        <button type="button" disabled={!hasWeek} aria-pressed={selected === "week"} onClick={() => setInterval("week")}>周线</button>
      </div>
    </div>
    <MarketChart key={selected + years} page={page} onPoint={onPoint} onDisclosure={onPoint} withDrawdown />
  </section>;
}

function Valuation({ day, week, report, onPoint }: Props) {
  const ref = report.subjects?.[0]?.ref;
  const daily = valuationData(day, ref);
  const { series, summaries } = daily.series.length ? daily : valuationData(week, ref);
  if (!series.length) return null;
  return <section className="memo-chart" aria-label="历史估值分位">
    <div className="memo-chart-head">
      <h3>5 年历史估值分位</h3>
      {summaries.map(({ label, rank, median }) => <div className="memo-percentile" key={label}>
        <strong>{label}</strong>
        {rank && numberOf(rank) !== null && <button type="button" onClick={() => onPoint(rank)}>5Y 分位 {formatDisplayNumber(raw(rank))}</button>}
        {median && numberOf(median) !== null && <button type="button" onClick={() => onPoint(median)}>中位数 {formatDisplayNumber(raw(median))}</button>}
      </div>)}
    </div>
    <Plot panel={{ id: "valuation", title: "PE-TTM 与 PS-TTM 历史走势", series }} onPoint={onPoint} />
  </section>;
}

function Fundamentals(props: Props) {
  const { kind, report, onPoint } = props;
  const ref = report.subjects?.[0]?.ref;
  const growth = kind === "growth";
  const title = growth ? "营收、净利润与同比增速" : "盈利质量与现金流";
  const [period, setPeriod] = useState<keyof typeof periods>("fy");
  const charts = growth ? [["growth", "营业收入与净利润"]] as const :
    [["margins", "利润率与研发费用率"], ["cash", "经营现金流、资本开支与自由现金流"]] as const;
  const options = (Object.keys(periods) as (keyof typeof periods)[]).map(key => ({
    key, panels: charts.map(([id, label]) => ({
      id, title: label, series: financePanel(props[key], id, ref),
    })).filter(panel => panel.series.some(s => s.points.some(p => numberOf(p) !== null))),
  }));
  const available = options.filter(option => option.panels.length);
  const current = available.find(option => option.key === period) ?? available[0];
  if (!current) {
    const fallback = growth && report.charts_3m.find(chart => chart.kind === "line_bar"
      && new Set(chart.points.map(p => p.period)).size > 1);
    return fallback ? <section className="memo-chart" aria-label="报告多期趋势">
      <Chart chart={fallback} onSelect={point => onPoint(point)} />
    </section> : null;
  }
  return <section className="memo-chart" aria-label={title}>
    <div className="memo-chart-head">
      <h3>{title}</h3>
      <div role="group" aria-label={title + "口径"}>
        {options.map(({ key, panels }) => <button type="button" key={key} disabled={!panels.length}
          aria-pressed={current.key === key} onClick={() => setPeriod(key)}>{periods[key]}</button>)}
      </div>
    </div>
    <div className="memo-pair">{current.panels.map(panel =>
      <Plot key={panel.id + current.key} panel={panel} onPoint={onPoint} />)}</div>
  </section>;
}

export const MemoCharts = memo(function MemoCharts(props: Props) {
  if (props.kind === "price") return <Price {...props} />;
  if (props.kind === "valuation") return <Valuation {...props} />;
  return <Fundamentals {...props} />;
});
