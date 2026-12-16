"use client";

import { useSyncExternalStore, type KeyboardEvent, type ReactNode } from "react";
import type { components } from "@/lib/api/openapi.generated";
import { explain } from "./financePresentation";
import styles from "./Charts.module.css";

type Spec = components["schemas"]["ControlledChartSpecV3"];
type Point = components["schemas"]["ChartDataPointV3"];
type Card = components["schemas"]["HypothesisCardV3"];
type Select = (point: Point, anchor: HTMLElement | SVGElement) => void;
export type NetChange = { start: Point; end: Point; value: string; unit: string; evidence_ids: string[] };
type ChangeSelect = (change: NetChange, anchor: HTMLElement | SVGElement) => void;
type Props = { chart: Spec; onSelect: Select; onChangeSelect?: ChangeSelect; financialColors?: boolean };
type Row = { point: Point; cells: Spec["rows"][number]["cells"]; n: number | null };
type Data = { rows: Row[]; chart: Spec; onSelect: Select; onChangeSelect?: ChangeSelect | undefined };

const types = {
  waterfall: "变化分解", line_bar: "分期趋势", horizontal_peer: "同行比较",
  stacked_bar: "构成占比", event_timeline: "事件时间线", calibration: "概率校准",
};
const clock = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit",
  hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
});
const percent = (value: number) => `${(value * 100).toFixed(1)}%`;
const numeric = (value?: string | null) =>
  value?.trim() && Number.isFinite(Number(value)) ? Number(value) : null;
const display = (value: string | null, signed = false) => {
  if (value === null) return "缺失";
  if (numeric(value) === 0) return "0.0";
  return signed && Number(value) > 0 && !value.startsWith("+") ? `+${value}` : value;
};
const direction = (n: number) => n < 0 ? styles.down : n > 0 ? styles.up : "";
const status = (p: Point) => p.incomparable_reason ? `不可比 · ${explain(p.incomparable_reason)}` :
  p.is_missing ? "缺失" : p.is_corrected ? "已更正" : "";
const aria = (p: Point) => [p.label, p.period, display(p.value), p.unit, status(p)].join(" ");

// Decimal strings remain intact in the ledger. Only SVG coordinates use floating point.
function difference(end: string, start: string) {
  const parts = (value: string) => {
    const [mantissa = "", exponent = "0"] = value.split(/e/i);
    const [whole, fraction = ""] = mantissa.split(".");
    return { coefficient: BigInt(whole + fraction), scale: fraction.length - Number(exponent) };
  };
  const a = parts(end), b = parts(start);
  const digits = Math.max(0, a.scale, b.scale);
  // Avoid expanding malformed or impractically large exponents into unbounded strings.
  if (digits - Math.min(0, a.scale, b.scale) > 1000) return "超出显示范围";
  const scaled = (v: typeof a) => v.coefficient * 10n ** BigInt(digits - v.scale);
  const delta = scaled(a) - scaled(b);
  const abs = (delta < 0n ? -delta : delta).toString().padStart(digits + 1, "0");
  return (delta < 0n ? "-" : "") + (digits ? abs.slice(0, -digits) + "." + abs.slice(-digits) : abs);
}

function netChange(start: Point, end: Point, unit: string): NetChange {
  return {
    start, end, unit, value: difference(end.value!, start.value!),
    evidence_ids: [...new Set([...(end.evidence_ids ?? []), ...(start.evidence_ids ?? [])])],
  };
}

function denominatorFor(rows: Row[], percentUnit: boolean) {
  if (rows.some(row => row.n === null || row.n < 0 || row.point.unit !== rows[0]?.point.unit)) return null;
  const total = percentUnit ? 100 : numeric(rows[0]?.cells.denominator) ?? rows.reduce((s, r) => s + r.n!, 0);
  return total > 0 ? total : null;
}

