import { expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { Reader } from "./Reader";
import { FinanceContext } from "./FinanceContext";
import { waterfall } from "./Charts.fixture";
import type { Schema } from "./shared";

const version = { schema_version: "3.0" } as const;
const as_of = "2026-11-03T08:00:00Z";
const block = {
  ...version, category: "inference", direction: "down", claim_id: "c1",
  text: "应收增加不等于客户逾期。", evidence_ids: ["E04"],
} as const;
const report: Schema["ReportVersionV3"] = {
  ...version, session_id: "session", version: 2, title: "利润与现金", scope: "合并口径",
  as_of, model_mode: "offline_deterministic", model_id: "offline", data_authenticity: "synthetic_demo",
  completeness_status: "partial", subjects: [], methods_ledger: [],
  summary_30s: {
    ...version, headline: "利润增长，现金减少", core_answer: "主要由经营性应收项目变化驱动。",
    counter_evidence_or_gap: "缺少期后回款数据。", next_step: "核实全年比率。",
    metrics: [{ ...version, metric_id: "ratio", label: "现金净流量 / 净利润", direction: "down",
      period: "2026Q1-Q3", unit: "%", value: "60", calculation_id: "ratio" }],
  },
  calculations: [{ ...version, calculation_id: "ratio", period: "2026Q1-Q3", scope: "合并",
    operator: "ratio", operands: ["72", "120"], operand_evidence_ids: ["E06", "E02"], result: "60", unit: "%" }],
  charts_3m: [waterfall],
  sections_full: [{ ...version, anchor: "cash", title: "回款与账期",
    plain_blocks: [{ ...block, evidence_ids: ["E04"] }],
    professional_blocks: [{ ...block, evidence_ids: ["E04"], text: "无法由应收增量直接推断客户逾期。" }],
  }],
  quality_dimensions: [
    { ...version, dimension: "分红", required: true, score: "0" },
    { ...version, dimension: "偿债能力", required: true, score: null, unscored_reason: "缺少短期负债" },
  ],
  total_score: null,
};

const evidence: Schema["EvidenceDrilldownV3"] = {
  ...version, as_of, evidence_id: "E04", document_key: "现金流量表", document_version: "v1",
  section_path: ["补充资料"], redacted: false, excerpt: "经营性应收项目的减少",
  revision_chain: [{ ...version, disclosed_at: as_of, known_at: as_of, revision_no: 2,
    previous_value: "72", corrected_value: "78", summary_of_change: "更正重述" }],
  table_preview: {
    ...version, title: "现金变动", inherited_header_rows: [["科目", "本期"]], inherited_unit: "百万元",
    first_page: 7, last_page: 8, highlighted_col_idx: 1, highlighted_row_idx: 2,
    cells: [{ ...version, row_idx: 2, col_idx: 1, text: "-55", page: 8 },
      { ...version, row_idx: 2, col_idx: 0, text: "应收", page: 7 }],
  },
};

function mount(current = report, parent?: { sessionId: string; version: number }) {
  const onOpen = vi.fn();
  const onTrack = vi.fn();
  const fetcher = vi.fn<typeof fetch>();
  vi.stubGlobal("fetch", fetcher);
  render(<div className="wb"><Reader report={current} parent={parent} onOpen={onOpen} onTrack={onTrack} /></div>);
  return { onOpen, onTrack, fetcher };
}

const result = (data: unknown) => Response.json({ data });
const click = (name: string | RegExp) => fireEvent.click(screen.getByRole("button", { name }));

it.each([["official_filing", "SEC 10-Q"], ["governed_web", "Web"]] as const)(
  "opens the selected %s citation in the published snapshot in both reading modes", (kind, label) => {
    const openSource = vi.fn();
    const source = {
      schema_version: "3.1", kind, evidence_id: "E04", source_id: "source", title: "10-Q", locator: "Item 2",
      url: null, disclosed_at: as_of, known_at: as_of, retrieved_at: as_of,
    } as const;
    render(<FinanceContext.Provider value={{ sources: [source], openSource }}>
      <Reader report={report} onOpen={vi.fn()} onTrack={vi.fn()} />
    </FinanceContext.Provider>);
    click("核查引用 " + label + " · E04");
    click("专业投研");
    click("核查引用 " + label + " · E04");
    expect(openSource).toHaveBeenCalledTimes(2);
    expect(openSource).toHaveBeenCalledWith("E04");
  },
);

it("distinguishes zero scores from required missing dimensions and keeps citations in both styles", () => {
  mount();
  expect(screen.getByText("0.0")).toBeTruthy();
  expect(screen.getAllByText("未评分")).toHaveLength(2);
  expect(screen.getByText("缺少短期负债")).toBeTruthy();
  click("专业投研");
  expect(screen.getByText("无法由应收增量直接推断客户逾期。")).toBeTruthy();
  expect(screen.getByRole("button", { name: "核查引用 E04" })).toBeTruthy();
});

it.each([[/经营性应收项目.*-55/, "E04"], [/净变化.*-38/, "E06"]] as const)(
  "opens source from %s and restores focus and scroll", async (name, id) => {
    const { fetcher } = mount();
    fetcher.mockResolvedValueOnce(result(evidence));
    const article = screen.getByRole("article");
    article.scrollTop = 621;
    const anchor = screen.getByRole("button", { name });
    fireEvent.click(anchor);
    const drawer = screen.getByRole("dialog", { name: "核查侧栏" });
    expect(await within(drawer).findByText("经营性应收项目的减少")).toBeTruthy();
    expect(fetcher.mock.calls[0]?.[0]).toBe("/api/v3/research-sessions/session/evidence/" + id + "?version=2");
    expect(within(drawer).getByText(/72 → 78/)).toBeTruthy();
    expect(within(drawer).getByText("本期")).toBeTruthy();
    expect(drawer.querySelector("mark")?.textContent).toBe("-55");
    article.scrollTop = 0;
    click("关闭核查侧栏");
    expect(document.activeElement).toBe(anchor);
    expect(article.scrollTop).toBe(621);
  }
);

it("shows exact formula from the selected metric while withholding redacted text and tables", async () => {
  const { fetcher } = mount();
  fetcher.mockResolvedValueOnce(result({ ...evidence, redacted: true, redaction_reason: "已撤回" }));
  click(/现金净流量 \/ 净利润/);
  expect(await screen.findByText(/72 ÷ 120 × 100 = 60 %/)).toBeTruthy();
  expect(screen.getByText(/已撤回/)).toBeTruthy();
  expect(screen.queryByText("经营性应收项目的减少")).toBeNull();
  expect(screen.queryByRole("region", { name: "原表数据" })).toBeNull();
});

it("locks quick questions to the selected claim and confirms the extra budget before opening the linked study", async () => {
  const { fetcher, onOpen } = mount();
  fetcher.mockResolvedValueOnce(result({ answer: "不能确定", evidence_ids: [] }))
    .mockResolvedValueOnce(result({ answer: "将增加同行对比", additional_scope: ["同行公告"], estimated_budget_units: "12" }))
    .mockResolvedValueOnce(result({ answer: "已创建", accepted: { session_id: "child" } }));
  click(/选择推断/);
  click("解释一下");
  await waitFor(() => expect(screen.getAllByText("不能确定").length).toBeGreaterThan(0));
  const body = (i: number) => JSON.parse(String(fetcher.mock.calls[i]?.[1]?.body));
  expect(body(0)).toMatchObject({ mode: "grounded_qa", report_version: 2, selection_ref: { claim_id: "c1" }, quick_action: "explain" });
  expect(body(0)).not.toHaveProperty("confirmed_budget_units");
  click("继续调查");
  fireEvent.change(screen.getByLabelText("追问内容"), { target: { value: "继续查同行" } });
  click("预览调查范围");
  expect(await screen.findByText(/预计费用 · 12/)).toBeTruthy();
  expect(onOpen).not.toHaveBeenCalled();
  expect(body(1)).not.toHaveProperty("confirmed_budget_units");
  click("确认继续调查");
  await waitFor(() => expect(onOpen).toHaveBeenCalledWith("child"));
  expect(body(2)).toEqual({ ...body(1), confirmed_budget_units: "12" });
});

it("previews the selected export version and scope before any download", async () => {
  const { fetcher } = mount();
  fetcher.mockResolvedValueOnce(result({ as_of, scope: "摘要", report_version: 2, estimated_pages: 1, evidence_appendix: ["脚注一"] }))
    .mockResolvedValueOnce(result({ as_of, scope: "全文", report_version: 2, estimated_pages: 4, evidence_appendix: ["脚注二"] }));
  click("导出");
  expect(await screen.findByText("脚注一")).toBeTruthy();
  click("完整报告 PDF");
  expect(await screen.findByText("脚注二")).toBeTruthy();
  expect(fetcher).toHaveBeenCalledTimes(2);
  expect(JSON.parse(String(fetcher.mock.calls[1]?.[1]?.body))).toMatchObject({
    preview_only: true, export_kind: "full_report_pdf", report_version: 2,
  });
});

it("compares evidence, unresolved gaps and corrections for the selected version pair", async () => {
  const { fetcher } = mount();
  fetcher.mockResolvedValueOnce(result({ base: 1, target: 2, items: [
    { kind: "corrected_evidence", description: "应收重述", before: "-75", after: "-69", evidence_ids: ["E04"] },
    { kind: "metric", description: "现金流比率", before: "60%", after: "65%", evidence_ids: ["E06"] },
    { kind: "unresolved", description: "客户逾期原因", evidence_ids: [] },
  ] })).mockResolvedValueOnce(result({ ...report, version: 1 }));
  click("比较版本");
  const dialog = within(screen.getByRole("dialog", { name: "比较版本" }));
  expect(await dialog.findByText(/尚未解决 · 客户逾期原因/)).toBeTruthy();
  expect(dialog.getByText("-75")).toBeTruthy();
  expect(dialog.getByText("-69")).toBeTruthy();
  expect(dialog.getByText("65%")).toBeTruthy();
  expect(fetcher.mock.calls[0]?.[0]).toBe("/api/v3/research-sessions/session/versions/compare?base=1&target=2");
});

it("retains a follow-up draft and replays the same idempotency key after a connection loss", async () => {
  const { fetcher } = mount();
  fetcher.mockRejectedValueOnce(new Error("offline")).mockResolvedValueOnce(result({ answer: "不能确定", evidence_ids: [] }));
  fireEvent.change(screen.getByLabelText("追问内容"), { target: { value: "应收变化代表逾期吗" } });
  click("发送追问");
  await screen.findByRole("alert");
  expect(screen.getByDisplayValue("应收变化代表逾期吗")).toBeTruthy();
  click("发送追问");
  await screen.findByText("不能确定");
  const key = (i: number) => new Headers(fetcher.mock.calls[i]?.[1]?.headers).get("Idempotency-Key");
  expect(key(0)).toBeTruthy();
  expect(key(1)).toEqual(key(0));
});

const subtraction: Schema["CalculationTraceV3"] = {
  ...version, calculation_id: "yc26r1:delta_cash", period: "2026Q3 / 2025Q3", scope: "consolidated",
  unit: "百万元", operator: "subtract", operands: ["72", "110"], operand_evidence_ids: ["E06", "E05"], result: "-38",
};

it.each(["metric", "claim"])("recalculates net change via a published %s rather than the ending point", async (kind) => {
  const metric = {
    ...version, metric_id: "delta", label: "现金净流量变动", direction: "down" as const,
    calculation_id: subtraction.calculation_id, value: "-38", unit: "百万元", period: subtraction.period,
  };
  const claim = { ...block, claim_id: "change", calculation_id: subtraction.calculation_id, evidence_ids: ["E06", "E05"] };
  const { fetcher } = mount({
    ...report, calculations: [subtraction],
    summary_30s: { ...report.summary_30s, metrics: kind === "metric" ? [metric] : [] },
    sections_full: [{ ...report.sections_full[0]!, plain_blocks: [claim], professional_blocks: [claim] }],
  });
  fetcher.mockResolvedValueOnce(result(evidence)).mockResolvedValueOnce(result({ answer: "净变化为 -38", evidence_ids: [] }));
  click(/净变化.*-38/);
  expect(await screen.findByText("72 − 110 = -38 百万元")).toBeTruthy();
  click("关闭核查侧栏");
  click("重新计算");
  await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(2));
  const body = JSON.parse(String(fetcher.mock.calls[1]?.[1]?.body));
  expect(body.selection_ref).toEqual({ ...version, ...(kind === "metric" ? { metric_id: "delta" } : { claim_id: "change" }) });
  expect(body.quick_action).toBe("recalculate");
  await screen.findAllByText("净变化为 -38");
});

