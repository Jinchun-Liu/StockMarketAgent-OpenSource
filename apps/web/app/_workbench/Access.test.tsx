import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { Workspace } from "./Workspace";
import { Workbench } from "./Workbench";
import { announce } from "./access";
import { stamp } from "./shared";

const date = "2026-10-29T00:00:00Z";
const session = {
  session_id: "child",
  execution_status: "succeeded",
  completeness_status: "full",
  data_authenticity: "synthetic_demo",
  model_mode: "offline_deterministic",
  directive_version: 1,
  last_seq: 0,
  as_of: date,
  created_at: date,
  latest_report_version: 3,
  parent_session_id: "parent",
  parent_report_version: 2,
  partial_findings: [],
  budget: { utilization_ratio: "0", settled_units: "0", reserved_units: "0", limit_units: "10" },
  request: { depth: "standard", source_policy: "official_disclosures_only", question: "复查现金流" },
};
const report = {
  ...session,
  version: 3,
  scope: "合并",
  calculations: [],
  charts_3m: [],
  methods_ledger: [],
  sections_full: [],
  summary_30s: {
    headline: "受保护的报告",
    core_answer: "回款有待核验",
    metrics: [
      {
        direction: "down",
        label: "本期现金流",
        value: "72",
        unit: "万元",
        period: "前三季度",
        evidence_ids: ["e1"],
        metric_id: "cash",
      },
    ],
  },
};
const evidence = {
  as_of: date,
  section_path: ["现金流量表"],
  document_key: "年报",
  document_version: "v1",
  redacted: false,
  excerpt: "受保护的原文",
  revision_chain: [],
};
const reply = (data: unknown) => Response.json({ data });
const base = "/api/v3/research-sessions/";
function backend() {
  const state = { redacted: false, denied: 0, documentDenied: 0, sessionDenied: 0 };
  vi.stubGlobal(
    "EventSource",
    class {
      close() {}
    },
  );
  const fetcher = vi.fn(async (url: string): Promise<Response> => {
    if (url.endsWith("/auth/status")) return reply({ auth_mode: "local_workbench", authenticated: true });
    if (url.endsWith("workbench-bootstrap"))
      return reply({
        actor_id: "alpha",
        display_name: "甲",
        budget: { caps: {} },
        permissions: { enabled_plugin_ids: [] },
        presets: [],
        recent_unfinished: [],
      });
    if (url === base + "parent/results/7")
      return reply({ ...report, session_id: "parent", version: 7 });
    if (url === base + "parent/results/2")
      return reply({
        ...report,
        session_id: "parent",
        version: 2,
        title: "原始现金流问题",
        subjects: [{ display_name: "远川制造" }],
        scope: "前三季度合并口径",
        summary_30s: { ...report.summary_30s, headline: "冻结的原研究" },
      });
    if (url === base + "parent/questions")
      return reply({ answer: "仅依据第二版回答", evidence_ids: [], suggested_investigation: "补查最新年报" });
    if (url.includes("/analyses?")) return new Response(null, { status: 404 });
    if (url.includes("/results/"))
      return state.denied ? new Response(null, { status: state.denied }) : reply(report);
    if (url.endsWith("/evidence/e1?version=3"))
      return state.documentDenied
        ? new Response(null, { status: state.documentDenied })
        : reply({ ...evidence, redacted: state.redacted, redaction_reason: "授权已收回" });
    if (url === base + "parent")
      return reply({
        ...session, session_id: "parent", parent_session_id: null, latest_report_version: 7,
        execution_status: "running", as_of: "2026-11-03T00:00:00Z",
        request: { ...session.request, question: "最新的同行比较", subjects: [{ display_name: "汉江机电" }] },
      });
    if (url === base + "child")
      return state.sessionDenied ? new Response(null, { status: state.sessionDenied }) : reply(session);
    return reply({ items: [] });
  });
  vi.stubGlobal("fetch", fetcher);
  return { state, fetcher };
}
async function open() {
  const fixture = backend();
  render(<Workspace id="child" onOpen={vi.fn()} />);
  fireEvent.click(await screen.findByRole("button", { name: /本期现金流/ }));
  await screen.findByText(evidence.excerpt);
  return fixture;
}