function Details({ row, chart }: { row: Row; chart: Spec }) {
  const { point: p, cells } = row;
  const fields = chart.columns.filter(c => cells[c.key] && !["label", "period", "unit", "value", "known_at"].includes(c.key));
  return <>
    {status(p) && <strong className={styles.note}>{status(p)}</strong>}
    {p.known_at && <small>首次可知 {clock.format(new Date(p.known_at))}（上海）</small>}
    {fields.map(c => <small key={c.key}>{c.label} {cells[c.key]}{c.unit}</small>)}
  </>;
}

function DataTable({ chart, rows, onSelect, onChangeSelect }: Data) {
  const columns = chart.columns.filter(c => !["label", "period", "unit", "value"].includes(c.key));
  const amount = chart.columns.find(c => c.key === "value");
  const changes = chart.kind === "waterfall";
  const structure = chart.kind === "stacked_bar";
  const parts = new Map(groupBy(rows, row => row.point.period).map(([period, group]) =>
    [period, denominatorFor(group, /%|％|百分比/.test(chart.unit))]));
  const start = rows[0]?.point, end = rows.at(-1)?.point;
  return <details className={styles.table}>
    <summary>查看数据表（{rows.length} 项）</summary>
    <div tabIndex={0} role="region" aria-label="可横向滚动的数据表">
      <table>
        <caption>{chart.takeaway} · 单位 {chart.unit}</caption>
        <thead><tr><th scope="col">项目</th><th scope="col">期间</th>
          <th scope="col">{amount?.label || "数值"}（{amount?.unit || chart.unit}）</th>
          {structure && <th scope="col">占比</th>}
          {columns.map(c => <th scope="col" key={c.key}>{c.label}{c.unit && `（${c.unit}）`}</th>)}
          <th scope="col">状态与口径</th>
        </tr></thead>
        <tbody>{rows.map(({ point: p, cells }, i) =>
          <tr key={p.chart_point_id}>
            <th scope="row"><button type="button" onClick={e => onSelect(p, e.currentTarget)}>{p.label}</button></th>
            <td>{p.period}</td>
            <td>{display(p.value, changes && i > 0 && i < rows.length - 1)}{p.unit !== chart.unit && p.unit}</td>
            {structure && <td>{parts.get(p.period) ? percent(Number(p.value) / parts.get(p.period)!) : "不可计算"}</td>}
            {columns.map(c => <td key={c.key}>{cells[c.key] ?? "缺失"}</td>)}
            <td>{[p.series, status(p), p.known_at && clock.format(new Date(p.known_at))].filter(Boolean).join(" · ") || "—"}</td>
          </tr>)}</tbody>
        {changes && start?.value && end?.value && <tfoot>
          {numeric(chart.residual_delta) !== 0 && <tr><th scope="row">调节残差</th><td>—</td>
            <td>{display(chart.residual_delta ?? null, true)}</td><td colSpan={columns.length + 1}>尚未解释</td></tr>}
          <tr><th scope="row">净变化</th><td>{end.period}</td>
            <td><button type="button" disabled={!onChangeSelect}
              onClick={e => onChangeSelect?.(netChange(start, end, chart.unit), e.currentTarget)}>
              {display(difference(end.value, start.value), true)}</button></td>
            <td colSpan={columns.length + 1}>期末减期初</td></tr>
        </tfoot>}
      </table>
    </div>
  </details>;
}

type Bar = { from: number; to: number; label: ReactNode; amount: string; point?: Point; step?: boolean };
function Bars({ bars, onSelect }: { bars: Bar[]; onSelect: Select }) {
  const values = bars.flatMap(b => [b.from, b.to]);
  const min = Math.min(0, ...values), range = Math.max(0, ...values) - min || 1;
  const x = (n: number) => 2 + 96 * (n - min) / range;
  return <div className={styles.bars}>{bars.map(({ from, to, step, label, amount, point: p }) => {
    const content = <>
      <span>{label}</span>
      <svg aria-hidden="true" viewBox="0 0 100 44" preserveAspectRatio="none">
        <path d={`M${x(0)} 0V44`} className={styles.rule} />
        {step && <path d={`M${x(from)} 0V22 M${x(to)} 22V44`} className={styles.join} />}
        {p?.incomparable_reason || p?.is_missing ? null :
          <rect x={x(Math.min(from, to))} y="14" width={Math.max(.45, Math.abs(x(to) - x(from)))} height="16"
            className={step ? direction(to - from) : styles.total} />}
      </svg>
      <b className={step ? direction(to - from) : undefined}>{amount}</b>
    </>;
    return p ? <button className={styles.bar} type="button" key={p.chart_point_id}
      aria-label={aria(p)} onClick={e => onSelect(p, e.currentTarget)}>{content}</button> :
      <div key="residual" className={styles.bar}>{content}</div>;
  })}</div>;
}