it("keeps both operand references and clears unsupported quick actions for an unbound net change", async () => {
  const { fetcher } = mount();
  fetcher.mockResolvedValueOnce(result(evidence));
  click(/选择推断/);
  click(/净变化.*-38/);
  const drawer = within(screen.getByRole("dialog"));
  expect(await drawer.findByText("净变化 · 72 − 110 = -38 百万元")).toBeTruthy();
  expect(drawer.getByRole("button", { name: "E06" })).toBeTruthy();
  expect(drawer.getByRole("button", { name: "E05" })).toBeTruthy();
  click("关闭核查侧栏");
  expect(screen.queryByRole("button", { name: "重新计算" })).toBeNull();
  expect(fetcher).toHaveBeenCalledTimes(1);
});

it.each([true, false])("replaces a metric selection with the exact summary claim when bound (%s)", async (bound) => {
  const answer = bound ? block.text : report.summary_30s.core_answer;
  const { fetcher } = mount({ ...report, summary_30s: { ...report.summary_30s, core_answer: answer } });
  fetcher.mockResolvedValueOnce(result(evidence)).mockResolvedValueOnce(result({ answer: "已核对摘要", evidence_ids: [] }));
  click(/现金净流量 \/ 净利润/);
  await screen.findByText("经营性应收项目的减少");
  click("关闭核查侧栏");
  const summary = screen.getByRole("article").querySelector(".rr-answer")!;
  const range = document.createRange();
  range.selectNodeContents(summary);
  const selected = window.getSelection()!;
  selected.removeAllRanges();
  selected.addRange(range);
  fireEvent.mouseUp(summary);
  selected.removeAllRanges();
  fireEvent.change(screen.getByLabelText("追问内容"), { target: { value: "核对这句话" } });
  click("发送追问");
  await screen.findByText("已核对摘要");
  const body = JSON.parse(String(fetcher.mock.calls[1]?.[1]?.body));
  expect(body.selection_ref).toEqual(bound ? { ...version, claim_id: "c1" } : null);
});

