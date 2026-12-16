import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { Lab } from "./Lab";
import { inspection, validateMapping } from "./LabMapping";
import type { LabColumnV3 } from "./financeTypes";
import { announce } from "./access";

vi.mock("./plots", () => ({ FinancePlots: () => null, MarketChart: () => null }));

const column: LabColumnV3 = {
  schema_version: "3.1", column_id: "D", label: "营收", role: "value", unit: "元", multiplier: "1",
};
const stats = ["n", "missing", "mean", "median", "sample_std", "minimum", "maximum", "yoy"]
  .map((series, index) => ({
    chart_point_id: String(index), series, label: series, value: index === 5 ? "0.0000" : "1",
    unit: "元", evidence_ids: ["cell"],
  }));

function setup(columns: LabColumnV3[] = [column], directorySubject = true) {
  const created = vi.fn();
  const material = { kind: "csv", display_name: "数据.csv", material_id: "m1", status: "ready" };
  const calls: { path: string; body: Record<string, unknown>; key: string | null }[] = [];
  let reject = false;
  let conflict = false;
  let choices = false;
  vi.stubGlobal("fetch", vi.fn(async (url: string, init: RequestInit) => {
    const path = url.replace("/api/v3", "");
    const body = JSON.parse(String(init.body ?? "{}"));
    calls.push({ path, body, key: new Headers(init.headers).get("Idempotency-Key") });
    let data: unknown;
    if (path.startsWith("/materials?")) data = { items: [material] };
    else if (path === "/materials") data = material;
    else if (path === "/materials/m1/analysis-preview") {
      if (reject && body.mode === "confirm") return Response.json({ detail: "B2 日期错误" }, { status: 422 });
      data = {
        schema_version: "3.1", version: null, session_id: null, material_id: "m1", view: "lab", status: "ready",
        tables: ["一表", "二表"], columns, series: [], gaps: [], market: null,
        lab_binding_id: body.mode === "inspect" ? null : "binding-1",
        stats: [{ column_id: "D", items: stats }],
        sources: [{ evidence_id: "cell", title: "数据.csv", locator: "二表!D6" }],
      };
    } else if (path.startsWith("/research-sessions/preflight?")) {
      data = { requires_confirmation: conflict, reason: "范围冲突", options: choices ? [
        { schema_version: "3.0", label: "只用附件", source_policy: "attachments_only", resolution: "use_attachments" },
        { schema_version: "3.0", label: "保持手选范围", source_policy: body.source_policy, resolution: "use_manual" },
      ] : [] };
    } else if (path.startsWith("/research-sessions?")) data = { session_id: "s1" };
    else throw new Error("Unexpected route " + path);
    return Response.json({ data });
  }));
  render(<Lab subject={directorySubject ? { ref: "XNAS:NVDA", display_name: "英伟达" } : undefined} onPoint={vi.fn()} onCreated={created} />);
  return { calls, created, fail: () => { reject = true; }, conflict: (withChoices = false) => { conflict = true; choices = withChoices; } };
}

it("uploads, re-inspects sheets, locates an exact zero and binds the same scope at preflight and creation", async () => {
  const { calls, created } = setup();
  fireEvent.change(screen.getByLabelText(/选择或拖入/), {
    target: { files: [new File(["value\n0"], "数据.csv", { type: "text/csv" })] },
  });
  fireEvent.change(await screen.findByLabelText("工作表"), { target: { value: "二表" } });
  expect(await screen.findByLabelText("工作表")).toHaveValue("二表");
  fireEvent.click(screen.getByText("确认映射并预览"));
  fireEvent.click(await screen.findByText("0.0000 元"));
  expect(screen.getByText("二表!D6", { selector: "mark" })).toBeVisible();
  expect(screen.getByLabelText("研究来源")).toHaveValue("authorized_all");
  fireEvent.change(screen.getByLabelText("研究来源"), { target: { value: "attachments_only" } });
  fireEvent.click(screen.getByText("绑定此数据并发起深度研究"));
  await waitFor(() => expect(created).toHaveBeenCalledWith("s1", "lab"));
  const previews = calls.filter(call => call.path.endsWith("/analysis-preview"));
  expect(previews.map(call => call.body.mode)).toEqual(["inspect", "inspect", "confirm"]);
  expect(previews[0]?.body).toEqual(inspection);
  expect(previews[2]?.body).toMatchObject({ subject_ref: "XNAS:NVDA", table_id: "二表", columns: [column] });
  expect(previews.every(call => call.key)).toBe(true);
  expect(calls.slice(-2).map(call => call.path)).toEqual([
    "/research-sessions/preflight?lab_binding_id=binding-1", "/research-sessions?lab_binding_id=binding-1",
  ]);
  expect(calls.at(-1)?.body).toEqual(calls.at(-2)?.body);
  expect(calls.at(-1)?.body).toMatchObject({
    material_refs: ["m1"], depth: "deep", source_policy: "attachments_only", as_of: null,
    subjects: [{ ref: "XNAS:NVDA", display_name: "英伟达" }],
  });
});

async function bindExisting() {
  await screen.findByText("数据.csv");
  fireEvent.change(screen.getByLabelText("已上传材料"), { target: { value: "m1" } });
  fireEvent.click(await screen.findByText("确认映射并预览"));
  fireEvent.click(await screen.findByText("绑定此数据并发起深度研究"));
}

