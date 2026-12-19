import { webcrypto } from "node:crypto";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { purgeDrafts, requestHash, writeDraft } from "./ComposerStorage";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { Composer } from "./Composer";
import { defaultOptions, materialLimit, selection, version } from "./ComposerModel";
import type { Bootstrap } from "./shared";

const bootstrap: Bootstrap = {
  ...version, actor_id: "alpha", display_name: "研究员", mode: "offline_deterministic",
  permissions: { ...version, allow_governed_web: true, allow_external_model_export: true, allow_raw_disclosure_text: true,
    enabled_plugin_ids: ["instrument-directory", "governed-web", "filings-disclosures", "material-reader"] },
  budget: { ...version, caps: { ...version, per_task_limit: "10", daily_limit: "100", monthly_limit: "1000", tracking_limit: "5" },
    limit_units: "10", reserved_units: "0", settled_units: "0", ambiguous_hold_units: "0", utilization_ratio: "0", warning_80pct: false },
  presets: [{ ...version, name: "读最新财报", preset_id: "latest-report", output: defaultOptions.output,
    preferred_result: "摘要", suggested_methods: ["同比"], default_question: "哪些变化值得解释" }],
  recent_unfinished: [], due_hypothesis_count: 0,
};
const open = vi.fn();
const candidate = { ...version, display_name: "远川制造", matched_alias: "远川", kind: "instrument", ref: "demo-yuanchuan", ticker: "XSHE:000999" };
const calls: { path: string; method: string; q: string | null; body: Record<string, unknown>; headers: Headers }[] = [];
const created = () => calls.filter(call => call.path === "/research-sessions" && call.method === "POST");
const uploads = () => calls.filter(call => call.path === "/materials" && call.method === "POST");
const input = () => screen.getByLabelText("研究问题");
const edit = (value: string) => fireEvent.change(input(), { target: { value } });
const click = (name: string) => fireEvent.click(screen.getByRole("button", { name }));
let failCreate: boolean | number = false;
let denyLookup = false;
let failVoice = false;
const pendingName = "sma:v3:pending:alpha";
const draftName = "sma:v3:draft:alpha";
const pending = () => JSON.parse(localStorage.getItem(pendingName) ?? "{}");

beforeEach(() => {
  calls.length = 0;
  open.mockClear();
  localStorage.clear();
  failCreate = false;
  denyLookup = false;
  failVoice = false;
  vi.stubGlobal("crypto", webcrypto);
  vi.stubGlobal("fetch", vi.fn(async (url: string, options: RequestInit) => {
    const parsed = new URL(url, "http://localhost");
    const path = parsed.pathname.slice("/api/v3".length);
    const body = JSON.parse(String(options.body ?? "{}"));
    calls.push({ path, method: options.method ?? "GET", q: parsed.searchParams.get("q"), body, headers: new Headers(options.headers) });
    if (path === "/instruments/resolve" && denyLookup) return Response.json({ detail: "DIRECTORY_PLUGIN_DISABLED" }, { status: 403 });
    if (path === "/transcriptions" && failVoice) throw new Error("offline");
    let data: unknown = { items: [] };
    if (path === "/instruments/resolve") data = { candidates: parsed.searchParams.get("q")?.includes("远川") ? [candidate] : [], hints: [] };
    if (path === "/instruments/resolve" && ["英伟达", "NVDA", "AMD", "INTC", "TSM"].includes(parsed.searchParams.get("q") ?? "")) {
      const name = parsed.searchParams.get("q");
      const ticker = name === "英伟达" ? "NVDA" : name;
      data = { candidates: [{
        ...candidate, display_name: ticker === "NVDA" ? "英伟达" : ticker, ticker, ref: ticker === "TSM" ? "XNYS:TSM" : "XNAS:" + ticker,
        data_authenticity: "dev_only_unverified",
      }], hints: [], needs_confirmation: false };
    }
    if (path === "/methods") data = { items: [{ method_id: "cash", display_name: "现金流", tool_status: "available" }] };
    if (path === "/templates" && options.method === "GET") data = { items: [{
      ...defaultOptions, name: "现金流模板", template_id: "cash-template",
      method_preferences: { ...version, auto_enabled: false, required: ["cash"], excluded: [] },
    }] };
    const material = { material_id: "existing", display_name: "已有资料.csv", kind: "csv",
      status: "ready", size_bytes: 3, skipped_ranges: [], low_confidence_cells: [] };
    if (path === "/materials" && options.method === "GET") data = { items: [material] };
    if (path === "/materials/existing") data = material;
    if (path === "/templates" && options.method === "POST") data = { ...body, template_id: "saved" };
    if (path === "/research-sessions/preflight") data = { requires_confirmation: false, options: [] };
    if (path === "/research-sessions" && options.method === "POST") {
      if (typeof failCreate === "number") return Response.json({}, { status: failCreate });
      if (failCreate) throw new Error("offline");
      data = { session_id: "new" };
    }
    if (path === "/transcriptions") data = { text: "远川 38 万元", highlights: [{ text: "万元", alternatives: ["亿元"] }] };
    if (path === "/materials" && options.method === "POST") data = { material_id: "m" + uploads().length, status: "partial", size_bytes: 12,
      skipped_ranges: ["第 7 页"], low_confidence_cells: [{ location: "A3", extracted_text: "40", verified: false }] };
    return Response.json({ data });
  }));
});
afterEach(() => { vi.unstubAllGlobals(); localStorage.clear(); });