function disclosure(revision: number): Schema["ReportVersionV3"] {
  const prefix = "yc26r" + revision + ":";
  const old = revision === 1;
  const trace = {
    ...subtraction, calculation_id: prefix + "delta_receivables", operands: [old ? "-75" : "-69", "-20"],
    operand_evidence_ids: [prefix + "receivables", prefix + "prior_receivables"], result: old ? "-55" : "-49",
  };
  const card = { ...version, direction: "unknown" as const, period: "2026Q3", unit: "百万元" };
  return {
    ...report, version: old ? 3 : 1, session_id: old ? "parent" : "fork",
    as_of: old ? "2026-10-31T10:00:00Z" : as_of, calculations: [trace],
    gaps: ["仍缺账龄"], summary_30s: { ...report.summary_30s, core_answer: old ? "原判断" : "修订判断", metrics: [
      { ...card, metric_id: prefix + "cash", label: "经营净现金流", value: old ? "72" : "78", evidence_ids: [prefix + "cash"] },
      { ...card, metric_id: prefix + "ratio", label: "比率", value: old ? "60" : "65", unit: "%" },
    ] },
    charts_3m: [{ ...waterfall, chart_id: "fingerprint-" + revision, points: waterfall.points.map((pt, index) => index !== 2 ? pt : {
      ...pt, calculation_id: trace.calculation_id, chart_point_id: trace.calculation_id,
      value: trace.result, evidence_ids: trace.operand_evidence_ids, is_corrected: !old,
    }) }],
  };
}

