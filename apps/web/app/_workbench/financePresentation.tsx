import type { AnalysisSourceV3 } from "./financeTypes";
import { Badge } from "./ui";

const reasons: Record<string, string> = {
  source_unavailable: "暂无可用来源", market_display_not_granted: "尚未获得行情展示权限",
  valuation_inputs_unavailable: "缺少估值所需的股价或股本", period_mismatch: "财务期间不一致",
  insufficient_samples: "有效样本不足", non_contiguous_trading_days: "交易日数据有缺口，已分段计算",
  not_applicable: "不适用", legacy_snapshot_absent: "此版本没有分析快照",
  incomplete_week: "本周交易数据不完整", nonpositive_base: "基期数值非正，无法计算增速",
  insufficient_quarters: "连续季度不足", revision_conflict: "同一期间存在冲突的披露值",
  capex_sign_unverified: "资本支出方向待核实", quality_assessment_unavailable: "缺少可比的质量指标",
  adr_ratio_unverified: "ADR 存托股换算比未核验，暂不折算总市值与估值倍数",
  split_basis_unverified: "历史拆股股本口径未完全对齐，对应区间不展示估值倍数",
  historical_split_series_unavailable: "历史回测截点早于复权行情采集日，不回填未来复权序列",
  preview_truncated: "图表只预览部分数据，发布后可按页查看完整结果。",
  missing: "存在缺失值", percent: "含百分比", thousands: "含千位分隔符", negative: "含负数", date_format: "请确认日期格式",
};
const metrics: Record<string, string> = {
  revenue:"营业收入", gross_profit:"毛利润", net_income:"净利润", operating_income:"营业利润", rd:"研发费用",
  assets:"资产总额", liabilities:"负债总额", equity:"股东权益", receivables:"应收账款", inventory:"存货", cash:"现金及现金等价物",
  cfo:"经营现金流", capex:"资本支出", fcf:"简化自由现金流", investing_cf:"投资现金流", financing_cf:"筹资现金流",
  gross_margin:"毛利率", operating_margin:"营业利润率", net_margin:"净利率", rd_ratio:"研发费用率",
  roe:"净资产收益率", cash_conversion:"盈利现金转化率", revenue_mix:"收入构成", percentile:"历史分位",
  market_cap:"总市值", pe_ttm:"市盈率(PE-TTM)", ps_ttm:"市销率(PS-TTM)",
  diluted_shares:"摊薄股数", common_shares:"普通股股数", eps_diluted:"摊薄每股收益",
  sga:"销售及管理费用", depreciation:"折旧与摊销", short_term_investments:"短期投资",
  "us-eod-market":"美股日线行情",
};

export function explain(reason?: string | null) {
  if (!reason) return "";
  const [code, ...rest] = reason.split(" ");
  const text = code && Object.hasOwn(reasons, code) && reasons[code];
  if (!text) return reason;
  const detail = rest.join(" ");
  const label = Object.hasOwn(metrics, detail) ? metrics[detail] : Object.hasOwn(reasons, detail) ? reasons[detail] : detail;
  return detail ? label + " · " + text : text;
}

export function Gaps({gaps}: {gaps: string[]}) {
  const messages = [...new Set(gaps.filter(g => g !== "not_applicable").map(explain))];
  return messages.length ? <div className="fa-gap">{messages.map(text => <Badge key={text}>{text}</Badge>)}</div> : null;
}

export function filings(sources: AnalysisSourceV3[]) {
  const groups = new Map<string, {key:string; title:string; date:string; ids:string[]}>();
  for (const source of sources) {
    const date = source.disclosed_at?.slice(0,10);
    if (!date) continue;
    // Different filings may share an issuer landing page.
    const key = JSON.stringify([source.url, source.title, date]);
    const group = groups.get(key) ?? {key, title:source.title, date, ids:[]};
    if (!group.ids.includes(source.evidence_id)) group.ids.push(source.evidence_id);
    groups.set(key, group);
  }
  return [...groups.values()];
}