it.each([["英伟达", "XNAS:NVDA"], ["TSM", "XNYS:TSM"]])("preflights the same SEC + web scope for %s", async (name, ref) => {
  const seed = `你看好当前的${name}吗，`;
  render(<Composer seed={seed} bootstrap={{ ...bootstrap, mode: "live_astra" }} onOpen={open} />);
  expect(input()).toHaveValue(seed);
  await screen.findByRole("button", { name: new RegExp(name + " " + ref) });
  click("官方财报 + 联网资讯");
  click("深度");
  click("发送");
  await waitFor(() => expect(created()).toHaveLength(1));
  expect(calls.filter(c => c.path === "/instruments/resolve").map(c => c.q)).toEqual([name]);
  expect(created()[0]?.body).toMatchObject({
    question: seed, depth: "deep", source_policy: "custom", allowed_sources: ["sec-edgar", "governed-web"],
    subjects: [{ ref }], execution_mode_preference: "live_astra", as_of: null,
  });
  expect(calls.find(c => c.path.endsWith("/preflight"))?.body).toEqual(created()[0]?.body);
});

it("requires explicit selection for peer candidates and keeps their input order", async () => {
  render(<Composer seed="NVDA vs AMD vs INTC 半导体同行对比" bootstrap={bootstrap} onOpen={open} />);
  await screen.findByRole("button", { name: /XNAS:NVDA/ });
  click("发送");
  await screen.findByText(/请点选要研究的公司/);
  expect(created()).toHaveLength(0);
  for (const ticker of ["INTC", "NVDA", "AMD"]) fireEvent.click(screen.getByRole("button", { name: new RegExp("XNAS:" + ticker) }));
  click("发送");
  await waitFor(() => expect(created()).toHaveLength(1));
  expect(created()[0]?.body.subjects).toMatchObject([{ ref: "XNAS:NVDA" }, { ref: "XNAS:AMD" }, { ref: "XNAS:INTC" }]);
});

