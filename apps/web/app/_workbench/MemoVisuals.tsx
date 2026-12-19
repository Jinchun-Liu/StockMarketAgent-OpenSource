import { useState, type ReactNode } from "react";
import { useFinance } from "./FinanceContext";
import { MemoCharts } from "./MemoCharts";
import { MemoSnapshot, hasMemoSnapshotData } from "./MemoSnapshot";
import { MemoComparison, MemoTimeline } from "./MemoTables";
import type { Report } from "./financeTypes";
import "./MemoVisuals.css";

type Section = Report["sections_full"][number];

export function useMemoVisuals(report: Report, professional: boolean) {
  const [expanded, setExpanded] = useState(true);
  const finance = useFinance();
  const memo = finance?.memo;
  const slots = new Map<number, ReactNode[]>();
  const after = (_section: Section, index: number) => slots.get(index);
  if (!memo || !finance) return {after, toggle: null, snapshot: null, tail: null, hasSnapshot: false};
  const {pages, pending, onImport, retry} = memo;
  const hasSnapshot = hasMemoSnapshotData(pages, report);
  const find = (anchor: string, title: RegExp) =>
    report.sections_full.findIndex(s => s.anchor === anchor || title.test(s.title));
  function put(index: number, content: ReactNode) {
    slots.set(index, [...slots.get(index) ?? [], content]);
  }
  const growth = find("bull_drivers", /看多|多头/);
  const quality = find("financial_quality", /财务质量|盈利质量/);
  const valuation = find("valuation_boundary", /估值/);
  if (expanded) {
    const chart = (kind: "price" | "growth" | "quality" | "valuation") =>
      <MemoCharts key={kind} kind={kind} report={report} {...pages} onPoint={finance.openSource} onImport={onImport}/>;
    if (pages.day?.market || pages.week?.market || !pending) {
      put(Math.max(0, find("thesis", /核心判断/)), chart("price"));
    }
    if (pages.fy || pages.quarter || pages.ttm || !pending) {
      put(growth, chart("growth"));
      put(quality, chart("quality"));
    }
    put(valuation >= 0 ? valuation : quality >= 0 ? quality : growth, chart("valuation"));
  }
  put(find("bear_risks", /看空|空头/), <MemoComparison key="comparison" report={report} professional={professional}/>);
  put(find("catalysts", /催化/), <MemoTimeline key="timeline"/>);
  return {
    after, tail: slots.get(-1), hasSnapshot,
    toggle: <button type="button" className="quiet" aria-expanded={expanded}
      onClick={() => setExpanded(!expanded)}>{expanded ? "折叠" : "显示"}内嵌图表</button>,
    snapshot: <>
      <MemoSnapshot pages={pages} report={report}/>
      {pending && <small role="status">正在读取跨周期数据…</small>}
      {retry && <button type="button" className="quiet" onClick={retry}>重新读取未加载的分析</button>}
    </>,
  };
}
