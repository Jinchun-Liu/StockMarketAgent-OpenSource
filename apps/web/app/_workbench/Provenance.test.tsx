import { fireEvent, render, screen, within } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { useState } from "react";
import { Citation, Provenance } from "./Provenance";
import { MarketChart } from "./plots";
import type { AnalysisPageV3, AnalysisSourceV3, FinancePoint, Report } from "./financeTypes";

// Event buttons must remain usable even before the chart engine has loaded.
vi.mock("lightweight-charts", () => ({ createChart: () => { throw new Error("Offline"); } }));

const asOf = "2026-12-01T00:00:00Z";
const report = { session_id: "demo", version: 2, as_of: asOf, data_authenticity: "synthetic_demo" } as Report;
const source: AnalysisSourceV3 = {
  schema_version: "3.1", evidence_id: "sec:2", source_id: "sec-edgar", kind: "official_filing",
  title: "第二份 10-Q", locator: "合并报表 B2", url: "https://www.sec.gov/Archives/report.htm",
  disclosed_at: asOf, retrieved_at: asOf, known_at: asOf,
};
const page: AnalysisPageV3 = {
  schema_version: "3.1", session_id: "demo", version: 2, view: "market", status: "ready",
  material_id: null, lab_binding_id: null, as_of: asOf, data_authenticity: "synthetic_demo",
  calculation_id: null, formula: null, series: [], columns: [], tables: [], stats: [], gaps: [],
  sources: [{ ...source, evidence_id: "sec:1", title: "第一份 10-Q" }, source],
  market: {
    schema_version: "3.1", currency: "USD", timezone: "America/New_York", interval: "day", subject_ref: "demo",
    adjustment: "raw", adjustment_version: "1", source_id: "synthetic-market",
    bars: [{ schema_version: "3.1", day: "2026-11-30", open: "5", high: "6", low: "4", close: "5",
      volume: "10", calculation_id: "bar", known_at: asOf, event_ids: ["sec:1", "sec:2"],
      evidence_ids: ["price"], incomplete: false }],
  },
  has_more: false, next_cursor: null,
};
const evidence = {
  evidence_id: "sec:2", document_key: "申报文件", document_version: "修订版", section_path: ["Item 2"], page: 9,
  redacted: true, excerpt: "受限原文", table_preview: { title: "受限表格" },
  revision_chain: [{ revision_no: 1, summary_of_change: "受限更正", known_at: asOf }],
};
const reply = (data: unknown) => Response.json({ data });

it("keeps permitted source metadata and hides restricted content after redaction", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => reply(evidence)));
  render(<Provenance report={report} page={page} selection="sec:2" close={vi.fn()}/>);
  expect(await screen.findByText("原文已脱敏")).toBeVisible();
  expect(screen.getByRole("link", { name: /第二份/ })).toHaveAttribute("href", source.url);
  expect(screen.getByText(source.locator)).toBeVisible();
  expect(screen.getByText(/申报文件 · 修订版 · Item 2 第 9 页/)).toBeVisible();
  expect(screen.queryByText(/受限/)).toBeNull();
});

it("shows neither metadata nor a reason returned for another evidence id", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => reply({ ...evidence, evidence_id: "other", redaction_reason: "另一条记录" })));
  render(<Provenance report={report} page={page} selection="sec:2" close={vi.fn()}/>);
  expect(await screen.findByText("原文不可用")).toBeVisible();
  expect(screen.queryByText(/申报文件|另一条记录|合并报表|第二份/)).toBeNull();
});

it("shows a missing chart point without inventing an evidence reference", () => {
  const fetcher = vi.fn();
  vi.stubGlobal("fetch", fetcher);
  const point: FinancePoint = {
    schema_version: "3.0", chart_point_id: "missing", period: "2026", label: "经营现金流",
    unit: "万元", value: null, is_missing: true, is_corrected: false,
  };
  render(<Provenance report={report} page={page} selection={point} close={vi.fn()}/>);
  expect(screen.getByRole("heading", { name: /经营现金流 · 缺失/ })).toBeVisible();
  expect(screen.queryByRole("combobox")).toBeNull();
  expect(fetcher).not.toHaveBeenCalled();
});

it("opens the clicked disclosure when two filings share the same market bar", async () => {
  const fetcher = vi.fn(async (path: string) => path.includes("view=trace")
    ? reply({ ...page, view: "trace", market: null, calculation_id: "bar", formula: "identity.v1" })
    : reply({ ...evidence, redaction_reason: "仅显示出处" }));
  vi.stubGlobal("fetch", fetcher);
  function Events() {
    const [selection, select] = useState<FinancePoint>();
    return <>
      <MarketChart page={page} onPoint={select}/>
      {selection && <Provenance report={report} page={page} selection={selection} close={() => select(undefined)}/>}
    </>;
  }
  render(<Events/>);
  fireEvent.click(screen.getByRole("button", { name: /第二份/ }));
  const dialog = within(await screen.findByRole("dialog"));
  expect(await dialog.findByText("仅显示出处")).toBeVisible();
  expect(dialog.getByRole("combobox")).toHaveValue("sec:2");
  expect(dialog.getAllByRole("option")).toHaveLength(2);
  expect(fetcher.mock.calls.map(([path]) => path).filter(path => path.includes("/evidence/")))
    .toEqual(["/api/v3/research-sessions/demo/evidence/sec%3A2?version=2"]);
});

it.each([
  "http://example.com/", "https://%", "https://user@example.com", "https://:pass@example.com",
  "https://localhost./", "https://test.localhost", "https://127.1/", "https://0x7f000001",
  "https://10.32.0.1", "https://172.31.255.255", "https://192.168.0.4", "https://169.254.169.254",
  "https://[::1]", "https://[fc00::1]", "https://[fe80::1]", "https://[::ffff:192.168.1.1]",
])("retains the label without exposing an unsafe citation link %s", url => {
  render(<Citation source={{ ...source, url }}/>);
  expect(screen.queryByRole("link")).toBeNull();
  expect(screen.getByText(source.title)).toBeVisible();
  expect(screen.getByText(source.locator)).toBeVisible();
});

it.each(["https://news.example.org/a?q=1", "https://172.32.0.1/", "https://[2606:4700:4700::1111]/"])(
  "preserves a public HTTPS link %s", url => {
    render(<Citation source={{ ...source, kind: "governed_web", url }}/>);
    expect(screen.getByRole("link")).toHaveAttribute("href", url);
  },
);