it("ignores Chinese IME and Shift+Enter, sends on desktop Enter, and clears the saved draft", async () => {
  render(<Composer bootstrap={bootstrap} onOpen={open} />);
  edit("宏观利率如何影响企业？");
  expect(localStorage.getItem("sma:v3:draft:alpha")).toContain("利率");
  fireEvent.compositionStart(input());
  fireEvent.keyDown(input(), { key: "Enter" });
  fireEvent.compositionEnd(input());
  fireEvent.keyDown(input(), { key: "Enter", isComposing: true });
  fireEvent.keyDown(input(), { key: "Enter", shiftKey: true });
  expect(calls.some(call => call.path.includes("preflight"))).toBe(false);
  fireEvent.keyDown(input(), { key: "Enter" });
  await waitFor(() => expect(open).toHaveBeenCalledWith("new"));
  expect(created()).toHaveLength(1);
  expect(created()[0]?.body.subjects).toEqual([]);
  expect(localStorage.getItem("sma:v3:draft:alpha")).toBeNull();
});

it("submits a preset and abbreviation in three actions with an unambiguous instrument", async () => {
  render(<Composer bootstrap={bootstrap} onOpen={open} />);
  click("读最新财报");
  edit("远川");
  click("发送");
  await waitFor(() => expect(open).toHaveBeenCalled());
  expect(created()[0]?.body).toMatchObject({ preset_id: "latest-report", subjects: [{ ref: "demo-yuanchuan" }] });
});

it("keeps existing text on microphone denial, pauses and discards audio, and requires proofreading before send", async () => {
  const getUserMedia = vi.fn().mockRejectedValue(new Error("denied"));
  vi.stubGlobal("navigator", { mediaDevices: { getUserMedia } });
  render(<Composer bootstrap={bootstrap} onOpen={open} />);
  edit("原问题");
  click("麦克风录音");
  await screen.findByText(/请检查权限/);
  expect(input()).toHaveValue("原问题");
  expect(getUserMedia).toHaveBeenCalledWith({ audio: true });
  click("示例录音");
  expect(screen.getByText("示例转写")).toBeVisible();
  click("暂停"); click("继续录音"); click("丢弃");
  expect(calls.some(call => call.path === "/transcriptions")).toBe(false);
  click("示例录音"); click("结束并转写");
  await screen.findByText("万元");
  click("亿元");
  expect(input()).toHaveValue("原问题\n远川 38 亿元");
  edit("远川 39 亿元");
  fireEvent.keyDown(input(), { key: "Enter" });
  expect(screen.getByText(/请校对转写内容/)).toBeVisible();
  expect(screen.getByRole("button", { name: "发送" })).toBeEnabled();
  expect(created()).toHaveLength(0);
  click("发送");
  await waitFor(() => expect(created()).toHaveLength(1));
});

it("validates file count and both size limits before uploading and applies PDF/XLSX selections", async () => {
  const mib = 1024 ** 2;
  expect(materialLimit([20 * mib + 1])).toContain("20 MiB");
  expect(materialLimit([20 * mib, 20 * mib, 11 * mib])).toContain("50 MiB");
  expect(materialLimit([20 * mib, 20 * mib, 10 * mib])).toBeUndefined();
  expect(() => selection("pdf", "5-2")).toThrow();
  render(<Composer bootstrap={bootstrap} onOpen={open} />);
  click("＋ 添加资料");
  const add = (files: File[]) => fireEvent.change(screen.getByLabelText("上传资料"), { target: { files } });
  const pdf = new File(["test"], "原文.pdf");
  add(Array(6).fill(pdf));
  expect(screen.getByText(/最多添加 5/)).toBeVisible();
  expect(uploads()).toHaveLength(0);
  add([pdf]);
  expect(uploads()).toHaveLength(0);
  fireEvent.change(screen.getByLabelText("页码范围"), { target: { value: "1-3, 6" } });
  click("确认范围并上传");
  await waitFor(() => expect(uploads().at(-1)?.body.selection).toMatchObject({ selected_pages: [1, 2, 3, 6] }));
  await screen.findByText(/OCR 置信度低/);
  expect(screen.getByText(/已跳过/)).toBeVisible();
  expect(uploads()).toHaveLength(1);
  click("删除临时资料");
  await waitFor(() => expect(screen.queryByText("原文.pdf")).toBeNull());
  expect(calls.some(call => call.method === "DELETE" && call.path === "/materials/m1")).toBe(true);
  add([new File(["data"], "年报.xlsx")]);
  expect(uploads()).toHaveLength(1);
  fireEvent.change(screen.getByLabelText("工作表名称"), { target: { value: "利润, 现金流" } });
  click("确认范围并上传");
  await waitFor(() => expect(uploads().at(-1)?.body.selection).toMatchObject({ selected_sheets: ["利润", "现金流"] }));
});