export function WaterfallChart({ rows, chart, onSelect, onChangeSelect }: Data) {
  const start = rows[0]?.point, end = rows.at(-1)?.point;
  if (!start?.value || !end?.value || rows.some(r => r.n == null)) return <p>缺少起止值或调节项，请核对数据表。</p>;
  const bars: Bar[] = [];
  let running = 0;
  rows.forEach(({ point, n }, index) => {
    const last = index === rows.length - 1;
    const step = index > 0 && !last;
    const residual = numeric(chart.residual_delta);
    if (last && residual) bars.push({
      from: running, to: running + residual, step: true,
      label: "调节残差", amount: display(chart.residual_delta ?? null, true),
    });
    const from = step ? running : 0;
    running = from + n!;
    bars.push({ from, to: running, step, label: <>{point.label}{!step && <small>{point.period}</small>}</>,
      amount: display(point.value, step), point });
  });
  const change = netChange(start, end, chart.unit);
  const delta = change.value;
  return <>
    <Bars bars={bars} onSelect={onSelect} />
    <button type="button" className={styles.delta} disabled={!onChangeSelect}
      onClick={e => onChangeSelect?.(change, e.currentTarget)}>
      净变化 <b className={direction(Number(delta))}>{display(delta, true)} {chart.unit}</b>
      <small>{end.value} − {start.value}</small>
    </button>
  </>;
}

export function HorizontalPeerChart({ rows, chart, onSelect }: Data) {
  const comparable = rows.find(r => !r.point.incomparable_reason && r.n !== null);
  const aligned = (row: Row) => !row.point.incomparable_reason && (!comparable ||
    (row.point.unit === comparable.point.unit &&
      (!row.cells.currency || !comparable.cells.currency || row.cells.currency === comparable.cells.currency)));
  return <Bars onSelect={onSelect} bars={rows.map(row => ({
    from: 0, to: aligned(row) ? row.n ?? 0 : 0, point: row.point,
    amount: aligned(row) ? display(row.point.value) : "不可比",
    label: <>{row.point.label}<small>{row.point.period} · {row.point.unit}</small>
      {!aligned(row) && !row.point.incomparable_reason && <small>单位或币种不同</small>}
      <Details row={row} chart={chart} /></>,
  }))} />;
}