afterEach(() => {
  vi.useRealTimers();
  history.replaceState(null, "", "/");
});

it("navigates to the frozen parent report version, even if the parent has advanced", async () => {
  const { fetcher } = backend();
  history.replaceState(null, "", "/#study/child");
  render(<Workbench />);
  fireEvent.click(await screen.findByRole("button", { name: "查看原研究 v2" }));
  await screen.findByText("冻结的原研究");
  expect(location.hash).toBe("#study/parent/v/2");
  await waitFor(() => expect(fetcher.mock.calls.map(([url]) => url).filter((url) => url.includes("parent/results"))).toEqual([
    base + "parent/results/2",
    base + "parent/results/2/analyses?view=memo",
  ]));
});

it("P1-13 isolates a pinned v2 from live v7 until the researcher opens the latest session", async () => {
  const { fetcher } = backend();
  const stream = vi.fn();
  vi.stubGlobal("EventSource", class {
    constructor() { stream(); }
    close() {}
  });
  history.replaceState(null, "", "/#study/parent/v/2");
  render(<Workbench />);
  await screen.findByText("历史只读版本 v2");
  expect(screen.getByRole("heading", { name: "原始现金流问题" })).toBeTruthy();
  expect(screen.getByText(/远川制造 · 前三季度合并口径/)).toHaveTextContent(stamp(date));
  expect(screen.queryByText(/最新的同行比较|汉江机电/)).toBeNull();
  expect(screen.queryByLabelText("补充要求")).toBeNull();
  expect(screen.queryByRole("button", {
    name: /更改对象或截点|暂停|恢复|取消研究|从检查点重试|以当前结果结束|继续调查/,
  })).toBeNull();
  for (const name of ["依据当前报告回答", "比较版本", "导出", "跟踪这一判断"])
    expect(screen.getByRole("button", { name })).toBeTruthy();
  fireEvent.change(screen.getByLabelText("追问内容"), { target: { value: "当时有何证据？" } });
  fireEvent.click(screen.getByRole("button", { name: "发送追问" }));
  await screen.findByText("仅依据第二版回答");
  const call = vi.mocked(fetch).mock.calls.find(([url]) => url === base + "parent/questions");
  expect(JSON.parse(String(call?.[1]?.body))).toMatchObject({ mode: "grounded_qa", report_version: 2 });
  expect(screen.queryByRole("button", { name: /继续调查/ })).toBeNull();
  expect(stream).not.toHaveBeenCalled();
  expect(fetcher.mock.calls.some(([url]) => /events\?|results\/7|operations/.test(url))).toBe(false);
  fireEvent.click(screen.getByRole("button", { name: "打开最新研究会话" }));
  await screen.findByText("报告 v7");
  expect(location.hash).toBe("#study/parent");
  expect(screen.getByText("最新的同行比较")).toBeTruthy();
  for (const name of ["更改对象或截点", "取消研究", "继续调查"])
    expect(screen.getByRole("button", { name })).toBeTruthy();
  expect(stream).toHaveBeenCalledTimes(1);
});

it("keeps an explicitly pinned latest report read-only and still authorizes its evidence", async () => {
  const { fetcher, state } = backend();
  render(<Workspace id="child" frozenVersion={3} onOpen={vi.fn()} />);
  await screen.findByText("历史只读版本 v3");
  expect(screen.queryByRole("button", { name: "更改对象或截点" })).toBeNull();
  expect(fetcher.mock.calls.some(([url]) => url.includes("/events?"))).toBe(false);
  fireEvent.click(screen.getByRole("button", { name: /本期现金流/ }));
  await screen.findByText(evidence.excerpt);
  state.denied = 403;
  fireEvent(window, new Event("focus"));
  await screen.findByText(/当前权限不足/);
  expect(screen.queryByText(evidence.excerpt)).toBeNull();
  expect(screen.queryByRole("dialog")).toBeNull();
});