it("retains the draft during source conflict and uses the selected policy", async () => {
  render(<Composer bootstrap={bootstrap} onOpen={open} />);
  edit("只看附件，查存货变化");
  click("发送");
  await screen.findByRole("dialog", { name: "确认资料范围" });
  expect(input()).toHaveValue("只看附件，查存货变化");
  expect(created()).toHaveLength(0);
  click("使用手选范围");
  await waitFor(() => expect(open).toHaveBeenCalled());
  expect(created()[0]?.body.conflict_resolution).toBe("use_manual");
});

it("saves reusable settings without leaking the question, material IDs or private context", async () => {
  render(<Composer bootstrap={bootstrap} onOpen={open} />);
  edit("保密的行业问题");
  click("范围与方法");
  fireEvent.change(screen.getByLabelText("研究深度"), { target: { value: "deep" } });
  fireEvent.change(screen.getByLabelText("输出形式"), { target: { value: "one_page" } });
  click("另存为我的模板");
  fireEvent.change(screen.getByLabelText("模板名称"), { target: { value: "比较模板" } });
  click("保存为新模板");
  await screen.findByText("比较模板");
  const saved = calls.find(call => call.path === "/templates" && call.body.name);
  expect(saved?.body).toMatchObject({ depth: "deep", output: { layout: "one_page" } });
  expect(saved?.body).not.toHaveProperty("question");
  expect(saved?.body).not.toHaveProperty("material_refs");
  expect(saved?.body).not.toHaveProperty("as_of");
  expect(JSON.stringify(saved?.body)).not.toContain("保密");
  fireEvent.click(screen.getAllByRole("button", { name: "使用并编辑" })[0]!);
  expect(input()).toHaveValue("保密的行业问题");
});

it("uses one idempotency key across a network failure and isolates owners' drafts", async () => {
  writeDraft("beta", { text: "其他人的问题", voicePending: false });
  writeDraft("alpha", { text: "本次研究", voicePending: false });
  const mounted = render(<Composer bootstrap={bootstrap} onOpen={open} />);
  expect(input()).toHaveValue("本次研究");
  failCreate = true;
  click("发送");
  await screen.findByText(/连接中断/);
  const [digest] = Object.keys(pending());
  expect(digest).toMatch(/^[a-f0-9]{64}$/);
  expect(pending()[digest!].idempotencyKey).toBe(created()[0]?.headers.get("Idempotency-Key"));
  expect(localStorage.getItem(pendingName)).not.toContain("本次研究");
  mounted.unmount();
  render(<Composer bootstrap={bootstrap} onOpen={open} />);
  failCreate = false;
  denyLookup = false;
  failVoice = false;
  vi.stubGlobal("crypto", webcrypto);
  click("发送");
  await waitFor(() => expect(open).toHaveBeenCalled());
  const keys = created().map(call => call.headers.get("Idempotency-Key"));
  expect(keys[0]).toBeTruthy();
  expect(keys[0]).toBe(keys[1]);
  expect(localStorage.getItem("sma:v3:draft:beta")).toContain("其他人的问题");
  expect(localStorage.getItem(pendingName)).toBeNull();
});