const parent = { sessionId: "parent", version: 3 };

it("supplements an incomplete intra-session diff and rejects a misleading change across currencies", async () => {
  const original = { ...disclosure(1), version: 1, session_id: "fork" };
  original.summary_30s.metrics[0]!.unit = "百万美元";
  const { fetcher } = mount({ ...disclosure(2), version: 2 });
  fetcher.mockResolvedValueOnce(result({ base: 1, target: 2, items: [
    { kind: "metric", description: "经营净现金流", before: "72", after: "78", evidence_ids: [] },
  ] })).mockResolvedValueOnce(result(original));
  click("比较版本");
  const dialog = within(screen.getByRole("dialog"));
  await dialog.findByText(/不可比 · 经营净现金流/);
  expect(dialog.queryByText(/数字变化 · 经营净现金流/)).toBeNull();
  expect(dialog.getByText("-75百万元")).toBeTruthy();
  expect(dialog.getByText("-69百万元")).toBeTruthy();
  expect(fetcher.mock.calls[1]?.[0]).toBe("/api/v3/research-sessions/fork/results/1");
});

it("compares a first-version fork to the authorized frozen parent with independent dates and revised evidence", async () => {
  const { fetcher } = mount(disclosure(2), parent);
  fetcher.mockResolvedValueOnce(result(disclosure(1)));
  click("比较版本");
  expect(screen.getByRole("option", { name: "父研究版本 v3" })).toBeTruthy();
  const dialog = within(screen.getByRole("dialog"));
  expect(await dialog.findByText(/更正依据/)).toBeTruthy();
  expect(fetcher.mock.calls[0]?.[0]).toBe("/api/v3/research-sessions/parent/results/3");
  for (const value of ["-75百万元", "-69百万元", "72百万元", "78百万元", "60%", "65%", "原判断", "修订判断"]) {
    expect(dialog.getByText(value)).toBeTruthy();
  }
  expect(dialog.getByText(/尚未解决 · 仍缺账龄/)).toBeTruthy();
  expect(dialog.getByText(/父研究 v3.*10月31日/)).toBeTruthy();
  expect(dialog.getByText(/本研究 v1.*11月3日/)).toBeTruthy();
  expect(dialog.getByText("yc26r1:receivables")).toBeTruthy();
  expect(dialog.getByText("yc26r2:receivables")).toBeTruthy();
});