// Keep the raw series index so missing observations break, rather than bridge, the line.
type Dot = { x: number; y: number | null; row: Row };
// A transparent hit area around each point can overlap its neighbours. On touch
// screens the full-width rows below the plot are the individual point controls.
const compactQuery = "(max-width: 768px), (any-pointer: coarse)";
function watchCompact(callback: () => void) {
  const query = window.matchMedia?.(compactQuery);
  query?.addEventListener("change", callback);
  return () => query?.removeEventListener("change", callback);
}
function useCompactPlot() {
  return useSyncExternalStore(watchCompact, () => window.matchMedia?.(compactQuery).matches ?? false, () => true);
}
function Plot({ dots, onSelect: select, calibration = false }: {
  dots: Dot[]; onSelect?: Select; calibration?: boolean;
}) {
  const onSelect = useCompactPlot() ? undefined : select;
  const x = (n: number) => 30 + 300 * n, y = (n: number) => 170 - 145 * n;
  const activate = (p: Point) => (event: KeyboardEvent<SVGGElement>) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      onSelect?.(p, event.currentTarget);
    }
  };
  return <svg className={styles.plot} viewBox="0 0 360 200" role="group"
    aria-label={calibration ? "校准曲线，横轴为事前概率，纵轴为实际满足率" : "按期间排列的趋势，叉号表示缺失"}>
    {[0, .5, 1].map(t => <path key={t} d={`M30 ${y(t)}H330`} className={styles.rule} />)}
    {calibration && <><path d="M30 170L330 25" className={styles.join} />
      <text x={30} y={190}>0%</text><text x={180} y={190}>50%</text><text x={330} y={190}>100%</text>
      <text x={28} y={16}>100%</text></>}
    {dots.map(({ x: a, y: b, row: { point: p } }, i) => {
      const prev = dots[i - 1];
      const px = x(a), py = y(b ?? 0);
      return <g key={p.chart_point_id}>
        {prev && prev.y !== null && b !== null &&
          <path className={styles.segment} d={`M${x(prev.x)} ${y(prev.y)}L${px} ${py}`} />}
        <g role={onSelect ? "button" : "img"} aria-label={aria(p)} tabIndex={onSelect ? 0 : undefined}
          onClick={onSelect && (e => onSelect(p, e.currentTarget))} onKeyDown={onSelect && activate(p)}>
          <title>{aria(p)}</title>
          {onSelect && <circle cx={px} cy={py} r="22" fill="transparent" />}
          {b === null ? <path className={styles.join} d={`M${px-4} ${py-4}l8 8m0 -8l-8 8`} /> :
            <circle cx={px} cy={py} r="5" className={styles.total} />}
          {!calibration && dots.length <= 7 && <text x={px} y={py-11}>{display(p.value)}</text>}
        </g>
      </g>;
    })}
  </svg>;
}

function Legend({ row, chart, onSelect, children }: Data & { row: Row; children?: ReactNode }) {
  const p = row.point;
  return <button type="button" className={styles.legend} data-chart-point={p.chart_point_id} onClick={e => onSelect(p, e.currentTarget)}>
    <span>{p.label} · {p.period}<Details row={row} chart={chart} /></span>
    <b>{children ?? `${display(p.value)} ${p.unit}`}</b>
  </button>;
}

function groupBy(rows: Row[], key: (row: Row) => string) {
  const groups = new Map<string, Row[]>();
  for (const row of rows) {
    const group = key(row);
    if (!groups.has(group)) groups.set(group, []);
    groups.get(group)!.push(row);
  }
  return [...groups];
}

export function LineBarTrendChart(data: Data) {
  return groupBy(data.rows, r => r.point.series || data.chart.unit).map(([name, series]) => {
    const values = series.flatMap(r => r.n === null ? [] : [r.n]);
    const min = Math.min(0, ...values), range = Math.max(0, ...values) - min || 1;
    const dots = series.map((row, i) => ({
      x: series.length > 1 ? i / (series.length - 1) : .5,
      y: row.n === null ? null : (row.n - min) / range, row,
    }));
    const periods = series.map(r => r.point.period).join(" ");
    const basis = name === "cumulative" || /累计|前三季度|Q1[-–]Q[234]/i.test(periods) ? "累计" :
      name === "single_quarter" || /单季/.test(periods) ? "单季" : "";
    const latest = series.at(-1)?.point.period;
    const previousYear = latest?.replace(/\d{4}/, year => String(Number(year) - 1));
    const baseline = series.find(r => r.cells.yoy_baseline)?.cells.yoy_baseline ||
      (previousYear !== latest && series.some(r => r.point.period === previousYear) ? previousYear : null);
    return <div key={name}>
      <strong>{["cumulative", "single_quarter"].includes(name) ? data.chart.unit : name}
        {basis && " · " + basis}</strong>
      <small>同比基期 · {baseline || "未提供"}</small>
      {values.length > 0 && <><Plot dots={dots} onSelect={data.onSelect} />
        <div className={styles.ends}><span>{series[0]?.point.period}</span><span>{series.at(-1)?.point.period}</span></div>
      </>}
      {series.map(row => <Legend key={row.point.chart_point_id} row={row} {...data} />)}
    </div>;
  });
}