it("keeps standalone files attachments-only without a directory subject", async () => {
  const { calls, created } = setup([column], false);
  await bindExisting();
  await waitFor(() => expect(created).toHaveBeenCalledWith("s1", "lab"));
  expect(calls.slice(-2).map(call => call.body.source_policy)).toEqual(["attachments_only", "attachments_only"]);
  expect(calls.at(-1)?.body.subjects).toEqual([]);
});

it("waits for explicit preflight resolution and retains the binding, subject and material", async () => {
  const { calls, created, conflict } = setup();
  conflict(true);
  await bindExisting();
  await screen.findByRole("dialog", { name: "确认资料范围" });
  expect(calls.at(-1)?.path).toBe("/research-sessions/preflight?lab_binding_id=binding-1");
  expect(created).not.toHaveBeenCalled();
  const preflight = calls.at(-1)!.body;
  expect(preflight.source_policy).toBe("authorized_all");
  fireEvent.click(screen.getByText("只用附件"));
  await waitFor(() => expect(created).toHaveBeenCalledWith("s1", "lab"));
  expect(calls.at(-1)?.path).toBe("/research-sessions?lab_binding_id=binding-1");
  expect(calls.at(-1)?.body).toEqual({ ...preflight, source_policy: "attachments_only", conflict_resolution: "use_attachments" });
});

it("discards unresolved options when rights change", async () => {
  const { created, conflict } = setup();
  conflict(true);
  await bindExisting();
  await screen.findByText("只用附件");
  announce({ kind: "rights" });
  await waitFor(() => expect(screen.queryByText("只用附件")).toBeNull());
  expect(created).not.toHaveBeenCalled();
});

it("keeps 422 mappings editable and discards stale bindings on edits and rights changes", async () => {
  const { fail, conflict, created } = setup();
  await screen.findByText("数据.csv");
  fireEvent.change(screen.getByLabelText("已上传材料"), { target: { value: "m1" } });
  fireEvent.click(await screen.findByText("确认映射并预览"));
  conflict();
  fireEvent.click(await screen.findByText("绑定此数据并发起深度研究"));
  expect(await screen.findByRole("alert")).toHaveTextContent("范围冲突");
  expect(created).not.toHaveBeenCalled();
  const multiplier = screen.getByLabelText(/营收 · D 倍率/);
  fireEvent.change(multiplier, { target: { value: "10000" } });
  expect(screen.queryByText("绑定此数据并发起深度研究")).not.toBeInTheDocument();
  fail();
  fireEvent.click(screen.getByText("确认映射并预览"));
  expect(await screen.findByRole("alert")).toHaveTextContent("B2 日期错误");
  expect(multiplier).toHaveValue("10000");
  announce({ kind: "rights" });
  await waitFor(() => expect(multiplier).not.toBeInTheDocument());
});

it.each([403,410])("discards confirmed coordinates and binding after a %s recheck", async status => {
  setup();
  await screen.findByText("数据.csv");
  fireEvent.change(screen.getByLabelText("已上传材料"), { target:{value:"m1"} });
  fireEvent.click(await screen.findByText("确认映射并预览"));
  await screen.findByText("绑定此数据并发起深度研究");
  vi.mocked(fetch).mockResolvedValueOnce(new Response(null,{status}));
  fireEvent(window, new Event("focus"));
  await waitFor(() => expect(screen.queryByText("绑定此数据并发起深度研究")).toBeNull());
  expect(screen.queryByText("0.0000 元")).toBeNull();
});

it("requires complete and unambiguous OHLCV mappings with positive decimal multipliers", () => {
  const columns = (["date", "open", "high", "low", "close", "volume"] as const)
    .map(role => ({ ...column, column_id: role, role }));
  const mapping = {
    ...inspection, mode: "confirm" as const, table_id: "t", columns, currency: "USD", timezone: "America/New_York",
    adjustment: "raw" as const, subject_ref: "XNAS:NVDA", date_format: "iso" as const,
  };
  expect(validateMapping(mapping)).toBeUndefined();
  expect(validateMapping({ ...mapping, columns: columns.slice(1) })).toContain("日期");
  expect(validateMapping({ ...mapping, columns: [...columns, columns[0]!] })).toContain("最多");
  expect(validateMapping({ ...mapping, columns: [{ ...column, multiplier: "0.000" }] })).toContain("倍率");
});

it("binds a dropped OHLCV file to the carried subject and opens the market view", async () => {
  const columns = (["date", "open", "high", "low", "close", "volume"] as const)
    .map(role => ({ ...column, column_id: role, label: role, role }));
  const { calls, created } = setup(columns);
  fireEvent.drop(screen.getByText(/选择或拖入/), {
    dataTransfer: { files: [new File(["day,o,h,l,c,v"], "日线.csv")] },
  });
  expect(await screen.findByLabelText("主体代码")).toHaveAttribute("readonly");
  for (const [name, value] of Object.entries({ 日期格式: "iso", 币种: "usd", 交易时区: "America/New_York", 复权方式: "raw" })) {
    fireEvent.change(screen.getByLabelText(name), { target: { value } });
  }
  fireEvent.click(screen.getByText("确认映射并预览"));
  fireEvent.click(await screen.findByText("绑定此数据并发起深度研究"));
  await waitFor(() => expect(created).toHaveBeenCalledWith("s1", "market"));
  expect(calls.slice(-2).map(call => call.body.source_policy)).toEqual(["authorized_all", "authorized_all"]);
  expect(calls.find(call => call.body.mode === "confirm")?.body).toMatchObject({
    subject_ref: "XNAS:NVDA", currency: "USD", date_format: "iso", timezone: "America/New_York", adjustment: "raw",
  });
});