it.each([403, 404])("fails closed when parent access returns %s", async (status) => {
  const { fetcher } = mount(disclosure(2), parent);
  fetcher.mockResolvedValueOnce(Response.json({ detail: "forbidden" }, { status }));
  click("比较版本");
  const dialog = within(screen.getByRole("dialog"));
  await dialog.findByRole("alert");
  expect(dialog.queryByRole("table")).toBeNull();
  expect(fetcher).toHaveBeenCalledTimes(1);
});

it("marks period, unit and scope conflicts even if a metric's numeric values match", async () => {
  const previous = disclosure(1);
  previous.scope = "母公司";
  previous.summary_30s.metrics[0] = { ...previous.summary_30s.metrics[0]!, period: "2026H1", unit: "亿元", value: "78" };
  const { fetcher } = mount(disclosure(2), parent);
  fetcher.mockResolvedValueOnce(result(previous));
  click("比较版本");
  const dialog = within(screen.getByRole("dialog"));
  expect(await dialog.findByText(/不可比 · 经营净现金流/)).toBeTruthy();
  expect(dialog.getByText(/口径不同.*期间不同.*单位或币种不同/)).toBeTruthy();
});

it("shows all resolved scope entries and invalidates confirmation on question or source edits", async () => {
  const { fetcher } = mount();
  const scope = ["新增对象：汉江机电 XSHE:000998", "沿用来源：仅正式披露", "信息截止：2026-11-03 16:00"];
  fetcher.mockImplementation(async () => result({ answer: "已解析", additional_scope: scope, estimated_budget_units: "0" }));
  click("继续调查");
  const question = screen.getByLabelText("追问内容");
  const sources = screen.getByLabelText(/补充来源/);
  fireEvent.change(question, { target: { value: "查同行" } });
  click("预览调查范围");
  const preview = within(await screen.findByRole("dialog"));
  scope.forEach((entry) => expect(preview.getByText(entry)).toBeTruthy());
  expect(preview.getByText(/预计费用 · 0/)).toBeTruthy();
  fireEvent.change(question, { target: { value: "查汉江" } });
  expect(screen.queryByRole("dialog")).toBeNull();
  click("预览调查范围");
  await screen.findByRole("dialog");
  fireEvent.change(sources, { target: { value: "synthetic-disclosures" } });
  expect(screen.queryByRole("dialog")).toBeNull();
  click("预览调查范围");
  await screen.findByRole("dialog");
  expect(JSON.parse(String(fetcher.mock.calls[2]?.[1]?.body))).toMatchObject({
    question: "查汉江", additional_sources: ["synthetic-disclosures"],
  });
});