it("purges the whole session on cross-tab deletion and ignores unrelated tombstones", async () => {
  await open();
  function deleted(id: string) {
    fireEvent(window, new StorageEvent("storage", { key: "sma:v3:deleted", newValue: id }));
  }
  deleted("other");
  expect(screen.getByText(evidence.excerpt)).toBeTruthy();
  deleted("child");
  expect(screen.queryByText(evidence.excerpt)).toBeNull();
  expect(screen.queryByText(report.summary_30s.headline)).toBeNull();
  expect(screen.queryByText(session.request.question)).toBeNull();
  expect(screen.getByRole("alert")).toHaveTextContent("会话已删除");
});

it.each(["local", "remote"])(
  "immediately drops the old report and open excerpt on a %s rights change",
  async (origin) => {
    const { state } = await open();
    state.denied = 403;
    if (origin === "local") act(() => announce({ kind: "rights" }));
    else fireEvent(window, new StorageEvent("storage", { key: "sma:v3:rights", newValue: "revoked" }));
    expect(screen.queryByText(evidence.excerpt)).toBeNull();
    expect(screen.queryByText(report.summary_30s.headline)).toBeNull();
    await screen.findByText(/当前权限不足/);
  },
);

it("reauthorizes on visibility restoration, and never restores an older in-flight response over redaction", async () => {
  const { state, fetcher } = await open();
  let answer!: (r: Response) => void;
  const old = new Promise<Response>((resolve) => {
    answer = resolve;
  });
  const original = fetcher.getMockImplementation()!;
  let delayed = true;
  fetcher.mockImplementation((url) => {
    if (delayed && url.includes("/evidence/")) {
      delayed = false;
      return old;
    }
    return original(url);
  });
  fireEvent(window, new Event("focus"));
  expect(delayed).toBe(false);
  state.redacted = true;
  fireEvent(document, new Event("visibilitychange"));
  await screen.findByText(/授权已收回/);
  await act(async () => answer(reply(evidence)));
  expect(screen.queryByText(evidence.excerpt)).toBeNull();
  expect(fetcher.mock.calls.filter(([url]) => url.endsWith("/results/3")).length).toBeGreaterThan(1);
});

it.each([401, 403, 404])("removes the protected excerpt after an evidence %i response", async (status) => {
  const { state } = await open();
  state.documentDenied = status;
  fireEvent(window, new Event("focus"));
  await waitFor(() => expect(screen.queryByText(evidence.excerpt)).toBeNull());
  expect(screen.getByRole("alert")).toBeTruthy();
});

it("unmounts all cached study data if the completed session itself is gone", async () => {
  const { state } = await open();
  state.sessionDenied = 404;
  fireEvent(document, new Event("visibilitychange"));
  await screen.findByText(/记录已删除/);
  expect(screen.queryByText(evidence.excerpt)).toBeNull();
  expect(screen.queryByText(report.summary_30s.headline)).toBeNull();
  expect(screen.queryByText(session.request.question)).toBeNull();
});

it("periodically rechecks completed reports and drawer content even when the tab stays active", async () => {
  vi.useFakeTimers();
  const { state } = backend();
  await act(async () => {
    render(<Workspace id="child" onOpen={vi.fn()} />);
  });
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: /本期现金流/ }));
  });
  expect(screen.getByText(evidence.excerpt)).toBeTruthy();
  state.redacted = true;
  await act(() => vi.advanceTimersByTimeAsync(30000));
  expect(screen.getByText(/授权已收回/)).toBeTruthy();
  state.denied = 404;
  await act(() => vi.advanceTimersByTimeAsync(30000));
  expect(screen.queryByText(report.summary_30s.headline)).toBeNull();
  expect(screen.queryByRole("dialog")).toBeNull();
});