export function StackedStructureChart(data: Data) {
  const compact = useCompactPlot();
  return groupBy(data.rows, row => row.point.period).map(([period, rows]) => {
    const sum = rows.reduce((total, row) => total + (row.n ?? 0), 0);
    const shares = /%|％|百分比/.test(data.chart.unit);
    const denominator = denominatorFor(rows, shares) ?? 0;
    const valid = denominator > 0;
    let start = 0;
    return <div key={period}>
      <strong>{period} · {valid ? `分母 ${denominator} ${data.chart.unit}` : "明细不完整，无法计算占比"}</strong>
      {valid && <svg className={styles.stack} role="group" aria-label="各项占比">
        {rows.map(({ n, point: p }, i) => {
          const width = n! * 100 / Math.max(denominator, sum);
          const left = start;
          start += width;
          return <rect key={p.chart_point_id} role={compact ? "img" : "button"} tabIndex={compact ? undefined : 0} aria-label={aria(p)}
            x={`${left}%`} y="0" width={`${width}%`} height="44"
            fill={`var(--part${i % 4})`} stroke="var(--surface)"
            onClick={compact ? undefined : e => data.onSelect(p, e.currentTarget)}
            onKeyDown={compact ? undefined : e => {
              if (e.key === "Enter" || e.key === " ") { e.preventDefault(); data.onSelect(p, e.currentTarget); }
            }} />;
        })}
      </svg>}
      {rows.map((row, i) => <Legend key={row.point.chart_point_id} row={row} {...data}>
        <i style={{ backgroundColor: `var(--part${i % 4})` }} />
        {display(row.point.value)} {row.point.unit}{valid && !shares && ` · ${percent(row.n! / denominator)}`}
      </Legend>)}
      {valid && <small>合计 {percent(sum / denominator)} · 舍入差 {Number((100 - 100 * sum / denominator).toFixed(4))} 个百分点</small>}
    </div>;
  });
}

export function EventTimelineChart(data: Data) {
  return <div className={styles.timeline}>{data.rows.map(row =>
    <div key={row.point.chart_point_id}>
      <svg width="18" aria-hidden="true"><path d="M9 0V999" className={styles.rule} />
        <circle cx="9" cy="22" r="5" className={styles.total} /></svg>
      <Legend row={row} {...data} />
    </div>)}</div>;
}

function Reliability({ rows, onSelect }: { rows: Row[]; onSelect?: Select }) {
  const dots = rows.flatMap(row => {
    const c = row.cells;
    const probability = numeric(c.mean_probability ?? c.predicted ?? c.prior_probability ?? c.probability);
    const y = row.n === null ? null : row.n / (row.point.unit.includes("%") ? 100 : 1);
    if (probability === null || probability < 0 || probability > 1 || (y != null && (y < 0 || y > 1))) return [];
    return [{ row, x: probability, y }];
  }).sort((a, b) => a.x - b.x);
  if (!dots.length) return <p>尚无可绘制的预测概率与实际满足率。</p>;
  return <>
    <Plot dots={dots} {...(onSelect && { onSelect })} calibration />
    <small>横轴为平均事前概率，纵轴为实际满足率。虚线表示两者相等。</small>
  </>;
}