it.each([
  ["【业绩拐点】营收 35,082 百万美元，同比增长 +114.2%。", "业绩拐点", ["35,082 百万美元", "+114.2%"]],
  ["**估值**：截至 2026-10-25 的市盈率为 38.5 倍。", "估值", ["2026-10-25", "38.5 倍"]],
  ["盈利质量：毛利率为 62.4%。", "盈利质量", ["62.4%"]],
] as const)("renders a prose claim with the lead and original financial values in %s", (text, lead, values) => {
  const section = report.sections_full[0]!;
  const claim = { ...block, text, evidence_ids: ["E04"], alternative_explanation: "基数偏低" };
  const { onTrack } = mount({ ...report, sections_full: [{ ...section, plain_blocks: [claim] }] });
  expect(screen.getByText(lead).tagName).toBe("STRONG");
  for (const value of values) expect(screen.getByText(value).classList.contains("rr-number")).toBe(true);
  expect(screen.getByText(/替代解释：基数偏低/).tagName).toBe("BLOCKQUOTE");
  expect(screen.queryByRole("button", { name: text })).toBeNull();
  click("跟踪假设 · " + text);
  expect(onTrack).toHaveBeenCalledWith(text, { ...version, claim_id: "c1" });
});

it("opens all cited cells for one filing, isolates earlier filings and groups a web host", () => {
  const openSource = vi.fn();
  const sources: Schema["AnalysisSourceV3"][] = Array.from({ length: 8 }, (_, i) => ({
    schema_version: "3.1", kind: i < 6 ? "official_filing" : "governed_web",
    source_id: i < 6 ? "sec-edgar" : "governed-web", title: i < 6 ? "XNAS:NVDA 10-Q" : "消息" + i,
    evidence_id: "E" + i, locator: "Cell " + i, known_at: as_of, retrieved_at: as_of,
    disclosed_at: i === 5 ? "2025-01-01T00:00:00Z" : as_of,
    url: i < 6 ? "https://www.sec.gov/Archives/report" : "https://news.example.org/" + i,
  }));
  const section = report.sections_full[0]!;
  const claim = { ...block, evidence_ids: [...sources.map(s => s.evidence_id), "E0"] };
  const current = { ...report, sections_full: [{ ...section, plain_blocks: [claim] }] };
  render(<FinanceContext.Provider value={{ sources, openSource }}>
    <Reader report={current} onOpen={vi.fn()} onTrack={vi.fn()} />
  </FinanceContext.Provider>);
  expect(screen.getAllByRole("button", { name: /核查引用/ })).toHaveLength(3);
  fireEvent.click(screen.getByText("[10-Q · 5]"));
  expect(openSource).toHaveBeenLastCalledWith(["E0", "E1", "E2", "E3", "E4"]);
  fireEvent.click(screen.getByText("[10-Q]"));
  expect(openSource).toHaveBeenLastCalledWith("E5");
  fireEvent.click(screen.getByText("[Web · news.example.org · 2]"));
  expect(openSource).toHaveBeenLastCalledWith(["E6", "E7"]);
});

