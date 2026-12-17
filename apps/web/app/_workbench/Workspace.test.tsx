import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import type { Schema } from "./shared";
import { Workspace } from "./Workspace";
import { subscribe } from "./events";

type Operation = Schema["SessionOperationRequestV3"];
const base = "/api/v3/research-sessions/study";
const date = "2026-10-31T08:00:00Z";
const question = "为什么利润增长，现金却减少？";
const subject = { schema_version: "3.0", kind: "instrument", ref: "XSHE:000999", display_name: "远川制造" };
const peer = { ...subject, ref: "XSHE:000998", display_name: "汉江机电" };

function event(seq: number): Schema["RunEventV3"] {
  return {
    schema_version: "3.0", seq, summary: `已核对第 ${seq} 项`, occurred_at: date,
    kind: "tool_completed", session_id: "study", run_id: "run",
  };
}

class Stream {
  static current: Stream;
  onmessage?: (event: MessageEvent) => void;
  onerror?: () => void;
  close = vi.fn();
  constructor(readonly url: string, readonly options: EventSourceInit) {
    Stream.current = this;
  }
  emit(seq: number) {
    this.onmessage?.(new MessageEvent("message", { data: JSON.stringify(event(seq)) }));
  }
}

async function mount(status = "running", asOf = date, published = false) {
  let snapshot = {
    session_id: "study", request: { question, subjects: [subject], depth: "standard", source_policy: "official_disclosures_only" },
    latest_report_version: published ? 2 : null,
    execution_status: status, completeness_status: "pending", data_authenticity: "synthetic_demo",
    model_mode: "offline_deterministic", directive_version: 3, last_seq: 0, created_at: date,
    as_of: asOf, in_flight_count: 2,
    budget: { settled_units: "6", reserved_units: "2", limit_units: "10", utilization_ratio: "0.8", warning_80pct: true },
    partial_findings: [{ summary: "经营现金净流量减少 38", open_questions: ["票据的影响"] }],
  };
  const initial = snapshot;
  const operations: Operation[] = [];
  const keys: (string | null)[] = [];
  const reply = (data: unknown) => Response.json({ data });
  const fetcher = vi.fn(async (url: string, init?: RequestInit) => {
    if (url === base) return reply(snapshot);
    if (published && url === base + "/results/2") return reply({
      schema_version: "3.0", session_id: "study", version: 2, title: "现金流分析", scope: "合并",
      as_of: date, subjects: [subject], data_authenticity: "synthetic_demo", model_mode: "offline_deterministic",
      completeness_status: "partial", calculations: [], methods_ledger: [], charts_3m: [], sections_full: [],
      quality_dimensions: [], total_score: null,
      summary_30s: { headline: "现金流分析", core_answer: "收入增长", counter_evidence_or_gap: "回款风险",
        next_step: "核实回款", metrics: [] },
    });
    if (url.startsWith("/api/v3/instruments/resolve?")) return reply({ candidates: [peer] });
    if (url.startsWith(base + "/events?")) return reply({ items: [event(4), event(2), event(3), event(3)], has_more: false });
    if (url !== base + "/operations" || init?.method !== "POST") throw new Error("Unexpected request " + url);
    const request: Operation = JSON.parse(String(init.body));
    operations.push(request);
    keys.push(new Headers(init.headers).get("Idempotency-Key"));
    const operation = request.operation;
    const next = {
      supplement: "running", pause: "paused", resume: "running", finish_with_current: "succeeded",
      cancel: "cancelled", retry: "running", fork_scope: "running",
    }[operation];
    snapshot = {
      ...snapshot, execution_status: next, directive_version: snapshot.directive_version + 1,
      completeness_status: operation === "finish_with_current" ? "partial" : snapshot.completeness_status,
    };
    return reply({ session: snapshot, operation, fork: operation === "fork_scope" ? { session_id: "child" } : null });
  });
  vi.stubGlobal("fetch", fetcher);
  vi.stubGlobal("EventSource", Stream);
  const onOpen = vi.fn();
  render(<Workspace id="study" onOpen={onOpen} />);
  await screen.findByText(question);
  return { initial, fetcher, operations, keys, onOpen, stream: Stream.current };
}

const button = (name: string) => screen.getByRole("button", { name });
const click = (name: string) => fireEvent.click(button(name));

it("uses credentialed SSE, ignores replays and resumes deduplicated polling from the last seq", async () => {
  const { stream, fetcher } = await mount();
  expect(stream.url).toBe(base + "/events?after=0&stream=true");
  expect(stream.options).toEqual({ withCredentials: true });
  act(() => { stream.emit(1); stream.emit(2); stream.emit(2); stream.emit(1); });
  expect(screen.getByText("研究记录（2）")).toBeTruthy();
  act(() => stream.onerror?.());
  const history = await screen.findByText("研究记录（4）");
  expect(stream.close).toHaveBeenCalledTimes(1);
  expect(fetcher.mock.calls.some(([url]) => url === base + "/events?after=2&stream=false")).toBe(true);
  expect(Array.from(history.parentElement!.querySelectorAll("p"), (p) => p.lastChild?.textContent))
    .toEqual([1, 2, 3, 4].map((seq) => event(seq).summary));
  act(() => stream.emit(5));
  expect(screen.getByText("研究记录（4）")).toBeTruthy();
});

