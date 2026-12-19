import { useFinance, type MemoPages } from "./FinanceContext";
import type { ChartDataPointV3, FinancePoint, PriceBarV3, Report } from "./financeTypes";
import { explain } from "./financePresentation";
import { formatDisplayNumber } from "./MemoClaim";

type Tile = { label: string; value?: FinancePoint | undefined; note?: string; detail?: FinancePoint | undefined };


// Display a comparison of the two published closes. Never relabel the full
// sample's simple_return or manufacture a server calculation/trace.
function YearComparison({bars}: {bars: PriceBarV3[]}) {
  const finance = useFinance();
  const last = bars.at(-1);
  if (!last) return null;
  const date = new Date(last.day + "T00:00:00Z");
  const month = date.getUTCMonth();
  date.setUTCFullYear(date.getUTCFullYear() - 1);
  if (date.getUTCMonth() !== month) date.setUTCDate(0);
  const cutoff = date.toISOString().slice(0,10);
  const base = bars.findLast(b => b.day <= cutoff);
  if (!base || date.getTime() - Date.parse(base.day) > 7 * 86400000) return last.day;
  const ids = [...new Set([...base.evidence_ids, ...last.evidence_ids])];
  const change = relativeClose(last.close, base.close);
  if (!base.evidence_ids.length || !last.evidence_ids.length || !change) return last.day;
  return <button type="button" title={base.day + " → " + last.day}
    onClick={() => finance?.openSource(ids)}>近 1 年 {change}</button>;
}

function relativeClose(last: string, base: string) {
  // Align integer significands, then round the percentage to two places (half even).
  const decimal = (value: string) => {
    const [raw = "", exponent = "0"] = value.toLowerCase().split("e");
    return {n: BigInt(raw.replace(".", "")), scale: (raw.split(".")[1]?.length ?? 0) - Number(exponent)};
  };
  const a = decimal(last), b = decimal(base);
  if (b.n <= 0n || Math.abs(a.scale - b.scale) > 256) return;
  const end = a.n * 10n ** BigInt(Math.max(0, b.scale - a.scale));
  const start = b.n * 10n ** BigInt(Math.max(0, a.scale - b.scale));
  const delta = (end < start ? start - end : end - start) * 10000n;
  let value = delta / start;
  const twice = 2n * (delta % start);
  if (twice > start || (twice === start && value % 2n)) value++;
  return (value === 0n ? "" : end < start ? "−" : "+") + value / 100n + "." + String(value % 100n).padStart(2,"0") + "%";
}

function Amount({point, currency}: {point: FinancePoint; currency: string | undefined}) {
  const finance = useFinance();
  const raw = "close" in point ? point.close : point.value;
  const unit = "close" in point ? currency : point.unit;
  if (raw == null) return <span title={"value" in point ? explain(point.incomparable_reason) : undefined}>—</span>;
  const number = formatDisplayNumber(raw);
  return <button type="button" onClick={() => finance?.openSource(point)}>
    {number}<small>{unit}</small>
  </button>;
}

export function hasMemoSnapshotData(pages: MemoPages, report: Report): boolean {
  const {day, week, overview, fy, quarter, ttm} = pages;
  const market = day?.market?.bars.length ? day : week;
  const ref = report.subjects?.[0]?.ref;
  if (market?.market?.bars.length && (!ref || market.market.subject_ref === ref)) return true;
  return [quarter, fy, overview, ttm].some(page =>
    page?.series.some(s => (!ref || s.subject_ref === ref) && (s.role === "summary" || s.role === "value") && s.points.length)
  );
}

export function MemoSnapshot({pages, report}: {pages: MemoPages; report: Report}) {
  const {day, week, overview, fy, quarter, ttm} = pages;
  const market = day?.market?.bars.length ? day : week;
  const ref = report.subjects?.[0]?.ref;
  const financials = [quarter, fy, overview, ttm];
  const sources = [market, ...financials];
  function metric(id: string, role?: string, period?: string, financial = false): ChartDataPointV3 | undefined {
    for (const page of financial ? financials : sources) {
      const series = page?.series.find(s => (!ref || s.subject_ref === ref) && s.metric_id === id &&
        (role ? s.role === role : s.role === "summary" || s.role === "value") && s.points.length);
      const point = period ? series?.points.find(p => p.period === period) : series?.points.at(-1);
      if (point) return point;
    }
  }
  function income(label: string, id: string): Tile {
    const value = metric(id, "value", undefined, true);
    return {label, value, note: "同比", detail: value && metric(id, "yoy", value.period, true)};
  }
  function valuation(id: string): Tile {
    return {label: id.toUpperCase() + "-TTM", value: metric(id + "_ttm"),
      note: "5Y 分位", detail: metric(id + "_percentile_5y")};
  }
  const close = market?.market?.bars.at(-1);
  const revenue = income("营业收入", "revenue");
  const tiles: Tile[] = close && (!ref || market?.market?.subject_ref === ref) ? [
    {label: "最新收盘", value: close, note: "近 1 年", detail: metric("return_1y") ?? metric("simple_return_1y")},
    {label: "总市值", value: metric("market_cap")},
    valuation("pe"), valuation("ps"), revenue,
    {label: "5 年最大回撤", value: metric("max_drawdown"), note: "当前", detail: metric("drawdown")},
  ] : [
    revenue, income("净利润", "net_income"),
    {label: "毛利率", value: metric("gross_margin")},
    {label: "净利率", value: metric("net_margin")},
    {label: "经营现金流", value: metric("cfo"), note: "FCF", detail: metric("fcf")},
    {label: "ROE", value: metric("roe")},
  ];
  if (!tiles.some(tile => tile.value || tile.detail)) return null;
  return <dl className="memo-strip" aria-label="跨周期核心快照">
    {tiles.map(({label, value, note, detail}) => <div key={label}>
      <dt>{label}{value && "period" in value && detail && (note === "同比" || note === "FCF") && <small> · {value.period.split("/").at(-1)}</small>}</dt>
      <dd>{value ? <Amount point={value} currency={market?.market?.currency}/> : "—"}</dd>
      <dd>{detail ? <>{note} <Amount point={detail} currency={undefined}/></> :
        value && ("period" in value ? value.period : <YearComparison bars={market?.market?.bars ?? []}/>)}</dd>
    </div>)}
  </dl>;
}