it("P1-04 limits background and submit lookup URLs to short local terms", async () => {
  render(<Composer bootstrap={bootstrap} onOpen={open} />);
  const secret = "内部客户备注绝密内容";
  const question = secret.repeat(300) + "\n远川今年前三季度 38 亿元，XSHE:000999";
  edit(question);
  await screen.findByRole("button", { name: /远川制造/ });
  click("发送");
  await waitFor(() => expect(open).toHaveBeenCalled());
  const queries = calls.filter(call => call.path === "/instruments/resolve").map(call => call.q);
  expect(queries).toEqual(expect.arrayContaining(["远川", "今年前三季度", "亿元", "XSHE:000999"]));
  expect(queries.every(q => q && q.length <= 24 && !q.includes("内部") && !q.includes("\n"))).toBe(true);
  expect(created()[0]?.body.question).toBe(question);
});

it("P1-04 purges expired drafts and pending records, including legacy plaintext, without extending restored lifetimes", () => {
  const expired = Date.now() - 86400000;
  localStorage.setItem(draftName, JSON.stringify({ text: "过期草稿", savedAt: expired }));
  localStorage.setItem(pendingName, JSON.stringify({ canonicalRequestHash: "digest", idempotencyKey: "expired", createdAt: expired }));
  localStorage.setItem("sma:v3:draft:legacy", "旧草稿");
  localStorage.setItem("unrelated", "keep");
  writeDraft("beta", { text: "新草稿", voicePending: false });
  purgeDrafts(false);
  expect(localStorage.getItem(draftName)).toBeNull();
  expect(localStorage.getItem(pendingName)).toBeNull();
  expect(localStorage.getItem("sma:v3:draft:legacy")).toBeNull();
  expect(localStorage.getItem("sma:v3:draft:beta")).toContain("新草稿");
  localStorage.setItem(pendingName, JSON.stringify({ canonicalRequestHash: "x", idempotencyKey: "key", createdAt: Date.now() }));
  purgeDrafts(true);
  expect(Object.keys(localStorage)).toEqual(["unrelated"]);
});

it("P1-05 retains a lost nondefault request and its idempotency key through a reload", async () => {
  const first = render(<Composer bootstrap={bootstrap} onOpen={open} />);
  edit("远川制造的现金流");
  click("范围与方法");
  fireEvent.change(screen.getByLabelText(/单次预算上限/), { target: { value: "5" } });
  fireEvent.change(screen.getByLabelText(/研究深度/), { target: { value: "deep" } });
  fireEvent.change(screen.getByLabelText(/输出形式/), { target: { value: "full" } });
  fireEvent.change(screen.getByLabelText(/信息截点/), { target: { value: "2026-11-03T12:09:30" } });
  fireEvent.change(screen.getByLabelText(/允许来源/), { target: { value: "custom" } });
  fireEvent.click(screen.getByLabelText("补查行业公告"));
  fireEvent.change(await screen.findByLabelText(/现金流/), { target: { value: "required" } });
  click("完成");
  failCreate = true;
  click("发送");
  await screen.findByText(/连接中断/);
  expect(created()[0]?.body).toMatchObject({
    budget_limit_units: "5", depth: "deep", as_of: expect.stringMatching(/^2026-11-03T12:09:30(\.000)?\+08:00$/),
    output: { layout: "full" }, source_policy: "custom", allowed_sources: ["filings-disclosures"],
    method_preferences: { required: ["cash"] }, subjects: [{ ref: candidate.ref }],
  });
  first.unmount();
  render(<Composer bootstrap={bootstrap} onOpen={open} />);
  click("范围与方法");
  expect(screen.getByLabelText(/单次预算上限/)).toHaveValue(5);
  click("完成");
  failCreate = false;
  click("发送");
  await waitFor(() => expect(open).toHaveBeenCalled());
  expect(created()[1]?.body).toEqual(created()[0]?.body);
  expect(created()[1]?.headers.get("Idempotency-Key")).toBe(created()[0]?.headers.get("Idempotency-Key"));
  expect(localStorage.getItem(pendingName)).toBeNull();
});

