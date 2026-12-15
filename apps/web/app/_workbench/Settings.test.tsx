import { expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { Settings } from "./Settings";
import type { Bootstrap } from "./shared";

const schema_version = "3.0";
const bootstrap = {
  actor_id: "researcher-alpha",
  permissions: { allow_raw_disclosure_text: true, allow_external_model_export: true, allow_governed_web: true },
} as Bootstrap;

function setup(load: (path: string, init: RequestInit) => unknown) {
  const onSwitch = vi.fn(), refresh = vi.fn();
  const mutations: { path: string; method: string; body: unknown }[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string, init: RequestInit) => {
    const path = url.replace("/api/v3", "");
    if (init.method && init.method !== "GET") {
      expect(new Headers(init.headers).get("Idempotency-Key")).toBeTruthy();
      mutations.push({ path, method: init.method, body: init.body ? JSON.parse(String(init.body)) : undefined });
    }
    const data = path === "/session-personas" ?
      ["alpha", "beta"].map(id => ({ display_name: id, actor_id: "researcher-" + id })) : load(path, init);
    return Response.json({ data });
  }));
  render(<Settings bootstrap={bootstrap} onSwitch={onSwitch} refresh={refresh} />);
  return { onSwitch, refresh, mutations };
}

it("delegates persona changes and invalidates protected previews after a permission change", async () => {
  const { onSwitch, refresh, mutations } = setup(() => ({}));
  fireEvent.change(await screen.findByLabelText("切换本地研究员"), { target: { value: "researcher-beta" } });
  expect(onSwitch).toHaveBeenCalledWith("researcher-beta");
  fireEvent.click(screen.getByRole("checkbox", { name: "允许展示披露原文" }));
  await waitFor(() => expect(refresh).toHaveBeenCalledOnce());
  expect(localStorage.getItem("sma:v3:rights")).toBeTruthy();
  expect(mutations).toEqual([{ path: "/permissions", method: "PATCH", body: { schema_version, allow_raw_disclosure_text: false } }]);
});

it("shows plugin cost and runtime status and patches only the selected plugin", async () => {
  const { refresh, mutations } = setup(() => ({ items: [{
    plugin_id: "governed-web", purpose: "检索授权网页", enabled: true, last_call_status: "failed",
    failure_reason: "来源失效", required_data: ["链接"], reference_cost_units: "0.50",
  }] }));
  fireEvent.click(screen.getByText("插件管理"));
  expect(await screen.findByText("来源失效")).toBeTruthy();
  expect(screen.getByText(/0.50.*失败/)).toBeTruthy();
  fireEvent.click(screen.getByLabelText("受控网页"));
  await waitFor(() => expect(refresh).toHaveBeenCalledOnce());
  expect(localStorage.getItem("sma:v3:rights")).toBeTruthy();
  expect(mutations).toEqual([{ path: "/plugins/governed-web", method: "PATCH", body: { schema_version, enabled: false } }]);
});

it("does not activate lessons automatically after a passing holdout evaluation", async () => {
  let evaluated = false, enabled = false;
  const { mutations } = setup((path, init) => {
    if (path.endsWith("/evaluate")) evaluated = true;
    if (path.endsWith("/toggle")) enabled = JSON.parse(String(init.body)).enabled;
    return { items: [{
      lesson_id: "example", status: enabled ? "enabled" : evaluated ? "verified_disabled" : "candidate",
      trigger_condition: "有更正披露", recommendation: "核对修订", version: "2",
      evaluation: evaluated ? { passed: true, evaluated_at: "2026-12-01T00:00:00Z", sample_size: 40,
        repeated_errors_before: 4, repeated_errors_after: 1, evidence_support_delta: "0",
        refusal_rate_delta: "0", cost_delta_units: "-2", holdout_id: "test" } : null,
    }] };
  });
  fireEvent.click(screen.getByText("经验候选"));
  expect(await screen.findByText("启用经验")).toBeDisabled();
  fireEvent.click(screen.getByText("保留集验证"));
  expect(await screen.findByText(/验证通过 · 40/)).toBeTruthy();
  expect(mutations).toHaveLength(1);
  fireEvent.click(screen.getByText("启用经验"));
  fireEvent.click(await screen.findByText("撤销经验"));
  await screen.findByText("启用经验");
  expect(mutations.map(m => m.body)).toEqual([undefined, { schema_version, enabled: true }, { schema_version, enabled: false }]);
});

it("preserves untouched decimal caps and distinguishes zero duplicates from missing ledger data", async () => {
  const caps = { schema_version, daily_limit: "12.50", monthly_limit: "50", per_task_limit: "3", tracking_limit: "1" };
  const { mutations, refresh } = setup(path => path === "/budgets" ?
    { caps, warning_80pct: true, utilization_ratio: "0.8", settled_units: "2", reserved_units: "0.4", ambiguous_hold_units: "0" } :
    { logical_bytes: 1024, active_session_bindings: 10, canonical_disclosure_revisions: 1, canonical_vectors: 1,
      duplicate_canonical_copies: 0, duplicate_same_encoder_vectors: 0, pending_purge_items: 0, deduplication_ratio: "0.9" });
  fireEvent.click(screen.getByText("预算与存储"));
  await screen.findByText(/预算使用已达/);
  expect(await screen.findByText("90.0%")).toBeTruthy();
  expect(screen.getByText("重复规范原文").parentElement?.textContent).toContain("0");
  fireEvent.change(screen.getByLabelText(/每月上限/), { target: { value: "55.5" } });
  fireEvent.click(screen.getByText("保存预算"));
  await waitFor(() => expect(refresh).toHaveBeenCalledOnce());
  expect(mutations).toEqual([{ path: "/budgets", method: "PUT", body: { ...caps, monthly_limit: "55.5" } }]);
});