it("opens the exact report calculation from a compact claim citation", async () => {
  const section = report.sections_full[0]!;
  const claim = { ...block, calculation_id: "ratio", evidence_ids: ["E04"] };
  const { fetcher } = mount({ ...report, sections_full: [{ ...section, plain_blocks: [claim] }] });
  fetcher.mockResolvedValue(result(evidence));
  click("查看复算 · " + block.text);
  expect(await screen.findByText(/72 ÷ 120 × 100 = 60 %/)).toBeTruthy();
});

it("renders [20-F · N] and [6-K] badges in MemoClaim for ADR official filings", () => {
  const openSource = vi.fn();
  const sources: Schema["AnalysisSourceV3"][] = [
    { schema_version: "3.1", kind: "official_filing", source_id: "sec-edgar", title: "XNYS:TSM 20-F",
      evidence_id: "tsm1", locator: "Item 5", known_at: as_of, retrieved_at: as_of, disclosed_at: as_of,
      url: "https://www.sec.gov/Archives/tsm-20f" },
    { schema_version: "3.1", kind: "official_filing", source_id: "sec-edgar", title: "XNYS:TSM 20-F",
      evidence_id: "tsm2", locator: "Item 18", known_at: as_of, retrieved_at: as_of, disclosed_at: as_of,
      url: "https://www.sec.gov/Archives/tsm-20f" },
    { schema_version: "3.1", kind: "official_filing", source_id: "sec-edgar", title: "XNYS:TSM 6-K",
      evidence_id: "tsm3", locator: "Exhibit 99.1", known_at: as_of, retrieved_at: as_of, disclosed_at: as_of,
      url: "https://www.sec.gov/Archives/tsm-6k" },
  ];
  const section = report.sections_full[0]!;
  const claim = { ...block, evidence_ids: ["tsm1", "tsm2", "tsm3"] };
  render(<FinanceContext.Provider value={{ sources, openSource }}>
    <Reader report={{ ...report, sections_full: [{ ...section, plain_blocks: [claim] }] }} onOpen={vi.fn()} onTrack={vi.fn()} />
  </FinanceContext.Provider>);
  fireEvent.click(screen.getByText("[20-F · 2]"));
  expect(openSource).toHaveBeenLastCalledWith(["tsm1", "tsm2"]);
  fireEvent.click(screen.getByText("[6-K]"));
  expect(openSource).toHaveBeenLastCalledWith("tsm3");
});