it("P1-05 reauthorizes saved attachment references and resolves subjects after restoring an unfinished draft", async () => {
  writeDraft("alpha", { text: "远川今年前三季度", voicePending: false, subjects: [], materials: [{ id: "existing", temporary: false }] });
  render(<Composer bootstrap={bootstrap} onOpen={open} />);
  expect(await screen.findByText("已有资料.csv")).toBeVisible();
  await screen.findByRole("button", { name: /远川制造/ });
  await waitFor(() => expect(JSON.parse(localStorage.getItem(draftName)!).subjects).toMatchObject([{ ref: candidate.ref }]));
  expect(localStorage.getItem(draftName)).not.toContain("已有资料.csv");
  click("发送");
  await waitFor(() => expect(open).toHaveBeenCalled());
  expect(created()[0]?.body.material_refs).toEqual(["existing"]);
});

it("keeps canonical retry keys on HTTP without randomUUID or SubtleCrypto", async () => {
  const request = { ...defaultOptions, execution_mode_preference: "auto", question: "应收账款" } as const;
  const expected = await requestHash(request);
  vi.stubGlobal("crypto", { getRandomValues: webcrypto.getRandomValues.bind(webcrypto) });
  expect(await requestHash(request)).toBe(expected);
  render(<Composer bootstrap={bootstrap} onOpen={open} />);
  edit(request.question);
  failCreate = true;
  click("发送");
  await screen.findByText(/连接中断/);
  const key = created()[0]?.headers.get("Idempotency-Key");
  expect(key).toMatch(/^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$/);
  failCreate = false;
  click("发送");
  await waitFor(() => expect(open).toHaveBeenCalled());
  expect(created()[1]?.headers.get("Idempotency-Key")).toBe(key);
});

it("P1-05 expires pending digests individually and keeps retry keys through 429 until definitive rejection", async () => {
  const live = { idempotencyKey: "other", createdAt: Date.now() - 3000 };
  const previous = { ["a".repeat(64)]: live };
  localStorage.setItem(pendingName, JSON.stringify({
    ...previous, ["b".repeat(64)]: { idempotencyKey: "expired", createdAt: Date.now() - 86400000 },
  }));
  purgeDrafts(false);
  expect(pending()).toEqual(previous);
  render(<Composer bootstrap={bootstrap} onOpen={open} />);
  edit("行业库存");
  failCreate = 429;
  click("发送");
  await screen.findByText(/额度不足/);
  expect(Object.keys(pending())).toHaveLength(2);
  failCreate = 404;
  click("发送");
  await screen.findByText(/记录已删除/);
  expect(created()[1]?.headers.get("Idempotency-Key")).toBe(created()[0]?.headers.get("Idempotency-Key"));
  expect(pending()).toEqual(previous);
});

it("P1-05 preserves unresolved digests across concurrent edits and only removes the acknowledged one", async () => {
  const request = { ...defaultOptions, execution_mode_preference: "auto", question: "利率" } as const;
  expect(await requestHash(request)).toBe(await requestHash({ question: "利率", execution_mode_preference: "auto", ...defaultOptions }));
  const first = render(<Composer bootstrap={bootstrap} onOpen={open} />);
  failCreate = true;
  edit("利率");
  click("发送");
  await screen.findByText(/连接中断/);
  const original = pending();
  const second = render(<Composer bootstrap={bootstrap} onOpen={open} />);
  const otherTab = within(second.container);
  fireEvent.change(otherTab.getByLabelText("研究问题"), { target: { value: "行业库存" } });
  expect(pending()).toEqual(original);
  fireEvent.click(otherTab.getByRole("button", { name: "发送" }));
  await otherTab.findByText(/连接中断/);
  expect(Object.keys(pending())).toHaveLength(2);
  failCreate = false;
  fireEvent.click(otherTab.getByRole("button", { name: "发送" }));
  await waitFor(() => expect(open).toHaveBeenCalled());
  expect(pending()).toEqual(original);
  fireEvent.click(within(first.container).getByRole("button", { name: "发送" }));
  await waitFor(() => expect(open).toHaveBeenCalledTimes(2));
  expect(created()[1]?.headers.get("Idempotency-Key")).not.toBe(created()[0]?.headers.get("Idempotency-Key"));
  expect(created()[2]?.headers.get("Idempotency-Key")).toBe(created()[1]?.headers.get("Idempotency-Key"));
  expect(created()[3]?.headers.get("Idempotency-Key")).toBe(created()[0]?.headers.get("Idempotency-Key"));
  expect(localStorage.getItem(pendingName)).toBeNull();
});

