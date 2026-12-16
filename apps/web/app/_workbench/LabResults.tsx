import { useRef, useState } from "react";
import { FinancePlots, MarketChart } from "./plots";
import type { AnalysisPageV3, ChartDataPointV3, PriceBarV3 } from "./financeTypes";
import styles from "./Lab.module.css";

type Point = ChartDataPointV3 | PriceBarV3;
const metrics = ["有效样本 n", "缺失数", "均值", "中位数", "样本标准差", "最小值", "最大值", "同比变动"];
const keys = ["n", "missing", "mean", "median", "sample_std", "minimum", "maximum", "yoy"];

export function LabResults({ page, onPoint }: { page: AnalysisPageV3; onPoint?: (point: Point) => void }) {
  const [selected, setSelected] = useState<Point>();
  const origin = useRef<HTMLDivElement>(null);
  function locate(point: Point) {
    if (onPoint) return onPoint(point);
    setSelected(point);
    origin.current?.focus();
  }
  const sources = page.sources.filter(item => selected?.evidence_ids?.includes(item.evidence_id));
  return <section className={styles.flow} aria-label={onPoint ? "已发布数据" : "预览结果"}>
    <h3>{onPoint ? "已绑定数据" : "全表统计与图表预览"}</h3>
    {onPoint && page.columns.length > 0 && <details>
      <summary>工作表与列映射</summary>
      <p>{page.tables.join(" · ")}</p>
      {page.columns.map(c => <p key={c.column_id}>{c.column_id}　{c.label} · {c.role} {c.unit && c.unit + " × " + c.multiplier}</p>)}
    </details>}
    {!onPoint && page.gaps.map(gap => <p key={gap}>{gap.startsWith("preview_truncated") ? "图表只预览部分数据，发布后可按页查看完整结果。" : gap}</p>)}
    {page.stats.map(({ column_id, items }) => <section key={column_id}>
      <h4>{page.columns.find(c => c.column_id === column_id)?.label ?? column_id} · {column_id}</h4>
      {items.length !== keys.length || items.some((item, index) => item.series !== keys[index])
        ? <p role="alert">统计项顺序或数量异常，请重新读取。</p>
        : <div className={styles.stats}>{items.map((item, index) =>
          <button type="button" key={item.chart_point_id} onClick={() => locate(item)}
            aria-pressed={selected === item}>
            <small>{metrics[index]}</small>
            <strong>{item.value === null ? item.incomparable_reason || "缺失" : item.value + " " + item.unit}</strong>
            {(index === 5 || index === 6) && page.sources.filter(source => item.evidence_ids?.includes(source.evidence_id))
              .map(source => <small key={source.evidence_id}>{source.locator}</small>)}
          </button>)}</div>}
    </section>)}
    {!onPoint && <div ref={origin} tabIndex={-1} aria-live="polite" className={styles.trace}>
      {selected ? <>
        <strong>原表定位 · {"day" in selected ? selected.day : selected.label}</strong>
        {sources.length ? sources.map(item => <p key={item.evidence_id}>{item.title}　<mark>{item.locator}</mark></p>)
          : <p>{"incomparable_reason" in selected && selected.incomparable_reason || "该项缺少可用的原表坐标。"}</p>}
      </> : "点击统计项或图表数据点查看原表坐标。"}
    </div>}
    {page.market && <MarketChart page={page} onPoint={locate} />}
    {page.series.length > 0 && <FinancePlots page={page} onPoint={locate} />}
  </section>;
}