it("deduplicates multi-year daily market_data bars into a single grouped citation pill", () => {
  const openSource = vi.fn();
  const sources: Schema["AnalysisSourceV3"][] = ["2024-05-30", "2024-05-31", "2026-12-18"].map((day) => ({
    schema_version: "3.1",
    kind: "market_data",
    source_id: "us-eod-market",
    title: "XNAS:NVDA",
    evidence_id: "bar:XNAS:NVDA:" + day,
    locator: day,
    known_at: as_of,
    retrieved_at: as_of,
    disclosed_at: day + "T21:00:00Z",
    url: null,
  }));
  const section = report.sections_full[0]!;
  const claim = { ...block, evidence_ids: sources.map((s) => s.evidence_id) };
  render(<FinanceContext.Provider value={{ sources, openSource }}>
    <Reader report={{ ...report, sections_full: [{ ...section, plain_blocks: [claim] }] }} onOpen={vi.fn()} onTrack={vi.fn()} />
  </FinanceContext.Provider>);
  expect(screen.getAllByRole("button", { name: /核查引用/ })).toHaveLength(1);
  fireEvent.click(screen.getByText("[XNAS:NVDA · 3]"));
  expect(openSource).toHaveBeenLastCalledWith([
    "bar:XNAS:NVDA:2024-05-30",
    "bar:XNAS:NVDA:2024-05-31",
    "bar:XNAS:NVDA:2026-12-18",
  ]);
});

it("collapses >3 official_filing groups by SEC form type and formats 28-digit decimals to 2dp", () => {
  const openSource = vi.fn();
  const filings: Schema["AnalysisSourceV3"][] = [
    ...["2024-05-01", "2024-08-01", "2024-11-01", "2025-05-01"].flatMap((d, idx) => [
      {
        schema_version: "3.1" as const, kind: "official_filing" as const, source_id: "sec-edgar",
        title: "XNAS:NVDA 10-Q", evidence_id: `q${idx}_a`, locator: "Income", known_at: as_of,
        retrieved_at: as_of, disclosed_at: `${d}T00:00:00Z`, url: `https://www.sec.gov/Archives/q${idx}`,
      },
      {
        schema_version: "3.1" as const, kind: "official_filing" as const, source_id: "sec-edgar",
        title: "XNAS:NVDA 10-Q", evidence_id: `q${idx}_b`, locator: "Shares", known_at: as_of,
        retrieved_at: as_of, disclosed_at: `${d}T00:00:00Z`, url: `https://www.sec.gov/Archives/q${idx}`,
      },
    ]),
    ...["2025-02-26", "2026-02-25"].map((d, idx) => ({
      schema_version: "3.1" as const, kind: "official_filing" as const, source_id: "sec-edgar",
      title: "XNAS:NVDA 10-K", evidence_id: `k${idx}`, locator: "Annual", known_at: as_of,
      retrieved_at: as_of, disclosed_at: `${d}T00:00:00Z`, url: `https://www.sec.gov/Archives/k${idx}`,
    })),
  ];
  const section = report.sections_full[0]!;
  const claim = {
    ...block,
    text: "【毛利率复算】2026年毛利率为 74.92060684287479236167348890430533%，营业收入 115844 百万美元。",
    evidence_ids: filings.map((f) => f.evidence_id),
  };
  render(<FinanceContext.Provider value={{ sources: filings, openSource }}>
    <Reader report={{ ...report, sections_full: [{ ...section, plain_blocks: [claim] }] }} onOpen={vi.fn()} onTrack={vi.fn()} />
  </FinanceContext.Provider>);
  expect(screen.getByText("74.92%").classList.contains("rr-number")).toBe(true);
  expect(screen.getByText("115,844 百万美元").classList.contains("rr-number")).toBe(true);
  expect(screen.getAllByRole("button", { name: /核查引用/ })).toHaveLength(2);
  fireEvent.click(screen.getByText("[10-Q · 8]"));
  expect(openSource).toHaveBeenLastCalledWith(["q0_a", "q0_b", "q1_a", "q1_b", "q2_a", "q2_b", "q3_a", "q3_b"]);
  fireEvent.click(screen.getByText("[10-K · 2]"));
  expect(openSource).toHaveBeenLastCalledWith(["k0", "k1"]);
});