it("sends supplements, pauses with in-flight counts and resumes against the latest directive", async () => {
  const { operations, keys } = await mount();
  expect(screen.getByRole("alert").textContent).toContain("80%");
  expect(screen.getByRole("progressbar", { name: "已用及预留预算" }).getAttribute("value")).toBe("0.8");
  expect(screen.getByRole("progressbar", { name: "研究进度" })).not.toHaveAttribute("value");
  const input = screen.getByRole("textbox", { name: "补充要求" });
  const instruction = "先别看海外业务，查国内库存";
  fireEvent.change(input, { target: { value: " " + instruction + " " } });
  click("补充要求");
  await waitFor(() => expect((input as HTMLTextAreaElement).value).toBe(""));
  click("暂停");
  await screen.findByText("在途工具 2 项");
  click("恢复");
  await screen.findByRole("button", { name: "暂停" });
  expect(operations).toEqual([
    { schema_version: "3.0", operation: "supplement", instruction, expected_directive_version: 3 },
    { schema_version: "3.0", operation: "pause", expected_directive_version: 4 },
    { schema_version: "3.0", operation: "resume", expected_directive_version: 5 },
  ]);
  expect(keys.every(Boolean)).toBe(true);
  expect(new Set(keys).size).toBe(3);
});

it("previews locally, preserves both panes, and finalizes a partial result only on request", async () => {
  const { operations } = await mount();
  const dialogue = screen.getByLabelText("研究对话");
  const results = screen.getByRole("region", { name: "研究结果" });
  dialogue.scrollTop = 160;
  click("先看已有结果");
  expect(button("研究结果").getAttribute("aria-pressed")).toBe("true");
  expect(within(results).getByText(/经营现金净流量减少 38/)).toBeTruthy();
  expect(within(results).getByText(/待核实 · 票据的影响/)).toBeTruthy();
  results.scrollTop = 408;
  click("对话");
  expect(dialogue.scrollTop).toBe(160);
  expect(operations).toHaveLength(0);
  click("以当前结果结束");
  await screen.findByText("部分可用");
  expect(results.scrollTop).toBe(408);
  expect(operations[0]?.operation).toBe("finish_with_current");
  expect(screen.queryByRole("button", { name: "取消研究" })).toBeNull();
});

it("keeps live controls until completion, then moves the archive and linked actions into a drawer", async () => {
  const { onOpen } = await mount("running", date, true);
  await screen.findByText("现金流分析");
  expect(screen.getByLabelText("研究对话")).toBeVisible();
  expect(screen.queryByText(/执行轨迹与追问/)).toBeNull();
  click("以当前结果结束");
  const trace = await screen.findByRole("button", { name: "执行轨迹与追问（3）" });
  expect(screen.queryByLabelText("研究对话")).toBeNull();
  expect(screen.getByLabelText("研究结果")).toHaveClass("wb-immersive");
  fireEvent.click(trace);
  const drawer = within(screen.getByRole("dialog", { name: "执行轨迹与追问" }));
  expect(drawer.getByRole("progressbar", { name: "已用及预留预算" })).toBeTruthy();
  expect(drawer.getByText(event(4).summary)).toBeVisible();
  fireEvent.change(drawer.getByLabelText("查看报告版本"), { target: { value: "1" } });
  expect(onOpen).toHaveBeenCalledWith("study", 1);
  click("追问当前报告");
  expect(screen.queryByLabelText("研究对话")).toBeNull();
  await waitFor(() => expect(screen.getByLabelText("追问内容")).toHaveFocus());
  click("新建范围/截点对比");
  expect(screen.getByRole("dialog", { name: "预览范围变更" })).toBeVisible();
});

it("locks a cancelled session against a late running snapshot", async () => {
  const { operations, stream } = await mount();
  click("取消研究");
  // The terminal render can precede the subscription effect's cleanup.
  await waitFor(() => expect(stream.close).toHaveBeenCalledTimes(1));
  expect(screen.queryByRole("button", { name: "暂停" })).toBeNull();
  expect(operations[0]?.operation).toBe("cancel");
  await act(async () => stream.emit(9));
  expect(screen.getAllByText("已取消").length).toBeGreaterThan(0);
  for (const name of ["暂停", "取消研究", "补充要求", "更改对象或截点"]) {
    expect(screen.queryByRole("button", { name })).toBeNull();
  }
});