it("P1-06 skips a disabled directory for industry questions and displays a specific notice for explicit references", async () => {
  const disabled = { ...bootstrap, permissions: { ...bootstrap.permissions, enabled_plugin_ids: [] } };
  render(<Composer bootstrap={disabled} onOpen={open} />);
  edit("制造业今年前三季度利率变化");
  click("＋ 引用");
  expect(screen.getByText(/证券目录已停用/)).toBeVisible();
  click("关闭");
  click("发送");
  await waitFor(() => expect(open).toHaveBeenCalled());
  expect(created()[0]?.body.subjects).toEqual([]);
  expect(calls.some(call => call.path === "/instruments/resolve")).toBe(false);
});

it("P1-06 allows attachments-only research when directory authorization is revoked mid-edit", async () => {
  render(<Composer bootstrap={bootstrap} onOpen={open} />);
  denyLookup = true;
  edit("远川今年前三季度经营情况");
  click("＋ 引用");
  fireEvent.click(await screen.findByRole("button", { name: "已有资料.csv" }));
  fireEvent.click(screen.getByLabelText(/仅研究所给资料/));
  click("发送");
  await waitFor(() => expect(open).toHaveBeenCalled());
  expect(created()[0]?.body).toMatchObject({ subjects: [], source_policy: "attachments_only", material_refs: ["existing"] });
});

it("P1-07 detaches a manually edited template instead of reintroducing its required methods", async () => {
  render(<Composer bootstrap={bootstrap} onOpen={open} />);
  edit("研究现金流");
  click("我的模板");
  fireEvent.click(await screen.findByRole("button", { name: "使用并编辑" }));
  click("范围与方法");
  fireEvent.click(screen.getByLabelText("允许自动选择方法"));
  fireEvent.change(screen.getByRole("combobox", { name: /现金流/ }), { target: { value: "auto" } });
  click("完成");
  click("发送");
  await waitFor(() => expect(open).toHaveBeenCalled());
  expect(created()[0]?.body).toMatchObject({ template_id: null, method_preferences: { required: [], auto_enabled: true } });
});

it("P2-02 retries a stopped microphone recording with identical audio and key, and supports discard", async () => {
  const stopTrack = vi.fn();
  const stopRecorder = vi.fn();
  const stream = { getTracks: () => [{ stop: stopTrack }] };
  vi.stubGlobal("navigator", { mediaDevices: { getUserMedia: vi.fn().mockResolvedValue(stream) } });
  vi.stubGlobal("MediaRecorder", class {
    stream = stream;
    mimeType = "audio/webm";
    onstop?: () => void;
    ondataavailable?: (event: { data: Blob }) => void;
    start() {}
    stop() {
      stopRecorder();
      this.ondataavailable?.({ data: new Blob(["voice bytes"]) });
      this.onstop?.();
    }
  });
  render(<Composer bootstrap={bootstrap} onOpen={open} />);
  expect(screen.getByText(/实录需付费转写配置/)).toBeVisible();
  failVoice = true;
  click("麦克风录音");
  fireEvent.click(await screen.findByRole("button", { name: "结束并转写" }));
  await screen.findByText(/转写失败/);
  expect(stopTrack).toHaveBeenCalled();
  expect(localStorage.length).toBe(0);
  failVoice = false;
  click("重试转写");
  await screen.findByText("万元");
  const attempts = calls.filter(call => call.path === "/transcriptions");
  expect(attempts).toHaveLength(2);
  expect(attempts[0]?.body.audio_base64).toBe(btoa("voice bytes"));
  expect(attempts[1]?.body).toEqual(attempts[0]?.body);
  expect(attempts[1]?.headers.get("Idempotency-Key")).toBe(attempts[0]?.headers.get("Idempotency-Key"));
  expect(stopRecorder).toHaveBeenCalledTimes(1);
  failVoice = true;
  click("示例录音");
  click("结束并转写");
  await screen.findByText(/转写失败/);
  click("丢弃");
  expect(screen.queryByText("重试转写")).toBeNull();
  expect(created()).toHaveLength(0);
});