export function Chart({ chart, onSelect, onChangeSelect, financialColors = false }: Props) {
  const suppress = chart.suppress_historical_band || (chart.market_structure && (chart.sample_size ?? 0) < 50);
  const band = /历史区间|历史分位|historical.band|percentile/i;
  const visible = suppress ? { ...chart, columns: chart.columns.filter(c => !band.test(c.label + c.key)) } : chart;
  const rows = chart.points.flatMap((point, i) =>
    suppress && band.test(point.label + (point.series ?? "")) ? [] :
      [{ point, cells: chart.rows[i]?.cells ?? {}, n: numeric(point.value) }]);
  const data = { chart: visible, rows, onSelect, onChangeSelect };
  const Visual = {
    waterfall: WaterfallChart, horizontal_peer: HorizontalPeerChart, line_bar: LineBarTrendChart,
    stacked_bar: StackedStructureChart, event_timeline: EventTimelineChart, calibration: Reliability,
  }[chart.kind];
  return <figure className={styles.figure} data-financial={financialColors} data-chart={chart.kind}>
    <figcaption>{chart.takeaway}</figcaption>
    <small>{types[chart.kind]} · {chart.unit}{chart.sample_size != null && ` · n = ${chart.sample_size}`}</small>
    {rows.length ? <Visual {...data} /> : <p>样本不足，暂不展示历史区间。</p>}
    {chart.kind === "calibration" && rows.map(row => <Legend key={row.point.chart_point_id} row={row} {...data} />)}
    <DataTable {...data} />
    <small>来源 · {chart.source}</small>
    <small>依据 · {chart.support}</small>
    <small>另一种解释 · {chart.alternative_explanation}</small>
  </figure>;
}

export function CalibrationChart({ items }: { items: Card[] }) {
  const forecasts = items.filter(item => numeric(item.prior_probability) !== null);
  const mature = forecasts.flatMap(item => {
    const review = item.reviews.at(-1);
    if (!review || !["satisfied", "unsatisfied"].includes(review.ruling)) return [];
    const prior = Number(item.prior_probability), actual = Number(review.ruling === "satisfied");
    return [{ prior, actual, error: numeric(review.brier_error), date: review.reviewed_at }];
  });
  const dates = mature.map(x => Date.parse(x.date));
  const groups = Array.from({ length: 5 }, (_, i) => {
    const bucket = mature.filter(x => Math.min(4, Math.floor(x.prior * 5)) === i);
    const mean = (key: "prior" | "actual" | "error") =>
      bucket.length && bucket.every(item => item[key] !== null)
        ? bucket.reduce((sum, item) => sum + item[key]!, 0) / bucket.length : null;
    const label = `[${i * 20}%, ${(i + 1) * 20}%${i === 4 ? "]" : ")"}`;
    return { label, count: bucket.length, mean: mean("prior"), observed: mean("actual"), brier: mean("error") };
  });
  const rows: Row[] = groups.flatMap(group => group.mean === null ? [] : [{
    n: group.observed,
    cells: { mean_probability: String(group.mean) },
    point: { schema_version: "3.0", chart_point_id: group.label, label: group.label, period: "已核验",
      value: group.observed?.toFixed(4) ?? null, unit: "满足率", is_missing: false, is_corrected: false },
  }]);
  return <figure className={styles.figure}>
    <figcaption>事前概率与实际满足率</figcaption>
    <p>成熟样本 {mature.length} / {forecasts.length}（{forecasts.length ? percent(mature.length / forecasts.length) : "暂无概率判断"}）</p>
    <small>按当前列表中每项判断的最新裁定统计，仅计入有事前概率且已判定满足或未满足的样本。</small>
    {dates.length > 0 && <small>核验期 {clock.format(Math.min(...dates))} 至 {clock.format(Math.max(...dates))}（上海）</small>}
    <Reliability rows={rows} />
    <details className={styles.table}>
      <summary>查看校准分组表</summary>
      <div tabIndex={0} role="region" aria-label="概率校准分组">
        <table><caption>按事前概率分组</caption>
          <thead><tr>{["区间", "样本量", "平均概率", "满足率", "Brier 误差"].map(h => <th key={h} scope="col">{h}</th>)}</tr></thead>
          <tbody>{groups.map(g => <tr key={g.label}><th scope="row">{g.label}</th>
            <td>{g.count}</td><td>{g.mean !== null ? percent(g.mean) : "—"}</td>
            <td>{g.observed !== null ? percent(g.observed) : "—"}</td>
            <td>{g.brier?.toFixed(4) ?? "未评分"}</td></tr>)}</tbody>
        </table>
      </div>
    </details>
  </figure>;
}