it("offers checkpoint retry on failure and reopens running controls", async () => {
  const { operations } = await mount("failed");
  expect(screen.queryByRole("button", { name: "暂停" })).toBeNull();
  click("从检查点重试");
  await screen.findByRole("button", { name: "暂停" });
  expect(operations[0]).toMatchObject({ operation: "retry", expected_directive_version: 3 });
});

it("previews peer and Shanghai cutoff changes before opening a linked study", async () => {
  const { operations, onOpen, fetcher } = await mount();
  click("更改对象或截点");
  const dialog = within(screen.getByRole("dialog", { name: "预览范围变更" }));
  fireEvent.change(dialog.getByLabelText("新信息截点（北京时间）"), { target: { value: "2026-11-03T09:30" } });
  fireEvent.change(dialog.getByRole("searchbox"), { target: { value: "汉江" } });
  fireEvent.click(await dialog.findByRole("button", { name: /汉江机电/ }));
  expect(operations).toHaveLength(0);
  const resolve = fetcher.mock.calls.find(([url]) => url.includes("/resolve?"));
  expect(new URL(resolve![0],"https://example.invalid").searchParams.get("as_of")).toBe("2026-11-03T01:30:00.000Z");
  expect(onOpen).not.toHaveBeenCalled();
  click("确认创建关联研究");
  await waitFor(() => expect(onOpen).toHaveBeenCalledWith("child"));
  expect(operations[0]).toMatchObject({
    operation: "fork_scope", expected_directive_version: 3,
    as_of: "2026-11-03T01:30:00.000Z", subjects: [subject, peer],
  });
});

it("keeps seconds, subsecond precision and offset for a peer-only fork and lookup", async () => {
  const asOf = "2026-10-29T09:08:37.123456+08:00";
  const {operations,fetcher}=await mount("running",asOf);
  click("更改对象或截点");
  fireEvent.change(screen.getByRole("searchbox"), {target:{value:"汉江"}});
  fireEvent.click(await screen.findByRole("button",{name:/汉江机电/}));
  const resolve=fetcher.mock.calls.find(([url])=>url.includes("/resolve?"));
  expect(new URL(resolve![0],"https://example.invalid").searchParams.get("as_of")).toBe(asOf);
  click("确认创建关联研究");
  await waitFor(()=>expect(operations[0]?.as_of).toBe(asOf));
});

it("buffers seq 3 until a JSON backfill from 1 recovers 2, even when SSE disconnects",async()=>{
  const {stream,fetcher}=await mount();
  let answer!:(value:Response)=>void;
  const pending=new Promise<Response>(resolve=>{answer=resolve});
  const original=fetcher.getMockImplementation()!;
  fetcher.mockImplementation((url,init)=>url.includes("/events?")?pending:original(url,init));
  act(()=>{stream.emit(1);stream.emit(3);stream.emit(3);stream.onerror?.()});
  expect(screen.queryByText(event(3).summary)).toBeNull();
  expect(fetcher.mock.calls.filter(([url])=>url.includes("/events?")).map(([url])=>url))
    .toEqual([base+"/events?after=1&stream=false"]);
  await act(async()=>answer(Response.json({data:{items:[event(2),event(1),event(2)],last_seq:2,has_more:false}})));
  const history=await screen.findByText("研究记录（3）");
  expect(Array.from(history.parentElement!.querySelectorAll("p"),p=>p.lastChild?.textContent))
    .toEqual([1,2,3].map(seq=>event(seq).summary));
});

it("deduplicates a late replay if SSE already filled the gap",async()=>{
  const {stream,fetcher}=await mount();
  act(()=>{stream.emit(1);stream.emit(3);stream.emit(2);stream.emit(3)});
  expect(await screen.findByText("研究记录（4）")).toBeTruthy();
  expect(fetcher.mock.calls.some(([url])=>url.endsWith("after=1&stream=false"))).toBe(true);
  expect(screen.getAllByText(event(2).summary)).toHaveLength(1);
  expect(stream.close).not.toHaveBeenCalled();
});

it("retries an interrupted backfill without advancing to the server high-water mark",async()=>{
  vi.useFakeTimers();
  vi.stubGlobal("EventSource",Stream);
  const fetcher=vi.fn().mockRejectedValueOnce(new Error("offline"))
    .mockResolvedValueOnce(Response.json({data:{items:[event(2)],last_seq:99,has_more:false}}));
  vi.stubGlobal("fetch",fetcher);
  const ordered:number[]=[];
  const stop=subscribe("/research-sessions/study",batch=>ordered.push(...batch.map(item=>item.seq)),vi.fn());
  try {
    Stream.current.emit(1);
    Stream.current.emit(3);
    await vi.advanceTimersByTimeAsync(0);
    expect(ordered).toEqual([1]);
    await vi.advanceTimersByTimeAsync(3000);
    expect(ordered).toEqual([1,2,3]);
    expect(fetcher.mock.calls.map(([url])=>url)).toEqual(Array(2).fill(base+"/events?after=1&stream=false"));
  } finally {
    stop();
    vi.useRealTimers();
  }
});