it("P2-03 unlinks a reusable material without deleting the owner's document", async () => {
  render(<Composer bootstrap={bootstrap} onOpen={open} />);
  click("＋ 引用");
  fireEvent.click(await screen.findByRole("button", { name: "已有资料.csv" }));
  click("解除引用");
  await waitFor(() => expect(screen.queryByText("已有资料.csv")).toBeNull());
  expect(calls.some(call => call.method === "DELETE")).toBe(false);
});

it("P1-01 defaults live_astra studies to webScope (or authorized_all without web search), keeps offline_deterministic on official_disclosures_only, and preserves live scope across bootstrap/seed updates unless manually overridden", async () => {
  // 1. offline_deterministic keeps official_disclosures_only
  const offline = render(<Composer bootstrap={bootstrap} onOpen={open} />);
  edit("英伟达");
  await screen.findByRole("button", { name: /英伟达 XNAS:NVDA/ });
  click("发送");
  await waitFor(() => expect(created()).toHaveLength(1));
  expect(created()[0]?.body).toMatchObject({
    source_policy: "official_disclosures_only", allowed_sources: [], execution_mode_preference: "auto",
  });
  offline.unmount();
  calls.length = 0;

  // 2. live_astra with canSearch=true defaults directly to webScope without clicking "官方财报 + 联网资讯"
  const live = { ...bootstrap, mode: "live_astra" as const };
  const liveNoWeb = { ...live, permissions: { ...live.permissions, allow_governed_web: false } };
  const mounted = render(<Composer bootstrap={liveNoWeb} onOpen={open} />);
  edit("TSM");
  await screen.findByRole("button", { name: /TSM XNYS:TSM/ });
  click("发送");
  await waitFor(() => expect(created()).toHaveLength(1));
  expect(created()[0]?.body).toMatchObject({
    source_policy: "authorized_all", allowed_sources: [], subjects: [{ ref: "XNYS:TSM" }], execution_mode_preference: "auto",
  });
  calls.length = 0;

  // 3. When bootstrap updates to enable governed web (and user hasn't touched source_policy), live scope upgrades to webScope
  mounted.rerender(<Composer bootstrap={live} onOpen={open} />);
  edit("英伟达");
  await screen.findByRole("button", { name: /英伟达 XNAS:NVDA/ });
  expect(screen.getByRole("button", { name: "官方财报 + 联网资讯" })).toHaveAttribute("aria-pressed", "true");
  click("发送");
  await waitFor(() => expect(created()).toHaveLength(1));
  expect(created()[0]?.body).toMatchObject({
    source_policy: "custom", allowed_sources: ["sec-edgar", "governed-web"],
    subjects: [{ ref: "XNAS:NVDA" }], execution_mode_preference: "live_astra",
  });
  calls.length = 0;

  // 4. Manual override is respected on bootstrap refresh, while a new Cmd+K seed resets back to live default webScope
  click("仅官方披露");
  mounted.rerender(<Composer bootstrap={{ ...live, due_hypothesis_count: 1 }} onOpen={open} />);
  expect(screen.getByRole("button", { name: "仅官方披露" })).toHaveAttribute("aria-pressed", "true");
  mounted.rerender(<Composer seed="TSM" bootstrap={live} onOpen={open} />);
  expect(input()).toHaveValue("TSM");
  expect(screen.getByRole("button", { name: "官方财报 + 联网资讯" })).toHaveAttribute("aria-pressed", "true");
});
