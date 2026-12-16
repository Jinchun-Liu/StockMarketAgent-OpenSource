import { expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { Workbench } from "./Workbench";
import { HypothesisForm, Tracking } from "./Tracking";
import type { Schema } from "./shared";

const people = ["researcher-alpha", "researcher-beta", "researcher-restricted"].map((actor_id) => ({
  actor_id,
  display_name: actor_id,
}));
const bootstrap = {
  mode: "offline_deterministic",
  budget: { caps: { per_task_limit: "50" } },
  presets: [],
  permissions: { enabled_plugin_ids: [] },
  recent_unfinished: [],
  due_hypothesis_count: 0,
};
const reply = (data: unknown) => Response.json({ data });

it("clears local drafts, including the incoming owner's stale draft, before awaiting the switch", async () => {
  let who = 0;
  const drafts = people.map((x) => "sma:v3:draft:" + x.actor_id);
  drafts.forEach((key) => localStorage.setItem(key, JSON.stringify({text:"未发送草稿",savedAt:Date.now(),voicePending:false})));
  const pending = "sma:v3:pending:researcher-alpha";
  localStorage.setItem(pending,JSON.stringify({canonicalRequestHash:"hash",idempotencyKey:"key",createdAt:Date.now()}));
  vi.stubGlobal(
    "fetch",
    vi.fn(async (path: string, init: RequestInit) => {
      if (path.endsWith("/auth/status")) return reply({ auth_mode: "local_workbench", authenticated: false });
      if (path.endsWith("/workbench-bootstrap")) return reply({ ...bootstrap, ...people[who] });
      if (path.endsWith("/session-personas")) return reply(people);
      if (path.endsWith("/switch")) {
        expect(new Headers(init.headers).get("Idempotency-Key")).toBeTruthy();
        expect(drafts.map((k) => localStorage.getItem(k))).toEqual([null, null, null]);
        expect(localStorage.getItem(pending)).toBeNull();
        who = 1;
        return reply({ persona: people[1] });
      }
      return reply({ items: [] });
    }),
  );
  history.replaceState(null, "", "/");
  render(<Workbench />);
  expect(await screen.findByLabelText("研究问题")).toHaveValue("未发送草稿");
  fireEvent.click(screen.getByText("设置与工具"));
  fireEvent.change(await screen.findByLabelText("切换本地研究员"), { target: { value: "researcher-beta" } });
  expect(await screen.findByLabelText("研究问题")).toHaveValue("");
  expect(screen.getByText("researcher-beta")).toBeTruthy();
});

it("P2-08 refreshes home after an unrelated deletion without remounting the draft or pending file", async () => {
  const data = { ...bootstrap, ...people[0] };
  let finish!: (response: Response) => void;
  const updating = new Promise<Response>((resolve) => { finish = resolve; });
  const read = vi.fn().mockResolvedValueOnce(reply(data)).mockReturnValueOnce(updating)
    .mockResolvedValueOnce(reply({ ...data, due_hypothesis_count: 3 }));
  vi.stubGlobal("fetch", (path: string) => path.endsWith("/workbench-bootstrap") ? read() :
    Promise.resolve(reply(path.endsWith("/auth/status") ? { auth_mode: "local_workbench" } : { items: [] })));
  history.replaceState(null, "", "/");
  render(<Workbench />);
  const textarea = await screen.findByLabelText("研究问题");
  fireEvent.change(textarea, { target: { value: "核对现金流" } });
  fireEvent.click(screen.getByText(/添加资料/));
  fireEvent.change(screen.getByLabelText("上传资料"), { target: { files: [new File(["pdf"], "附件.pdf")] } });
  fireEvent.change(screen.getByLabelText("页码范围"), { target: { value: "3-5" } });
  fireEvent.click(screen.getByText("范围与方法"));
  const budget = screen.getByLabelText(/单次预算上限/);
  fireEvent.change(budget, { target: { value: "5" } });
  fireEvent.change(screen.getByLabelText("研究深度"), { target: { value: "deep" } });
  act(() => { window.dispatchEvent(new StorageEvent("storage", { key: "sma:v3:deleted", newValue: "other" })); });
  await waitFor(() => expect(read).toHaveBeenCalledTimes(2));
  expect(screen.getByLabelText("研究问题")).toBe(textarea);
  expect(budget).toBeInTheDocument();
  await act(async () => finish(Response.json({}, { status: 503 })));
  fireEvent.click(await screen.findByText("重试"));
  expect(await screen.findByText(/3 项判断已到期/)).toBeInTheDocument();
  expect(screen.getByLabelText(/单次预算上限/)).toBe(budget);
  expect(budget).toHaveValue(5);
  expect(screen.getByLabelText("研究深度")).toHaveValue("deep");
  expect(textarea).toHaveValue("核对现金流");
  expect(screen.getByLabelText("页码范围")).toHaveValue("3-5");
});

it("invalidates a pending home refresh immediately when another tab switches persona", async () => {
  let resolveOld!: (response: Response) => void;
  const stale = new Promise<Response>((resolve) => { resolveOld = resolve; });
  const read = vi.fn().mockResolvedValueOnce(reply({ ...bootstrap, ...people[0] }))
    .mockReturnValueOnce(stale).mockImplementation(() => Promise.resolve(reply({ ...bootstrap, ...people[1] })));
  vi.stubGlobal("fetch", (path: string) => path.endsWith("/workbench-bootstrap") ? read() :
    Promise.resolve(reply(path.endsWith("/auth/status") ? { auth_mode: "local_workbench" } : { items: [] })));
  history.replaceState(null, "", "/#new");
  render(<Workbench />);
  const first = await screen.findByLabelText("研究问题");
  fireEvent.change(first, { target: { value: "私人草稿" } });
  fireEvent(window, new StorageEvent("storage", { key: "sma:v3:rights", newValue: "revoked" }));
  expect(read).toHaveBeenCalledTimes(2);
  expect(first).toBeInTheDocument();
  fireEvent(window, new StorageEvent("storage", { key: "sma:v3:identity", newValue: "switched" }));
  expect(first).not.toBeInTheDocument();
  await screen.findByText("researcher-beta");
  await act(async () => resolveOld(reply({ ...bootstrap, ...people[0] })));
  expect(screen.queryByText("researcher-alpha")).toBeNull();
  expect(screen.getByLabelText("研究问题")).toHaveValue("");
  expect(localStorage.getItem("sma:v3:draft:researcher-alpha")).toBeNull();
});

const report = {
  session_id: "s",
  version: 2,
  as_of: "2026-10-30T00:00:00Z",
  sections_full: [],
  charts_3m: [],
  summary_30s: { metrics: [{ metric_id: "cash", calculation_id: "c" }] },
  calculations: [
    { calculation_id: "c", operand_evidence_ids: ["ratio", "E2"] },
    { calculation_id: "ratio", operand_evidence_ids: ["E1", "E2"] },
  ],
} as unknown as Schema["ReportVersionV3"];

it("freezes the selected report evidence, Shanghai trigger time and optional prior only on confirmation", async () => {
  const saved = vi.fn();
  vi.stubGlobal(
    "fetch",
    vi.fn(async (path: string, init: RequestInit) => {
      saved(path, JSON.parse(String(init.body)));
      return reply({});
    }),
  );
  const done = vi.fn();
  render(
    <HypothesisForm
      report={report}
      selection={{ title: "全年比率至少达到 90%", ref: { schema_version: "3.0", metric_id: "cash" } }}
      onClose={done}
    />,
  );
  fireEvent.change(screen.getByLabelText("触发方式"), { target: { value: "scheduled_date" } });
  fireEvent.change(screen.getByLabelText(/核验时间/), { target: { value: "2027-04-02T09:30" } });
  fireEvent.change(screen.getByLabelText(/事前概率/), { target: { value: "0.65" } });
  expect(saved).not.toHaveBeenCalled();
  fireEvent.click(screen.getByText("跟踪这一判断"));
  await waitFor(() => expect(done).toHaveBeenCalled());
  expect(saved).toHaveBeenCalledWith(
    "/api/v3/hypotheses",
    expect.objectContaining({
      prior_probability: "0.65",
      comparison_operator: ">=",
      threshold_value: "0.90",
      metric_expression: "经营活动现金流量净额 / 合并净利润",
      applicability_condition: "合并净利润 > 0",
      ruling_sources: ["annual"],
      source_report_version: 2,
      scheduled_at: "2027-04-02T01:30:00.000Z",
      evidence_ids: ["E1", "E2"],
    }),
  );
});

const demoCard = {
  proposition: "比率判断",
  hypothesis_id: "h",
  source_session_id: "demo",
  evidence_ids: ["yc26q3:cash", "yc26q3:profit"],
  status: "pending",
  ruling_sources: ["annual"],
  reviews: [],
  prior_probability: "0.65",
};

it("persists review scenarios and displays the server's history, Brier, and attribution", async () => {
  const records = [
    { review_id: "before", ruling: "needs_supplement", note: "等待披露" },
    { review_id: "r1", ruling: "satisfied", brier_error: "0.1225", note: "年报比率达标" },
    { review_id: "r2", ruling: "unsatisfied", brier_error: "0.4225", note: "更正后未达标" },
    { review_id: "r3", ruling: "not_applicable", note: "负利润导致前提失效" },
  ].map(r => ({
    ...r, reviewed_at: report.as_of,
    post_mortem: { prior_basis: "三季报", new_disclosures: "服务端披露", what_changed: r.note, still_unknown: "回款原因" },
  }));
  const scenarios = ["pending", "annual_standard", "annual_corrected", "negative_profit"];
  const keys = new Set<string>();
  const requests = vi.fn();
  const card = { ...demoCard, reviews: [] as typeof records };
  vi.stubGlobal("fetch", vi.fn(async (path: string, init: RequestInit) => {
    if (path.endsWith("/demo")) return reply({ session_id: "demo", data_authenticity: "synthetic_demo" });
    if (path.endsWith("/hypotheses/h")) return reply(card);
    if (path.endsWith("/reviews")) {
      const body = JSON.parse(String(init.body));
      const headers = new Headers(init.headers);
      const replay = headers.get("X-V3-Synthetic-Replay");
      keys.add(headers.get("Idempotency-Key")!);
      requests(init.method, body, replay);
      if (body.review_id) return reply(records[1]);
      const result = records[scenarios.indexOf(replay!)]!;
      if (!card.reviews.includes(result)) {
        card.reviews.push(result);
        card.status = result.ruling === "needs_supplement" ? "needs_supplement" : "verified";
      }
      return reply({ ruling: result.ruling });
    }
    const params = new URL(path, "https://test.invalid").searchParams;
    return reply({ items: params.get("view") === card.status ? [card] : [] });
  }));
  render(<Tracking />);
  for (const i of [0, 1, 1, 2, 3]) {
    const pick = await screen.findByLabelText(/合成披露情形/);
    fireEvent.change(pick, { target: { value: scenarios[i] } });
    fireEvent.click(screen.getByText("立即核验"));
    await waitFor(() => expect(requests).toHaveBeenLastCalledWith("POST", { schema_version: "3.0" }, scenarios[i]));
    await screen.findByText(records[i]!.note);
  }
  expect(keys.size).toBe(5);
  expect([...keys].every(Boolean)).toBe(true);
  for (const text of ["当时依据", "后来新增", "改变了什么", "仍无法判断什么"]) {
    expect(screen.getAllByText(text)).toHaveLength(4);
  }
  expect(screen.getByText(/Brier 误差 0.1225/, { selector: ".wb-review span" })).toBeTruthy();
  expect(screen.getByText(/Brier 误差 0.4225/, { selector: ".wb-review span" })).toBeTruthy();
  expect(screen.getByText(/不适用 ·/)).toBeTruthy();
  fireEvent.change(screen.getAllByLabelText(/错误归因/)[1]!, { target: { value: "data_omission" } });
  await waitFor(() => expect(requests).toHaveBeenLastCalledWith("POST", {
    schema_version: "3.0", review_id: "r1", error_attribution: "data_omission",
  }, null));
});

it("replays the annual report after session-only deletion and stays verified on an older pending replay", async () => {
  const pending = {
    review_id: "waiting", ruling: "needs_supplement", reviewed_at: report.as_of,
    post_mortem: { prior_basis: "三季报", new_disclosures: "尚未披露", what_changed: "等待年报", still_unknown: "全年比率" },
  };
  const annual = {
    review_id: "annual", ruling: "satisfied", reviewed_at: report.as_of, brier_error: "0.1225",
    post_mortem: { prior_basis: "三季报", new_disclosures: "144 / 160 = 90.0%", what_changed: "年报达标", still_unknown: "回款原因" },
  };
  const card = { ...demoCard, status: "needs_supplement", reviews: [pending] };
  const requests = vi.fn();
  const refreshed = vi.fn();
  vi.stubGlobal("fetch", vi.fn(async (path: string, init: RequestInit) => {
    if (path.endsWith("/research-sessions/demo")) return new Response("{}", { status: 404 });
    if (path.endsWith("/hypotheses/h/reviews")) {
      const replay = new Headers(init.headers).get("X-V3-Synthetic-Replay");
      requests(init.method, JSON.parse(String(init.body)), replay);
      if (replay === "pending") return reply(pending);
      card.reviews.push(annual);
      card.status = "verified";
      return reply(annual);
    }
    if (path.endsWith("/hypotheses/h")) {
      refreshed(init.method);
      return reply(card);
    }
    const view = new URL(path, "https://test.invalid").searchParams.get("view");
    return reply({ items: view === card.status ? [card] : [] });
  }));
  render(<Tracking />);
  fireEvent.click(screen.getByRole("button", { name: "需要补充" }));
  for (const replay of ["annual_standard", "pending"]) {
    const pick = await screen.findByLabelText(/合成披露情形/);
    fireEvent.change(pick, { target: { value: replay } });
    fireEvent.click(screen.getByText("立即核验"));
    await waitFor(() => expect(requests).toHaveBeenLastCalledWith("POST", { schema_version: "3.0" }, replay));
    await waitFor(() => expect(screen.getByLabelText(/合成披露情形/)).not.toBe(pick));
    expect(screen.getByRole("button", { name: "已核验" }).getAttribute("aria-pressed")).toBe("true");
    expect(screen.getByText("144 / 160 = 90.0%")).toBeTruthy();
    expect(screen.getByText(/^满足 ·/)).toBeTruthy();
    expect(screen.getByText(/Brier 误差 0.1225/, { selector: ".wb-review span" })).toBeTruthy();
  }
  expect(refreshed.mock.calls).toEqual([["GET"], ["GET"]]);
});

it.each(["active", "expired"])("offers annual replay only for Yuanchuan evidence with an %s session", async status => {
  const items = [
    ["hj26r1:cash"],
    ["dh26r1:cash"],
    ["yc26r1:profit", "hj26r1:cash"],
    ["demo-donghai:cash"],
    ["synthetic-peer:cash"],
    ["yc26r1:cash"],
  ].map((evidence_ids, index) => ({ ...demoCard, hypothesis_id: String(index), proposition: evidence_ids.join(", "), evidence_ids }));
  vi.stubGlobal("fetch", vi.fn(async (path: string) =>
    !path.endsWith("/research-sessions/demo") ? reply({ items }) : status === "expired"
      ? new Response("{}", { status: 404 }) : reply({ session_id: "demo", data_authenticity: "synthetic_demo" }),
  ));
  render(<Tracking />);
  const replay = await screen.findByLabelText(/合成披露情形/);
  expect(replay.closest("article")?.querySelector("h2")?.textContent).toBe("yc26r1:cash");
  expect(screen.getAllByText("立即核验")).toHaveLength(items.length);
});

it("closes synthetic replay after a server denial and never automatically retries without the header", async () => {
  const requests = vi.fn();
  vi.stubGlobal("fetch", vi.fn(async (path: string, init: RequestInit) => {
    if (path.endsWith("/demo")) return new Response("{}", { status: 404 });
    if (path.endsWith("/reviews")) {
      requests(new Headers(init.headers).get("X-V3-Synthetic-Replay"));
      return new Response("{}", { status: 403 });
    }
    return reply({ items: [demoCard] });
  }));
  render(<Tracking />);
  fireEvent.change(await screen.findByLabelText(/合成披露情形/), { target: { value: "annual_standard" } });
  fireEvent.click(screen.getByText("立即核验"));
  expect((await screen.findByRole("alert")).textContent).toContain("当前权限不足");
  expect(screen.queryByLabelText(/合成披露情形/)).toBeNull();
  expect(requests.mock.calls).toEqual([["annual_standard"]]);
});

it.each(["licensed_real", "dev_only_unverified", "forbidden", "inaccessible"])("never sends synthetic headers for %s", async authenticity => {
  const calls = vi.fn();
  const card = authenticity === "inaccessible" ? { ...demoCard, evidence_ids: ["licensed:cash"] } : demoCard;
  vi.stubGlobal("fetch", vi.fn(async (path: string, init: RequestInit) => {
    if (path.endsWith("/demo") && authenticity === "forbidden") return new Response("{}", { status: 403 });
    if (path.endsWith("/demo")) return authenticity === "inaccessible" ? new Response("{}", { status: 404 }) :
      reply({ session_id: "demo", data_authenticity: authenticity });
    if (path.endsWith("/hypotheses/h")) return reply(card);
    if (path.endsWith("/reviews")) {
      calls(new Headers(init.headers).get("X-V3-Synthetic-Replay"), JSON.parse(String(init.body)));
      return reply({ ruling: "needs_supplement" });
    }
    return reply({ items: [card] });
  }));
  render(<Tracking />);
  await screen.findByText("立即核验");
  expect(screen.queryByLabelText(/合成披露情形/)).toBeNull();
  fireEvent.click(screen.getByText("立即核验"));
  await waitFor(() => expect(calls).toHaveBeenCalledWith(null, { schema_version: "3.0" }));
});

it("queries each status independently and discards the previous view's cursor", async () => {
  const requests = vi.fn();
  vi.stubGlobal("fetch", vi.fn(async (path: string) => {
    const params = new URL(path, "https://test.invalid").searchParams;
    if (params.has("cohort")) {
      expect(params.has("cursor") || params.has("limit")).toBe(false);
      return reply({ items: [] });
    }
    requests(params.get("view"), params.get("cursor"));
    return reply({ items: [], next_cursor: params.get("cursor") ? null : "page+/2" });
  }));
  render(<Tracking />);
  fireEvent.click(await screen.findByText("下一页"));
  await screen.findByText("首页");
  expect(requests).toHaveBeenLastCalledWith("pending", "page+/2");
  for (const [tab, view] of [["已核验", "verified"], ["需要补充", "needs_supplement"], ["已停止", "stopped"], ["待核验", "pending"]] as const) {
    fireEvent.click(screen.getByText(tab));
    await screen.findByText(new RegExp(tab + " · 当前页共 0 项判断"));
    expect(requests).toHaveBeenLastCalledWith(view, null);
  }
});
